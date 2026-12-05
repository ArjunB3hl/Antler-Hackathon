"""Addendum B for the refunds-waitlist area: price-snapshot refunds, fee-inclusive event cancel,
exact-seat release with FIFO promotion, and durable `refunded_cents`.

    APP_BASE_URL=http://127.0.0.1:18088 GATEHOUSE_COMPOSE='docker compose -p gatehouse-e-dev ...' \
        .venv/bin/python -m pytest -q tests/test_refunds_waitlist_addendum_b.py

The reference purchase (Arjun's plan, judge checkpoint 1/3): seat A1 of a 1,001c type with a 4c
fee, a 50% promo and a 10% event tax: discount 500, paid 501, tax round_half_up(50.5) = 51,
total 556. An ordinary refund returns 501 + 51 = 552 (the fee is kept); an event cancel returns
556. Every test ends with sum(refunded_cents of void tickets) == sum(refund ledger entries).
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

import pytest

from tests.http_harness import Request
from tests.refunds_waitlist_support import (
    GOOD_CARD, Shop, User, assert_refunds_match_ledger, checked, ledger, new_shop,
    assert_error, psql, refund, register, require_app_base_url, send_many, why,
)

require_app_base_url()

PRICE, FEE, TAX_BPS, PROMO = 1001, 4, 1000, "HALF-OFF"
TOTAL, REFUNDED, CANCELLED = 556, 552, 556
FRESH_TOTAL = 1001 + 4 + 101  # promotion: no promo, tax round_half_up(100.5) = 101


# --- fixtures ----------------------------------------------------------------------------------


@dataclass
class Venue:
    shop: Shop
    tt: str  # seated: A1, A2, A3


def _send(api, method: str, path: str, body=None, user: User | None = None, key: str | None = None):
    return api.send(Request(method, path, body, user.auth(key) if user else {}))


def _no_route(reply) -> bool:
    return reply.status == 404 and reply.json()["error"]["message"] == "No route matches this request"


def seated_type(shop: Shop, labels: list[str], price: int = PRICE, fee: int = FEE) -> str:
    reply = _send(shop.api, "POST", f"/api/orgs/{shop.org_id}/events/{shop.event_id}/ticket-types",
                  {"name": f"Seats {uuid.uuid4().hex[:6]}", "price_cents": price, "fee_cents": fee,
                   "seats": labels}, shop.owner)
    assert reply.status == 201, (reply.status, reply.body[:200])
    assert reply.json()["ticket_type"]["seated"] is True
    return reply.json()["ticket_type"]["id"]


def plain_type(shop: Shop, quantity: int, price: int, fee: int) -> str:
    return shop.ticket_type(quantity, price, fee_cents=fee)


def set_tax(shop: Shop, bps: int) -> None:
    reply = _send(shop.api, "PATCH", f"/api/orgs/{shop.org_id}/events/{shop.event_id}",
                  {"tax_rate_bps": bps}, shop.owner)
    assert reply.status == 200, why(reply)
    assert reply.json()["event"]["tax_rate_bps"] == bps


def promo(shop: Shop, code: str = PROMO, value: int = 50, **extra) -> str:
    reply = _send(shop.api, "POST", f"/api/orgs/{shop.org_id}/events/{shop.event_id}/promo-codes",
                  {"code": code, "discount_type": "percent", "discount_value": value, **extra}, shop.owner)
    if _no_route(reply) and not extra:
        # identity-events' promo routes not merged on this branch yet: the same row, directly.
        assert LABEL_RE.fullmatch(code) and isinstance(value, int)
        promo_id = str(uuid.uuid4())
        psql("INSERT INTO promo_codes (id, event_id, code, discount_type, discount_value) VALUES "
             f"('{promo_id}', '{checked(shop.event_id)}', '{code.upper()}', 'percent', {value})")
        return promo_id
    assert reply.status == 201, (reply.status, reply.body[:200])
    return reply.json()["promo_code"]["id"]


@pytest.fixture
def venue(local_api) -> Venue:
    shop = new_shop(local_api)
    set_tax(shop, TAX_BPS)
    tt = seated_type(shop, ["A1", "A2", "A3"])
    promo(shop)
    shop.publish()
    return Venue(shop, tt)


def order(api, user: User, event_id: str, tt: str, *, seats=None, qty=None, code=None, key=None):
    item = {"ticket_type_id": tt}
    if seats is not None:
        item["seats"] = seats
    else:
        item["quantity"] = qty or 1
    body = {"items": [item]}
    if code is not None:
        body["promo_code"] = code
    return _send(api, "POST", f"/api/events/{event_id}/orders", body, user, key or uuid.uuid4().hex)


def pay(api, user: User, order_id: str) -> dict:
    reply = _send(api, "POST", f"/api/orders/{order_id}/pay", {"card_number": GOOD_CARD}, user)
    assert reply.status == 200, why(reply)
    return view(api, user, order_id)


def view(api, user: User, order_id: str) -> dict:
    reply = _send(api, "GET", f"/api/orders/{order_id}", user=user)
    assert reply.status == 200, reply.status
    return reply.json()


def reference_purchase(api, v: Venue, seat: str = "A1", buyer: User | None = None) -> tuple[User, dict]:
    """Seat `seat` with the 50% code, paid: the 556c order of the plan."""
    buyer = buyer or register(api)
    reply = order(api, buyer, v.shop.event_id, v.tt, seats=[seat], code=PROMO.lower())
    assert reply.status == 201, (reply.status, reply.body[:200])
    o = reply.json()["order"]
    assert (o["subtotal_cents"], o["discount_cents"], o["fees_cents"], o["tax_cents"], o["total_cents"]) \
        == (1001, 500, 4, 51, TOTAL)
    data = pay(api, buyer, o["id"])
    assert data["order"]["status"] == "paid"
    t = data["tickets"][0]
    assert (t["price_paid_cents"], t["fee_cents"], t["tax_cents"], t["refunded_cents"], t["seat"]) \
        == (501, 4, 51, 0, seat)
    return buyer, data


LABEL_RE = re.compile(r"[A-Za-z0-9-]{1,32}")  # seat labels and promo codes: safe to interpolate


def seat_row(tt: str, label: str) -> tuple[str, str | None]:
    assert LABEL_RE.fullmatch(label)
    out = psql(f"SELECT status, coalesce(order_id, '') FROM seats WHERE ticket_type_id = '{checked(tt)}' "
               f"AND label_key = lower('{label}')")
    status, order_id = out.split("|")
    return status, order_id or None


def redemptions(event_id: str, code: str = PROMO) -> tuple[int, int]:
    """(promo_codes.redemptions, number of promo_redemptions rows) for the event's code."""
    assert LABEL_RE.fullmatch(code)
    out = psql(
        "SELECT p.redemptions, (SELECT count(*) FROM promo_redemptions r WHERE r.promo_code_id = p.id) "
        f"FROM promo_codes p WHERE p.event_id = '{checked(event_id)}' AND p.code = '{code}'"
    )
    a, b = out.split("|")
    return int(a), int(b)


def refund_parts(org_id: str) -> tuple[int, int]:
    """(fee part, tax part) summed over the org's refund ledger entries (contract R1.1)."""
    out = psql("SELECT coalesce(sum(fee_cents), 0), coalesce(sum(tax_cents), 0) FROM ledger_entries "
               f"WHERE org_id = '{checked(org_id)}' AND type = 'refund'")
    fee, tax = out.split("|")
    return int(fee), int(tax)


def orders_of(user: User, event_id: str) -> list[tuple[str, str, int]]:
    out = psql(f"SELECT id, status, total_cents FROM orders WHERE user_id = '{checked(user.id)}' "
               f"AND event_id = '{checked(event_id)}' ORDER BY created_at")
    return [(r.split("|")[0], r.split("|")[1], int(r.split("|")[2])) for r in out.splitlines() if r]


def join(api, user: User, v: Venue, tt: str | None = None):
    return _send(api, "POST", f"/api/events/{v.shop.event_id}/ticket-types/{tt or v.tt}/waitlist", user=user)


def cancel_event(api, shop: Shop):
    return _send(api, "POST", f"/api/orgs/{shop.org_id}/events/{shop.event_id}/cancel", user=shop.owner)


# --- ordinary refunds ----------------------------------------------------------------------------


def test_refund_returns_price_paid_plus_tax_and_keeps_the_fee(local_api, venue):
    buyer, data = reference_purchase(local_api, venue)
    ticket = data["tickets"][0]
    reply = refund(local_api, venue.shop, data["order"]["id"], [ticket["id"]])
    assert reply.status == 201, reply.status
    assert reply.json()["refund"]["amount_cents"] == REFUNDED
    assert reply.json()["order"]["status"] == "refunded"
    after = view(local_api, buyer, data["order"]["id"])["tickets"][0]
    assert (after["status"], after["refunded_cents"]) == ("void", REFUNDED)
    assert ledger(venue.shop.org_id) == (TOTAL, REFUNDED, 1)
    assert refund_parts(venue.shop.org_id) == (0, 51)  # the fee is kept, the tax paid back
    assert assert_refunds_match_ledger(venue.shop.org_id) == REFUNDED
    # A refund never releases a redemption; the seat is free again (nobody waiting).
    assert redemptions(venue.shop.event_id) == (1, 1)
    assert seat_row(venue.tt, "A1") == ("available", None)


def test_refund_replay_returns_the_same_refund_and_writes_nothing(local_api, venue):
    _buyer, data = reference_purchase(local_api, venue)
    ids = [data["tickets"][0]["id"]]
    first = refund(local_api, venue.shop, data["order"]["id"], ids, key="b-refund-key")
    again = refund(local_api, venue.shop, data["order"]["id"], ids, key="b-refund-key")
    assert first.status == 201 and again.status == 201
    assert again.body == first.body
    assert ledger(venue.shop.org_id) == (TOTAL, REFUNDED, 1)
    assert int(psql(f"SELECT count(*) FROM refunds WHERE order_id = '{checked(data['order']['id'])}'")) == 1
    assert assert_refunds_match_ledger(venue.shop.org_id) == REFUNDED


def test_zero_price_ticket_with_a_fee_refunds_zero(local_api):
    shop = new_shop(local_api)
    tt = plain_type(shop, 5, price=0, fee=50)
    shop.publish()
    buyer = register(local_api)
    reply = order(local_api, buyer, shop.event_id, tt, qty=1)
    assert reply.status == 201
    o = reply.json()["order"]
    assert (o["status"], o["total_cents"]) == ("pending", 50)  # not free: it has a fee
    data = pay(local_api, buyer, o["id"])
    reply = refund(local_api, shop, o["id"], [data["tickets"][0]["id"]])
    assert reply.status == 201
    assert reply.json()["refund"]["amount_cents"] == 0
    assert ledger(shop.org_id) == (50, 0, 1)
    assert assert_refunds_match_ledger(shop.org_id) == 0


def test_transferred_ticket_is_refunded_to_the_buyer_and_void_for_its_holder(local_api, venue):
    buyer, data = reference_purchase(local_api, venue)
    ticket_id = data["tickets"][0]["id"]
    holder = register(local_api)
    reply = _send(local_api, "POST", f"/api/tickets/{ticket_id}/transfer", {"to_email": holder.email}, buyer)
    door_routes = not _no_route(reply)
    if door_routes:
        assert reply.status == 200, reply.status
    else:
        # door's transfer route not merged on this branch yet: the same write, directly
        # (holder, holder key, a new code, transfer_count + 1; id, order, seat, money untouched).
        assert re.fullmatch(r"rw\.[0-9a-f]{32}@example\.test", holder.email)
        psql(f"UPDATE tickets SET holder_email = '{holder.email}', holder_email_key = '{holder.email}', "
             "code = md5(random()::text) || md5(random()::text), transfer_count = transfer_count + 1 "
             f"WHERE id = '{checked(ticket_id)}'")
    reply = refund(local_api, venue.shop, data["order"]["id"], [ticket_id])
    assert reply.status == 201
    assert reply.json()["refund"]["amount_cents"] == REFUNDED
    # The refund is on the buyer's order; the new holder sees a void ticket that kept its seat.
    assert view(local_api, buyer, data["order"]["id"])["order"]["status"] == "refunded"
    if door_routes:
        reply = _send(local_api, "GET", f"/api/tickets/{ticket_id}", user=holder)
        assert reply.status == 200
        t = reply.json()["ticket"]
        assert (t["status"], t["refunded_cents"], t["seat"]) == ("void", REFUNDED, "A1")
    out = psql("SELECT status, refunded_cents, seat_label, holder_email_key, transfer_count FROM tickets "
               f"WHERE id = '{checked(ticket_id)}'")
    assert out.split("|") == ["void", str(REFUNDED), "A1", holder.email, "1"]
    assert ledger(venue.shop.org_id) == (TOTAL, REFUNDED, 1)
    assert assert_refunds_match_ledger(venue.shop.org_id) == REFUNDED


# --- event cancel ----------------------------------------------------------------------------------


def test_event_cancel_returns_everything_paid_fees_included(local_api, venue):
    buyer, data = reference_purchase(local_api, venue)
    reply = cancel_event(local_api, venue.shop)
    assert reply.status == 200, reply.status
    after = view(local_api, buyer, data["order"]["id"])
    assert after["order"]["status"] == "refunded"
    assert (after["tickets"][0]["status"], after["tickets"][0]["refunded_cents"]) == ("void", CANCELLED)
    assert ledger(venue.shop.org_id) == (TOTAL, CANCELLED, 1)
    assert refund_parts(venue.shop.org_id) == (4, 51)
    assert assert_refunds_match_ledger(venue.shop.org_id) == CANCELLED
    assert redemptions(venue.shop.event_id) == (1, 1)  # a paid redemption stays used


def test_event_cancel_leaves_an_earlier_refund_alone_and_frees_seats_and_pending_promos(local_api, venue):
    buyer, data = reference_purchase(local_api, venue)
    _buyer2, data2 = reference_purchase(local_api, venue, "A2")
    assert refund(local_api, venue.shop, data["order"]["id"], [data["tickets"][0]["id"]]).status == 201
    # A third buyer holds A3 with the code, unpaid.
    third = register(local_api)
    reply = order(local_api, third, venue.shop.event_id, venue.tt, seats=["A3"], code=PROMO)
    assert reply.status == 201 and reply.json()["order"]["status"] == "pending"
    assert redemptions(venue.shop.event_id) == (3, 3)

    assert cancel_event(local_api, venue.shop).status == 200
    first = view(local_api, buyer, data["order"]["id"])["tickets"][0]
    assert (first["status"], first["refunded_cents"]) == ("void", REFUNDED)  # built default: fee kept
    second = view(local_api, _buyer2, data2["order"]["id"])["tickets"][0]
    assert (second["status"], second["refunded_cents"]) == ("void", CANCELLED)
    assert ledger(venue.shop.org_id) == (2 * TOTAL, REFUNDED + CANCELLED, 2)
    assert refund_parts(venue.shop.org_id) == (4, 51 + 51)
    assert assert_refunds_match_ledger(venue.shop.org_id) == REFUNDED + CANCELLED
    # The pending order's redemption is released; the two paid ones stay used.
    assert orders_of(third, venue.shop.event_id)[0][1] == "cancelled"
    assert redemptions(venue.shop.event_id) == (2, 2)
    for label in ("A1", "A2", "A3"):
        assert seat_row(venue.tt, label) == ("available", None)
    sold_held = psql(f"SELECT sold, held FROM ticket_types WHERE id = '{checked(venue.tt)}'")
    assert sold_held == "0|0"


# --- exact-seat release and FIFO promotion -----------------------------------------------------------


def _sell_out(api, v: Venue) -> list[tuple[User, dict]]:
    return [reference_purchase(api, v, label) for label in ("A1", "A2", "A3")]


def test_refunded_seat_goes_to_the_first_waiter_at_a_fresh_price(local_api, venue):
    bought = _sell_out(local_api, venue)
    first, second = register(local_api), register(local_api)
    assert join(local_api, first, venue).status == 201
    assert join(local_api, second, venue).status == 201
    _buyer, data = bought[1]  # A2
    assert refund(local_api, venue.shop, data["order"]["id"], [data["tickets"][0]["id"]]).status == 201

    (promoted,) = orders_of(first, venue.shop.event_id)
    order_id, status, total = promoted
    assert (status, total) == ("pending", FRESH_TOTAL)  # current price, fee and tax; no promo
    assert seat_row(venue.tt, "A2") == ("held", order_id)
    o = view(local_api, first, order_id)["order"]
    assert (o["subtotal_cents"], o["discount_cents"], o["fees_cents"], o["tax_cents"]) == (1001, 0, 4, 101)
    assert o["promo_code"] is None
    assert orders_of(second, venue.shop.event_id) == []
    reply = _send(local_api, "GET", f"/api/events/{venue.shop.event_id}/ticket-types/{venue.tt}/waitlist/me",
                  user=second)
    assert reply.status == 200 and reply.json()["position"] == 1
    assert psql(f"SELECT sold, held FROM ticket_types WHERE id = '{checked(venue.tt)}'") == "2|1"
    assert redemptions(venue.shop.event_id) == (3, 3)  # the refunded buyer's redemption stays used
    assert assert_refunds_match_ledger(venue.shop.org_id) == REFUNDED


def test_seats_freed_in_one_refund_go_in_seat_order_to_waiters_in_line_order(local_api, venue):
    buyer = register(local_api)
    reply = order(local_api, buyer, venue.shop.event_id, venue.tt, seats=["A3", "A1"])
    assert reply.status == 201
    data = pay(local_api, buyer, reply.json()["order"]["id"])
    reference_purchase(local_api, venue, "A2")
    first, second, third = register(local_api), register(local_api), register(local_api)
    for user in (first, second, third):
        assert join(local_api, user, venue).status == 201
    reply = refund(local_api, venue.shop, data["order"]["id"], [t["id"] for t in data["tickets"]])
    assert reply.status == 201
    assert reply.json()["refund"]["amount_cents"] == 2 * (1001 + 101)  # no promo here: 1,001 + tax
    (o1,) = orders_of(first, venue.shop.event_id)
    (o2,) = orders_of(second, venue.shop.event_id)
    assert seat_row(venue.tt, "A1") == ("held", o1[0])  # seat-map order, not request order
    assert seat_row(venue.tt, "A3") == ("held", o2[0])
    assert orders_of(third, venue.shop.event_id) == []
    assert psql(f"SELECT sold, held FROM ticket_types WHERE id = '{checked(venue.tt)}'") == "1|2"
    assert assert_refunds_match_ledger(venue.shop.org_id) == 2 * (1001 + 101)


def test_refunded_seat_with_nobody_waiting_is_available_again(local_api, venue):
    _buyer, data = reference_purchase(local_api, venue)
    assert refund(local_api, venue.shop, data["order"]["id"], [data["tickets"][0]["id"]]).status == 201
    assert seat_row(venue.tt, "A1") == ("available", None)
    other = register(local_api)
    reply = order(local_api, other, venue.shop.event_id, venue.tt, seats=["a1"])
    assert reply.status == 201  # back on public sale


def test_expired_seat_goes_to_the_first_waiter_and_its_promo_is_released(local_api, venue):
    holder = register(local_api)
    reply = order(local_api, holder, venue.shop.event_id, venue.tt, seats=["A1"], code=PROMO)
    assert reply.status == 201
    held_id = reply.json()["order"]["id"]
    _sell = [reference_purchase(local_api, venue, label) for label in ("A2", "A3")]
    waiter = register(local_api)
    assert join(local_api, waiter, venue).status == 201
    psql(f"UPDATE orders SET expires_at = now() - interval '1 second' WHERE id = '{checked(held_id)}'")
    # Any join of this type expires overdue holds first (orders' release path, with seat_ids).
    late = register(local_api)
    assert join(local_api, late, venue).status == 201

    assert orders_of(holder, venue.shop.event_id)[0][1] == "expired"
    (promoted,) = orders_of(waiter, venue.shop.event_id)
    assert promoted[1:] == ("pending", FRESH_TOTAL)
    assert seat_row(venue.tt, "A1") == ("held", promoted[0])
    assert redemptions(venue.shop.event_id) == (2, 2)  # the expired order's redemption is released


def test_zero_total_seat_promotion_is_paid_with_its_seat(local_api):
    shop = new_shop(local_api)
    tt = seated_type(shop, ["F1"], price=0, fee=0)
    shop.publish()
    buyer, waiter = register(local_api), register(local_api)
    reply = order(local_api, buyer, shop.event_id, tt, seats=["F1"])
    assert reply.status == 201, why(reply)
    assert reply.json()["order"]["status"] == "paid"
    data = view(local_api, buyer, reply.json()["order"]["id"])
    v = Venue(shop, tt)
    assert join(local_api, waiter, v).status == 201
    assert refund(local_api, shop, data["order"]["id"], [data["tickets"][0]["id"]]).status == 201
    (promoted,) = orders_of(waiter, shop.event_id)
    assert promoted[1:] == ("paid", 0)
    assert seat_row(tt, "F1") == ("sold", promoted[0])
    tickets = view(local_api, waiter, promoted[0])["tickets"]
    assert [(t["status"], t["seat"]) for t in tickets] == [("valid", "F1")]


def test_unseated_promotion_prices_fresh_with_fee_and_tax(local_api):
    shop = new_shop(local_api)
    set_tax(shop, 1300)
    tt = plain_type(shop, 1, price=1000, fee=100)
    shop.publish()
    buyer, waiter = register(local_api), register(local_api)
    reply = order(local_api, buyer, shop.event_id, tt, qty=1)
    assert reply.status == 201, why(reply)
    data = pay(local_api, buyer, reply.json()["order"]["id"])
    reply = join(local_api, waiter, Venue(shop, tt))
    assert reply.status == 201, why(reply)
    reply = refund(local_api, shop, data["order"]["id"], [data["tickets"][0]["id"]])
    assert reply.status == 201, why(reply)
    (promoted,) = orders_of(waiter, shop.event_id)
    assert promoted[1:] == ("pending", 1000 + 100 + 143)  # 13% of 1,100 = 143
    assert assert_refunds_match_ledger(shop.org_id) == 1000 + 143


def test_no_promotion_on_a_cancelled_event_and_the_waitlist_is_cleared(local_api, venue):
    _sell_out(local_api, venue)
    waiter = register(local_api)
    assert join(local_api, waiter, venue).status == 201
    assert cancel_event(local_api, venue.shop).status == 200
    assert orders_of(waiter, venue.shop.event_id) == []
    assert int(psql(f"SELECT count(*) FROM waitlist_entries WHERE ticket_type_id = '{checked(venue.tt)}'")) == 0
    assert assert_refunds_match_ledger(venue.shop.org_id) == 3 * CANCELLED


def test_db_assisted_refunded_cents_equal_refund_entries_across_the_whole_database(local_api):
    """Item 4: the invariant over every org these tests ever made (slug `rw-...`), legacy pre-B
    data on an upgraded volume (backfilled by 0019) included. Other areas' tests void tickets
    directly in SQL without a ledger entry, so their orgs are not part of this check."""
    out = psql(
        "WITH orgs AS (SELECT id FROM organizations WHERE slug LIKE 'rw-%') "
        "SELECT count(*) FROM (SELECT e.org_id, sum(t.refunded_cents) AS t FROM tickets t "
        "JOIN events e ON e.id = t.event_id WHERE t.status = 'void' "
        "AND e.org_id IN (SELECT id FROM orgs) GROUP BY e.org_id) a "
        "FULL JOIN (SELECT org_id, sum(amount_cents) AS l FROM ledger_entries WHERE type = 'refund' "
        "AND org_id IN (SELECT id FROM orgs) GROUP BY org_id) b ON a.org_id = b.org_id "
        "WHERE coalesce(a.t, 0) <> coalesce(b.l, 0)"
    )
    assert int(out) == 0, f"{out} orgs where refunded_cents and refund entries differ"


# --- hook bound (security review hardening note) -----------------------------------------------------

_HOOK_SCRIPT = '''
import asyncio, json, sys
import psycopg
from app.config import load_settings
from app.db import conninfo_for
from app.seats import free_seats
from app.waitlist import on_inventory_released
P = json.loads(sys.argv[1])

async def main():
    async with await psycopg.AsyncConnection.connect(conninfo_for(load_settings().database)) as conn:
        async with conn.transaction():
            # As a releasing caller would: event FOR SHARE, the type row locked, tickets void,
            # sold - n, the seats freed; then the hook, here with MORE seat ids than units.
            await conn.execute("SELECT 1 FROM events WHERE id = %s FOR SHARE", (P["event"],))
            await conn.execute("SELECT 1 FROM ticket_types WHERE id = %s FOR NO KEY UPDATE", (P["tt"],))
            await conn.execute("UPDATE tickets SET status = 'void' WHERE order_id = %s", (P["order"],))
            await conn.execute("UPDATE ticket_types SET sold = sold - %s WHERE id = %s",
                               (len(P["seats"]), P["tt"]))
            await free_seats(conn, P["seats"])
            await on_inventory_released(conn, P["tt"], P["units"], seat_ids=P["seats"])
    print(json.dumps({"ok": True}))

asyncio.run(main())
'''


def _run_hook_in_api(params: dict) -> None:
    import json
    import os
    import shlex
    import subprocess

    from tests.refunds_waitlist_support import REPO_ROOT

    raw = os.environ.get("GATEHOUSE_COMPOSE", "").strip()
    if not raw:
        pytest.skip("database-assisted: set GATEHOUSE_COMPOSE")
    result = subprocess.run(
        [*shlex.split(raw), "exec", "-T", "api", "python", "-", json.dumps(params)],
        cwd=REPO_ROOT, input=_HOOK_SCRIPT, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, "hook script in the api container failed"


def test_db_assisted_hook_offers_at_most_units_seats_lowest_first(local_api):
    shop = new_shop(local_api)
    tt = seated_type(shop, ["A1", "A2", "A3", "A4"], price=500, fee=0)
    shop.publish()
    buyer = register(local_api)
    reply = order(local_api, buyer, shop.event_id, tt, seats=["A4", "A3", "A2", "A1"])
    assert reply.status == 201, why(reply)
    data = pay(local_api, buyer, reply.json()["order"]["id"])
    waiters = [register(local_api) for _ in range(3)]
    v = Venue(shop, tt)
    for w in waiters:
        reply = join(local_api, w, v)
        assert reply.status == 201, why(reply)
    seat_ids = psql(f"SELECT string_agg(id, ',' ORDER BY seq DESC) FROM seats WHERE ticket_type_id = '{checked(tt)}'")
    seat_ids = [checked(x) for x in seat_ids.split(",")]  # A4, A3, A2, A1: the worst order on purpose

    _run_hook_in_api({"event": shop.event_id, "tt": tt, "order": data["order"]["id"],
                      "seats": seat_ids, "units": 2})

    (o1,) = orders_of(waiters[0], shop.event_id)
    (o2,) = orders_of(waiters[1], shop.event_id)
    assert o1[1:] == ("pending", 500) and o2[1:] == ("pending", 500)
    assert seat_row(tt, "A1") == ("held", o1[0])  # lowest seat to the first waiter
    assert seat_row(tt, "A2") == ("held", o2[0])
    assert seat_row(tt, "A3") == ("available", None)
    assert seat_row(tt, "A4") == ("available", None)
    assert orders_of(waiters[2], shop.event_id) == []  # only `units` promotions
    assert psql(f"SELECT sold, held FROM ticket_types WHERE id = '{checked(tt)}'") == "0|2"
    held_seats = int(psql(f"SELECT count(*) FROM seats WHERE ticket_type_id = '{checked(tt)}' AND status = 'held'"))
    assert held_seats == 2  # counters and seat rows agree
    reply = _send(local_api, "GET", f"/api/events/{shop.event_id}/ticket-types/{tt}/waitlist/me", user=waiters[2])
    assert reply.status == 200 and reply.json()["position"] == 1



# --- spec gap audit (Fable, 15:27 ET): rules nothing proved yet ----------------------------------------


def seat_map(api, shop: Shop, tt: str) -> dict[str, str]:
    """label -> status through the PUBLIC seat map (all pages)."""
    out, cursor = {}, None
    while True:
        path = f"/api/events/{shop.event_id}/ticket-types/{tt}/seats" + (f"?cursor={cursor}" if cursor else "")
        reply = _send(api, "GET", path)
        assert reply.status == 200, why(reply)
        body = reply.json()
        out.update({s["label"]: s["status"] for s in body["items"]})
        cursor = body["next_cursor"]
        if not cursor:
            return out


def cancel_order(api, user: User, order_id: str):
    return _send(api, "POST", f"/api/orders/{order_id}/cancel", user=user)


def test_gap_partial_refund_of_a_mixed_order_returns_each_tickets_paid_price_plus_tax(local_api):
    """Gap 1: X (1,001c, fee 4) is promo-eligible, Y (800c) is not; 10% tax."""
    shop = new_shop(local_api)
    set_tax(shop, 1000)
    x = plain_type(shop, 5, price=1001, fee=4)
    y = plain_type(shop, 5, price=800, fee=0)
    promo(shop, ticket_type_ids=[x])
    shop.publish()
    buyer = register(local_api)
    reply = _send(local_api, "POST", f"/api/events/{shop.event_id}/orders",
                  {"items": [{"ticket_type_id": x, "quantity": 2}, {"ticket_type_id": y, "quantity": 1}],
                   "promo_code": PROMO}, buyer, uuid.uuid4().hex)
    assert reply.status == 201, why(reply)
    o = reply.json()["order"]
    # X: 501 + 4 + 51 each; Y: 800 + 0 + 80.
    assert (o["subtotal_cents"], o["discount_cents"], o["fees_cents"], o["tax_cents"], o["total_cents"]) \
        == (2802, 1000, 8, 182, 1992)
    data = pay(local_api, buyer, o["id"])
    xs = [t for t in data["tickets"] if t["ticket_type_id"] == x]
    ys = [t for t in data["tickets"] if t["ticket_type_id"] == y]
    reply = refund(local_api, shop, o["id"], [xs[0]["id"], ys[0]["id"]])
    assert reply.status == 201, why(reply)
    assert reply.json()["refund"]["amount_cents"] == 552 + 880
    assert reply.json()["order"]["status"] == "partially_refunded"
    after = {t["id"]: (t["status"], t["refunded_cents"]) for t in view(local_api, buyer, o["id"])["tickets"]}
    assert after == {xs[0]["id"]: ("void", 552), ys[0]["id"]: ("void", 880), xs[1]["id"]: ("valid", 0)}
    assert refund_parts(shop.org_id) == (0, 51 + 80)
    reply = refund(local_api, shop, o["id"], [xs[1]["id"]])
    assert reply.status == 201 and reply.json()["refund"]["amount_cents"] == 552
    assert reply.json()["order"]["status"] == "refunded"
    assert ledger(shop.org_id) == (1992, 552 + 880 + 552, 2)  # both fees (8c) kept
    assert assert_refunds_match_ledger(shop.org_id) == 1984


def test_gap_refund_response_shape_and_a_refunded_buyer_cannot_reuse_the_code(local_api, venue):
    """Gaps 2 and 3."""
    buyer, data = reference_purchase(local_api, venue)
    reply = refund(local_api, venue.shop, data["order"]["id"], [data["tickets"][0]["id"]])
    assert reply.status == 201, why(reply)
    body = reply.json()
    assert set(body) == {"refund", "order"}
    r, o = body["refund"], body["order"]
    assert set(r) == {"id", "order_id", "amount_cents", "ticket_ids", "created_at"}
    assert (r["order_id"], r["amount_cents"], r["ticket_ids"]) == (data["order"]["id"], REFUNDED, [data["tickets"][0]["id"]])
    assert (o["status"], o["subtotal_cents"], o["discount_cents"], o["fees_cents"], o["tax_cents"],
            o["total_cents"], o["promo_code"]) == ("refunded", 1001, 500, 4, 51, TOTAL, PROMO)
    # The paid (now refunded) order still holds the redemption: the same buyer cannot use it again.
    reply = order(local_api, buyer, venue.shop.event_id, venue.tt, seats=["A2"], code=PROMO)
    assert_error(reply, 409, "promo_code_already_used")
    assert seat_row(venue.tt, "A2") == ("available", None)
    assert redemptions(venue.shop.event_id) == (1, 1)


def test_gap_unpaid_order_cancel_gives_its_seat_to_the_first_waiter(local_api, venue):
    """Gap 4 (+7): order cancel -> orders' release path with seat_ids -> the hook."""
    holder = register(local_api)
    reply = order(local_api, holder, venue.shop.event_id, venue.tt, seats=["A1"], code=PROMO)
    assert reply.status == 201, why(reply)
    held_id = reply.json()["order"]["id"]
    for label in ("A2", "A3"):
        reference_purchase(local_api, venue, label)
    waiter = register(local_api)
    assert join(local_api, waiter, venue).status == 201
    assert redemptions(venue.shop.event_id) == (3, 3)
    reply = cancel_order(local_api, holder, held_id)
    assert reply.status == 200, why(reply)
    (promoted,) = orders_of(waiter, venue.shop.event_id)
    assert promoted[1:] == ("pending", FRESH_TOTAL)
    assert seat_row(venue.tt, "A1") == ("held", promoted[0])
    assert seat_map(local_api, venue.shop, venue.tt) == {"A1": "held", "A2": "sold", "A3": "sold"}
    assert redemptions(venue.shop.event_id) == (2, 2)  # the cancelled unpaid order's redemption


def test_gap_seated_promotion_passes_on_when_cancelled_and_pays_its_fresh_total(local_api, venue):
    """Gaps 5, 6 and 7: refund A2 -> waiter 1; waiter 1 cancels -> waiter 2 gets A2; pays 1,106."""
    bought = _sell_out(local_api, venue)
    w1, w2, w3 = register(local_api), register(local_api), register(local_api)
    for w in (w1, w2, w3):
        assert join(local_api, w, venue).status == 201
    _b, data = bought[1]
    assert refund(local_api, venue.shop, data["order"]["id"], [data["tickets"][0]["id"]]).status == 201
    assert seat_map(local_api, venue.shop, venue.tt)["A2"] == "held"
    (p1,) = orders_of(w1, venue.shop.event_id)
    assert cancel_order(local_api, w1, p1[0]).status == 200
    assert orders_of(w1, venue.shop.event_id)[0][1] == "cancelled"
    (p2,) = orders_of(w2, venue.shop.event_id)
    assert p2[1:] == ("pending", FRESH_TOTAL)
    assert seat_row(venue.tt, "A2") == ("held", p2[0])
    paid = pay(local_api, w2, p2[0])
    assert (paid["order"]["status"], paid["order"]["total_cents"]) == ("paid", FRESH_TOTAL)
    (t,) = paid["tickets"]
    assert (t["seat"], t["price_paid_cents"], t["fee_cents"], t["tax_cents"]) == ("A2", 1001, 4, 101)
    assert seat_row(venue.tt, "A2") == ("sold", p2[0])
    assert seat_map(local_api, venue.shop, venue.tt) == {"A1": "sold", "A2": "sold", "A3": "sold"}
    assert psql(f"SELECT sold, held FROM ticket_types WHERE id = '{checked(venue.tt)}'") == "3|0"
    reply = _send(local_api, "GET", f"/api/events/{venue.shop.event_id}/ticket-types/{venue.tt}/waitlist/me", user=w3)
    assert reply.status == 200 and reply.json()["position"] == 1
    assert ledger(venue.shop.org_id) == (3 * TOTAL + FRESH_TOTAL, REFUNDED, 1)
    assert redemptions(venue.shop.event_id) == (3, 3)  # promotions never redeem
    assert assert_refunds_match_ledger(venue.shop.org_id) == REFUNDED


@pytest.mark.parametrize("iteration", range(4))
def test_gap_transfer_racing_refund_money_is_the_same_either_way(local_api, iteration):
    """Gap 8: whichever of transfer and refund wins, the refund is 552 and the books balance."""
    shop = new_shop(local_api)
    set_tax(shop, TAX_BPS)
    v = Venue(shop, seated_type(shop, ["A1"]))
    promo(shop)
    shop.publish()
    buyer, data = reference_purchase(local_api, v)
    ticket_id = data["tickets"][0]["id"]
    to = register(local_api)
    reqs = [
        Request("POST", f"/api/tickets/{ticket_id}/transfer", {"to_email": to.email}, buyer.auth()),
        Request("POST", f"/api/orgs/{shop.org_id}/orders/{data['order']['id']}/refunds",
                {"ticket_ids": [ticket_id]}, shop.owner.auth(uuid.uuid4().hex)),
    ]
    if iteration % 2:
        reqs.reverse()
    replies = dict(zip(("transfer", "refund") if not iteration % 2 else ("refund", "transfer"),
                       send_many(local_api, reqs)))
    moved, refunded = replies["transfer"], replies["refund"]
    assert refunded.status == 201, why(refunded)
    assert refunded.json()["refund"]["amount_cents"] == REFUNDED
    if moved.status != 200:
        assert_error(moved, 409, "ticket_void")
    out = psql(f"SELECT status, refunded_cents, transfer_count FROM tickets WHERE id = '{checked(ticket_id)}'")
    status, cents, count = out.split("|")
    assert (status, int(cents), int(count)) == ("void", REFUNDED, 1 if moved.status == 200 else 0)
    assert ledger(shop.org_id) == (TOTAL, REFUNDED, 1)
    assert refund_parts(shop.org_id) == (0, 51)
    assert assert_refunds_match_ledger(shop.org_id) == REFUNDED


def test_gap_event_cancel_with_a_promoted_pending_order_and_paid_promo_orders(local_api, venue):
    """Gap 9."""
    bought = _sell_out(local_api, venue)
    waiter = register(local_api)
    assert join(local_api, waiter, venue).status == 201
    _b, data = bought[0]
    assert refund(local_api, venue.shop, data["order"]["id"], [data["tickets"][0]["id"]]).status == 201
    (promoted,) = orders_of(waiter, venue.shop.event_id)
    assert promoted[1] == "pending" and seat_row(venue.tt, "A1") == ("held", promoted[0])
    assert cancel_event(local_api, venue.shop).status == 200
    assert orders_of(waiter, venue.shop.event_id)[0][1] == "cancelled"
    assert redemptions(venue.shop.event_id) == (3, 3)  # paid ones stay used; the promotion had none
    assert seat_map_db_all_available(venue.tt)
    assert psql(f"SELECT sold, held FROM ticket_types WHERE id = '{checked(venue.tt)}'") == "0|0"
    assert ledger(venue.shop.org_id) == (3 * TOTAL, REFUNDED + 2 * CANCELLED, 3)
    assert refund_parts(venue.shop.org_id) == (2 * 4, 3 * 51)
    assert assert_refunds_match_ledger(venue.shop.org_id) == REFUNDED + 2 * CANCELLED


def seat_map_db_all_available(tt: str) -> bool:
    """The public seat map 404s on a cancelled event, so the seat rows are read directly."""
    return psql(f"SELECT count(*) FROM seats WHERE ticket_type_id = '{checked(tt)}' AND status <> 'available'") == "0"



# --- Arjun 2026-12-05: event cancel's order.refunded carries {"refund", "order"} ----------------------

REFUND_KEYS = {"id", "order_id", "amount_cents", "ticket_ids", "created_at"}


def refunded_events(org_id: str) -> list[dict]:
    """The stored order.refunded bodies (codes are stripped before storage), oldest first."""
    import json

    out = psql("SELECT body FROM webhook_events WHERE org_id = "
               f"'{checked(org_id)}' AND type = 'order.refunded' ORDER BY seq")
    return [json.loads(line) for line in out.splitlines() if line]


def refund_rows(org_id: str) -> list[tuple[str, str, int, str]]:
    out = psql("SELECT id, order_id, amount_cents, array_to_string(ticket_ids, ',') FROM refunds "
               f"WHERE org_id = '{checked(org_id)}' ORDER BY seq")
    return [(a, b, int(c), d) for a, b, c, d in (line.split("|") for line in out.splitlines() if line)]


def counts(org_id: str) -> tuple[int, int, int]:
    o = checked(org_id)
    out = psql(f"SELECT (SELECT count(*) FROM refunds WHERE org_id = '{o}'), "
               f"(SELECT count(*) FROM ledger_entries WHERE org_id = '{o}'), "
               f"(SELECT count(*) FROM webhook_events WHERE org_id = '{o}')")
    a, b, c = out.split("|")
    return int(a), int(b), int(c)


def test_cancel_refund_object_for_one_paid_order(local_api, venue):
    """(a) the 556c reference order: one refund row, entry and webhook, all naming 556 and A1's ticket."""
    shop = venue.shop
    buyer, data = reference_purchase(local_api, venue)
    ticket_id = data["tickets"][0]["id"]
    assert cancel_event(local_api, shop).status == 200
    ((refund_id, order_id, amount, tickets),) = refund_rows(shop.org_id)
    assert (order_id, amount, tickets) == (data["order"]["id"], CANCELLED, ticket_id)
    assert ledger(shop.org_id) == (TOTAL, CANCELLED, 1)
    assert refund_parts(shop.org_id) == (4, 51)
    t = view(local_api, buyer, data["order"]["id"])["tickets"][0]
    assert (t["status"], t["refunded_cents"]) == ("void", CANCELLED)
    (event,) = refunded_events(shop.org_id)
    assert set(event["data"]) == {"refund", "order"}
    r, o = event["data"]["refund"], event["data"]["order"]
    assert set(r) == REFUND_KEYS
    assert set(o) == set(data["order"])  # the order route's public shape, Addendum B fields included
    assert (r["id"], r["order_id"], r["amount_cents"], r["ticket_ids"]) == (refund_id, o["id"], CANCELLED, [ticket_id])
    assert r["order_id"] == data["order"]["id"]
    assert (o["status"], o["total_cents"], o["fees_cents"], o["tax_cents"]) == ("refunded", TOTAL, 4, 51)
    assert assert_refunds_match_ledger(shop.org_id) == CANCELLED


def test_cancel_refund_object_lists_only_tickets_voided_now(local_api, venue):
    """(b) two-ticket order, one refunded earlier (552), then cancel: 556 for the second only."""
    shop = venue.shop
    buyer = register(local_api)
    reply = order(local_api, buyer, shop.event_id, venue.tt, seats=["A1", "A2"], code=PROMO)
    assert reply.status == 201, why(reply)
    data = pay(local_api, buyer, reply.json()["order"]["id"])
    first, second = data["tickets"]
    assert refund(local_api, shop, data["order"]["id"], [first["id"]]).status == 201
    assert cancel_event(local_api, shop).status == 200
    rows = refund_rows(shop.org_id)
    assert [(r[2], r[3]) for r in rows] == [(REFUNDED, first["id"]), (CANCELLED, second["id"])]
    events = refunded_events(shop.org_id)
    assert len(events) == 2
    r = events[1]["data"]["refund"]
    assert (r["id"], r["amount_cents"], r["ticket_ids"]) == (rows[1][0], CANCELLED, [second["id"]])
    assert events[1]["data"]["order"]["status"] == "refunded"
    assert ledger(shop.org_id) == (2 * TOTAL, REFUNDED + CANCELLED, 2)
    assert assert_refunds_match_ledger(shop.org_id) == REFUNDED + CANCELLED


def test_cancel_refund_object_for_a_zero_total_order_has_amount_zero_and_no_ledger_entry(local_api):
    """Built per the decision: the webhook still fires with a 0-amount refund; no ledger entry."""
    shop = new_shop(local_api)
    tt = plain_type(shop, 5, price=0, fee=0)
    shop.publish()
    buyer = register(local_api)
    reply = order(local_api, buyer, shop.event_id, tt, qty=2)
    assert reply.status == 201, why(reply)
    assert reply.json()["order"]["status"] == "paid"
    data = view(local_api, buyer, reply.json()["order"]["id"])
    assert cancel_event(local_api, shop).status == 200
    ((_rid, order_id, amount, tickets),) = refund_rows(shop.org_id)
    assert (order_id, amount) == (data["order"]["id"], 0)
    assert sorted(tickets.split(",")) == sorted(t["id"] for t in data["tickets"])
    assert ledger(shop.org_id) == (0, 0, 0)
    (event,) = refunded_events(shop.org_id)
    assert event["data"]["refund"]["amount_cents"] == 0
    assert assert_refunds_match_ledger(shop.org_id) == 0


def test_repeat_cancel_writes_nothing(local_api, venue):
    """(c) a second cancel: same status code as before (409 event_cancelled), nothing new written."""
    shop = venue.shop
    reference_purchase(local_api, venue)
    assert cancel_event(local_api, shop).status == 200
    before = counts(shop.org_id)
    assert before[0] == 1
    assert_error(cancel_event(local_api, shop), 409, "event_cancelled")
    assert counts(shop.org_id) == before
    assert assert_refunds_match_ledger(shop.org_id) == CANCELLED
