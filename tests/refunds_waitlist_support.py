"""Helpers for the refunds-waitlist tests (tests/test_refunds_waitlist_*.py).

Every test module calls `require_app_base_url()` at import: without APP_BASE_URL the whole
module is skipped, because tests/conftest.py would otherwise fall back to the frozen stack on
port 8080.

Database-assisted helpers run SQL through the compose command in GATEHOUSE_COMPOSE (no
default), for example
    GATEHOUSE_COMPOSE='docker compose -p gatehouse-e-dev -f docker-compose.yml -f /abs/e-dev-port.override.yml'
When it is unset, tests that need it are skipped. Only values matching UUID_RE are ever
interpolated into SQL. Nothing here prints tokens or ticket codes.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from threading import Barrier

import pytest

from tests.http_harness import Request

PASSWORD = "correct horse battery"
REPO_ROOT = Path(__file__).resolve().parents[1]
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
GOOD_CARD = "4242424242424242"


def require_app_base_url() -> None:
    if not os.environ.get("APP_BASE_URL", "").strip():
        pytest.skip(
            "set APP_BASE_URL to the stack under test (these tests never fall back to port 8080)",
            allow_module_level=True,
        )


# --- database assistance -----------------------------------------------------------------


def has_db() -> bool:
    return bool(os.environ.get("GATEHOUSE_COMPOSE", "").strip())


def checked(value: str) -> str:
    assert UUID_RE.fullmatch(value)
    return value


def psql(sql: str) -> str:
    raw = os.environ.get("GATEHOUSE_COMPOSE", "").strip()
    if not raw:
        pytest.skip("database-assisted: set GATEHOUSE_COMPOSE to the compose command of the stack under test")
    result = subprocess.run(
        [*shlex.split(raw), "exec", "-T", "db", "psql", "-U", "gatehouse", "-d", "gatehouse",
         "-v", "ON_ERROR_STOP=1", "-qAt", "-c", sql],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, "psql failed"
    return result.stdout.strip()


def ledger(org_id: str) -> tuple[int, int, int]:
    """(payment cents, refund cents, refund entry count) for an org, read from the database."""
    out = psql(
        "SELECT coalesce(sum(amount_cents) FILTER (WHERE type='payment'),0), "
        "coalesce(sum(amount_cents) FILTER (WHERE type='refund'),0), "
        "count(*) FILTER (WHERE type='refund') "
        f"FROM ledger_entries WHERE org_id = '{checked(org_id)}'"
    )
    a, b, c = out.split("|")
    return int(a), int(b), int(c)


def counters(tt_id: str) -> tuple[int, int]:
    out = psql(f"SELECT sold, held FROM ticket_types WHERE id = '{checked(tt_id)}'")
    sold, held = out.split("|")
    return int(sold), int(held)


def check_in(ticket_id: str) -> None:
    """The door writer owns check-in; tests create checked-in tickets directly."""
    psql(
        "UPDATE tickets SET status = 'checked_in', checked_in_at = now() "
        f"WHERE id = '{checked(ticket_id)}'"
    )


def webhook_events(org_id: str, event_type: str) -> int:
    assert re.fullmatch(r"[a-z_.]+", event_type)
    return int(psql(
        f"SELECT count(*) FROM webhook_events WHERE org_id = '{checked(org_id)}' AND type = '{event_type}'"
    ))


def _db_pay(order_id: str) -> None:
    """Mark a pending order paid exactly as the pay route does: held -> sold, tickets, ledger."""
    o = checked(order_id)
    psql(
        "UPDATE ticket_types t SET held = t.held - i.quantity, sold = t.sold + i.quantity "
        f"FROM order_items i WHERE i.order_id = '{o}' AND t.id = i.ticket_type_id; "
        "UPDATE orders SET status = 'paid', paid_at = now(), expires_at = NULL, card_last4 = '4242' "
        f"WHERE id = '{o}' AND status = 'pending'; "
        "INSERT INTO tickets (id, order_id, event_id, ticket_type_id, holder_email, holder_email_key, "
        "holder_name, code, price_cents, price_paid_cents, fee_cents, tax_cents) "
        "SELECT gen_random_uuid()::text, o.id, o.event_id, i.ticket_type_id, u.email, lower(u.email), "
        "u.name, replace(gen_random_uuid()::text, '-', '') || replace(gen_random_uuid()::text, '-', ''), "
        "i.unit_price_cents, i.unit_price_cents - i.unit_discount_cents, i.unit_fee_cents, i.unit_tax_cents "
        "FROM orders o JOIN order_items i ON i.order_id = o.id "
        f"JOIN users u ON u.id = o.user_id CROSS JOIN LATERAL generate_series(1, i.quantity) WHERE o.id = '{o}'; "
        "INSERT INTO ledger_entries (id, org_id, order_id, type, amount_cents) "
        "SELECT gen_random_uuid()::text, e.org_id, o.id, 'payment', o.total_cents "
        f"FROM orders o JOIN events e ON e.id = o.event_id WHERE o.id = '{o}'"
    )


# --- users, orgs, events -----------------------------------------------------------------


@dataclass(frozen=True)
class User:
    id: str
    email: str = field(repr=False)
    token: str = field(repr=False)

    def auth(self, key: str | None = None) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.token}"}
        if key is not None:
            headers["Idempotency-Key"] = key
        return headers


def why(reply) -> tuple:
    """A failure message that is safe to print: the status, transport error, elapsed time and
    the error envelope only (success bodies may carry tokens or ticket codes; never shown)."""
    envelope = None
    try:
        body = reply.json()
        if isinstance(body, dict) and set(body) == {"error"}:
            envelope = body["error"]
    except Exception:
        pass
    return (reply.status, getattr(reply, "error", None), round(getattr(reply, "elapsed_ms", 0) or 0), envelope)


def assert_error(reply, status: int, code: str) -> None:
    assert reply.status == status, (reply.status, reply.body[:200])
    body = reply.json()
    assert set(body) == {"error"} and set(body["error"]) == {"code", "message"}
    assert body["error"]["code"] == code, body["error"]["code"]


def register(api) -> User:
    email = f"rw.{uuid.uuid4().hex}@example.test"
    reply = api.send(Request("POST", "/api/auth/register",
                             {"email": email, "password": PASSWORD, "name": "Refund Tester"}))
    assert reply.status == 201, why(reply)
    data = reply.json()
    return User(data["user"]["id"], email, data["token"])


def add_member(api, owner: User, org_id: str, user: User, role: str) -> None:
    reply = api.send(Request("POST", f"/api/orgs/{org_id}/members",
                             {"email": user.email, "role": role}, owner.auth()))
    if reply.status == 404 and has_db():
        # Members route not on this branch yet: insert the membership directly.
        psql(f"INSERT INTO memberships (org_id, user_id, role) VALUES "
             f"('{checked(org_id)}', '{checked(user.id)}', '{'owner' if role == 'owner' else 'staff'}')")
        return
    assert reply.status == 201, reply.status


@dataclass
class Shop:
    """An owner, an org and an event (draft until `publish`)."""

    api: object
    owner: User
    org_id: str
    event_id: str

    def ticket_type(self, quantity: int, price: int = 1000, **extra) -> str:
        body = {"name": f"TT {uuid.uuid4().hex[:6]}", "price_cents": price, "quantity": quantity, **extra}
        reply = self.api.send(Request(
            "POST", f"/api/orgs/{self.org_id}/events/{self.event_id}/ticket-types", body, self.owner.auth()))
        assert reply.status == 201, reply.status
        return reply.json()["ticket_type"]["id"]

    def publish(self) -> None:
        reply = self.api.send(Request(
            "POST", f"/api/orgs/{self.org_id}/events/{self.event_id}/publish", headers=self.owner.auth()))
        assert reply.status == 200, why(reply)

    def remaining(self, tt_id: str) -> int:
        reply = self.api.send(Request("GET", f"/api/events/{self.event_id}"))
        assert reply.status == 200
        return {t["id"]: t["remaining"] for t in reply.json()["ticket_types"]}[tt_id]


def new_shop(api, starts: str = "2030-06-01T19:00", ends: str = "2030-06-01T23:00") -> Shop:
    owner = register(api)
    reply = api.send(Request("POST", "/api/orgs",
                             {"name": "Refund Shop", "slug": f"rw-{uuid.uuid4().hex[:16]}"}, owner.auth()))
    assert reply.status == 201, why(reply)
    org_id = reply.json()["org"]["id"]
    reply = api.send(Request("POST", f"/api/orgs/{org_id}/events", {
        "title": "Show", "timezone": "UTC", "starts_at_local": starts, "ends_at_local": ends,
    }, owner.auth()))
    assert reply.status == 201, why(reply)
    return Shop(api, owner, org_id, reply.json()["event"]["id"])


# --- orders --------------------------------------------------------------------------------


def line(tt: str, qty: int = 1) -> dict:
    return {"ticket_type_id": tt, "quantity": qty}


def create_order(api, user: User, event_id: str, items: list, key: str | None = None):
    return api.send(Request("POST", f"/api/events/{event_id}/orders", {"items": items},
                            user.auth(key or uuid.uuid4().hex)))


def paid_order(api, user: User, event_id: str, items: list) -> dict:
    """A paid order with its tickets: `{order, tickets}`.

    Free orders are paid at creation. Otherwise the pay route is used when it exists on the
    stack; before it arrives, the order is marked paid in the database (skip without it).
    """
    reply = create_order(api, user, event_id, items)
    assert reply.status == 201, reply.status
    data = reply.json()
    if data["order"]["status"] == "paid":
        return data
    order_id = data["order"]["id"]
    pay = api.send(Request("POST", f"/api/orders/{order_id}/pay", {"card_number": GOOD_CARD}, user.auth()))
    if pay.status != 200:
        assert pay.status == 404, pay.status
        _db_pay(order_id)
    reply = api.send(Request("GET", f"/api/orders/{order_id}", headers=user.auth()))
    assert reply.status == 200
    data = reply.json()
    assert data["order"]["status"] == "paid"
    return data


def refund(api, shop: Shop, order_id: str, ticket_ids: list[str], key: str | None = None,
           user: User | None = None):
    who = user or shop.owner
    return api.send(Request("POST", f"/api/orgs/{shop.org_id}/orders/{order_id}/refunds",
                            {"ticket_ids": ticket_ids}, who.auth(key or uuid.uuid4().hex)))


def send_many(api, requests: list[Request]) -> list:
    barrier = Barrier(len(requests), timeout=10)

    def go(req: Request):
        barrier.wait()
        return api.send(req)

    with ThreadPoolExecutor(max_workers=len(requests)) as pool:
        return list(pool.map(go, requests))


# --- Addendum A: teams (through the spec's team routes) -------------------------------------


def create_team(api, shop: Shop, name: str, parent_team_id: str | None = None) -> str:
    body = {"name": name}
    if parent_team_id is not None:
        body["parent_team_id"] = parent_team_id
    reply = api.send(Request("POST", f"/api/orgs/{shop.org_id}/teams", body, shop.owner.auth()))
    assert reply.status == 201, reply.status
    return reply.json()["team"]["id"]


def add_team_member(api, shop: Shop, team_id: str, user: User, role: str) -> None:
    reply = api.send(Request("POST", f"/api/orgs/{shop.org_id}/teams/{team_id}/members",
                             {"user_id": user.id, "role": role}, shop.owner.auth()))
    assert reply.status == 201, reply.status


def remove_team_member(api, shop: Shop, team_id: str, user: User) -> None:
    reply = api.send(Request("DELETE", f"/api/orgs/{shop.org_id}/teams/{team_id}/members/{user.id}",
                             headers=shop.owner.auth()))
    assert reply.status == 204, reply.status


def team_event(api, shop: Shop, team_id: str | None, quantity: int = 10, price: int = 1000) -> tuple[str, str]:
    """A published event of the shop's org with `team_id` (None: no team); returns (event id, tt id)."""
    body = {"title": "Team show", "timezone": "UTC",
            "starts_at_local": "2030-06-01T19:00", "ends_at_local": "2030-06-01T23:00", "team_id": team_id}
    reply = api.send(Request("POST", f"/api/orgs/{shop.org_id}/events", body, shop.owner.auth()))
    assert reply.status == 201, reply.status
    event_id = reply.json()["event"]["id"]
    assert reply.json()["event"]["team_id"] == team_id
    reply = api.send(Request("POST", f"/api/orgs/{shop.org_id}/events/{event_id}/ticket-types",
                             {"name": "GA", "price_cents": price, "quantity": quantity}, shop.owner.auth()))
    assert reply.status == 201
    tt = reply.json()["ticket_type"]["id"]
    reply = api.send(Request("POST", f"/api/orgs/{shop.org_id}/events/{event_id}/publish", headers=shop.owner.auth()))
    assert reply.status == 200
    return event_id, tt


# --- Addendum B: durable refunded_cents ------------------------------------------------------


def assert_refunds_match_ledger(org_id: str) -> int:
    """sum(tickets.refunded_cents over void tickets) == sum(refund ledger entries), for one org.

    Returns the common total. Both sides are read in ONE statement (one snapshot).
    """
    o = checked(org_id)
    out = psql(
        "SELECT (SELECT coalesce(sum(t.refunded_cents), 0) FROM tickets t JOIN events e "
        f"ON e.id = t.event_id WHERE e.org_id = '{o}' AND t.status = 'void'), "
        "(SELECT coalesce(sum(amount_cents), 0) FROM ledger_entries "
        f"WHERE org_id = '{o}' AND type = 'refund')"
    )
    tickets, entries = (int(x) for x in out.split("|"))
    assert tickets == entries, (tickets, entries)
    return tickets
