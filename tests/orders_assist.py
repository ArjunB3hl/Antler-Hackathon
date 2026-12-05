"""Shared helpers for the order tests: users, a shop (owner, org, published event), orders.

Never prints tokens, emails or ticket codes (dataclass reprs hide them).
"""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from threading import Barrier

import pytest

from tests.db_assist import checked
from tests.http_harness import Request

PASSWORD = "correct horse battery"
ORDER_KEYS = {
    "id", "user_id", "event_id", "status", "items", "total_cents", "expires_at",
    "card_last4", "paid_at", "created_at",
    # Addendum B
    "subtotal_cents", "discount_cents", "fees_cents", "tax_cents", "promo_code",
}


# --- helpers ------------------------------------------------------------------------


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


def assert_error(reply, status: int, code: str) -> None:
    assert reply.status == status
    body = reply.json()
    assert set(body) == {"error"} and set(body["error"]) == {"code", "message"}
    assert body["error"]["code"] == code


def register(api) -> User:
    email = f"buyer.{uuid.uuid4().hex}@example.test"
    reply = api.send(Request("POST", "/api/auth/register", {"email": email, "password": PASSWORD, "name": "Buyer"}))
    assert reply.status == 201
    data = reply.json()
    return User(data["user"]["id"], email, data["token"])


@dataclass
class Shop:
    """An owner, an org and a published event, plus helpers to add ticket types."""

    api: object
    owner: User
    org_id: str
    event_id: str

    def ticket_type(self, quantity: int, price: int = 1000, event_id: str | None = None, **extra) -> str:
        body = {"name": "GA", "price_cents": price, "quantity": quantity, **extra}
        reply = self.api.send(
            Request("POST", f"/api/orgs/{self.org_id}/events/{event_id or self.event_id}/ticket-types",
                    body, self.owner.auth())
        )
        assert reply.status == 201
        return reply.json()["ticket_type"]["id"]

    def remaining(self, tt_id: str, event_id: str | None = None) -> int:
        reply = self.api.send(Request("GET", f"/api/events/{event_id or self.event_id}"))
        assert reply.status == 200
        return {t["id"]: t["remaining"] for t in reply.json()["ticket_types"]}[tt_id]


def new_event(api, owner: User, org_id: str, publish_with: dict | None = None, **times) -> str:
    body = {
        "title": "Show", "timezone": "UTC",
        "starts_at_local": times.get("starts", "2030-06-01T19:00"),
        "ends_at_local": times.get("ends", "2030-06-01T23:00"),
    }
    reply = api.send(Request("POST", f"/api/orgs/{org_id}/events", body, owner.auth()))
    assert reply.status == 201
    return reply.json()["event"]["id"]


def publish(api, owner: User, org_id: str, event_id: str) -> None:
    reply = api.send(Request("POST", f"/api/orgs/{org_id}/events/{event_id}/publish", headers=owner.auth()))
    assert reply.status == 200


@pytest.fixture
def shop(local_api) -> Shop:
    owner = register(local_api)
    reply = local_api.send(Request("POST", "/api/orgs", {"name": "Shop", "slug": f"shop-{uuid.uuid4().hex[:16]}"}, owner.auth()))
    assert reply.status == 201
    org_id = reply.json()["org"]["id"]
    event_id = new_event(local_api, owner, org_id)
    s = Shop(local_api, owner, org_id, event_id)
    return s


def published(shop: Shop, *quantities: int, price: int = 1000, **extra) -> list[str]:
    """Add ticket types to the shop's event and publish it; return their ids."""
    ids = [shop.ticket_type(q, price, **extra) for q in quantities]
    publish(shop.api, shop.owner, shop.org_id, shop.event_id)
    return ids


def order(api, user: User, event_id: str, items: list, key: str | None = None) -> object:
    return api.send(
        Request("POST", f"/api/events/{event_id}/orders", {"items": items},
                user.auth(key if key is not None else uuid.uuid4().hex))
    )


def line(tt: str, qty: int = 1) -> dict:
    return {"ticket_type_id": tt, "quantity": qty}


def send_many(api, requests: list[Request]) -> list:
    barrier = Barrier(len(requests), timeout=10)

    def go(req: Request):
        barrier.wait()
        return api.send(req)

    with ThreadPoolExecutor(max_workers=len(requests)) as pool:
        return list(pool.map(go, requests))


def holds_reconcile(db_sql, *tts: str) -> bool:
    """Every type's `held` equals the units of its pending orders."""
    ids = ", ".join(f"'{checked(t)}'" for t in tts)
    return db_sql(
        "SELECT bool_and(t.held = coalesce((SELECT sum(i.quantity) FROM order_items i "
        "JOIN orders o ON o.id = i.order_id WHERE i.ticket_type_id = t.id "
        f"AND o.status = 'pending'), 0)) FROM ticket_types t WHERE t.id IN ({ids})"
    ) == "t"


def expire_now(db_sql, order_id: str) -> None:
    db_sql(f"UPDATE orders SET expires_at = now() - interval '1 second' WHERE id = '{checked(order_id)}'")


TICKET_KEYS = {
    "id", "order_id", "event_id", "ticket_type_id", "holder_email", "holder_name", "code",
    "status", "price_cents", "checked_in_at", "created_at",
    # Addendum B
    "price_paid_cents", "fee_cents", "tax_cents", "refunded_cents", "seat", "transfer_count",
}


def item(tt: str, quantity: int, unit_price_cents: int, *, discount: int = 0, fee: int = 0,
         tax: int = 0, seats: list[str] | None = None) -> dict:
    """An order item as returned since Addendum B (no promo, fee, tax or seats by default)."""
    return {
        "ticket_type_id": tt, "quantity": quantity, "unit_price_cents": unit_price_cents,
        "unit_discount_cents": discount, "unit_fee_cents": fee, "unit_tax_cents": tax,
        "seats": seats,
    }


@pytest.fixture
def staff_of(db_sql):
    def make(org_id: str, user: User) -> None:
        db_sql(
            "INSERT INTO memberships (org_id, user_id, role) "
            f"VALUES ('{checked(org_id)}', '{checked(user.id)}', 'staff')"
        )

    return make
