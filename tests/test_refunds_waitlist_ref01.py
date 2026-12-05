"""REF-01, decided by Arjun 2026-12-05: refunds on orders that have no tickets.

    APP_BASE_URL=http://127.0.0.1:18088 .venv/bin/python -m pytest -q tests/test_refunds_waitlist_ref01.py

On POST /api/orgs/{orgId}/orders/{orderId}/refunds, by the org owner with a fresh valid
Idempotency-Key:
  A. pending order,   {"ticket_ids": []}                         -> 409 invalid_order_state
  B. cancelled order, {"ticket_ids": []}                         -> 409 invalid_order_state
  C. pending order,   a real ticket of a DIFFERENT paid order     -> 400 validation_error
  D. cancelled order, the same foreign ticket                     -> 400 validation_error
  Final (Arjun): an expired order answers like pending/cancelled ([] -> 409, foreign -> 400);
  a key consumed by a successful refund + a different body -> 409 idempotency_conflict; a
  refused request leaves its key available.
Every refusal changes nothing: the target order, the foreign order and its ticket, and the
org ledger read the same before and after (and so does a repeat of the same key).
Neighbours keep their built answers.

HTTP only, except the expired-order cases, which back-date a hold in the database before the API
expires it (they skip without GATEHOUSE_COMPOSE). Failure messages never carry tokens or ticket codes.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

import pytest

from tests.http_harness import Request
from tests.refunds_waitlist_support import (
    Shop, User, add_member, assert_error, checked, create_order, line, new_shop, paid_order,
    psql, refund, register, require_app_base_url, why,
)

require_app_base_url()


@dataclass
class Fixture:
    shop: Shop
    tt: str
    buyer: User  # owns P1 and P2
    p1: str  # pending
    p2: str  # cancelled by its buyer
    f_buyer: User
    f_id: str  # a separate paid order of the same org
    f_ticket: str  # its ticket: the foreign ticket


def _get(api, path: str, user: User):
    return api.send(Request("GET", path, headers=user.auth()))


@pytest.fixture
def fx(local_api) -> Fixture:
    shop = new_shop(local_api)
    tt = shop.ticket_type(10, price=1000)
    shop.publish()
    buyer = register(local_api)
    reply = create_order(local_api, buyer, shop.event_id, [line(tt, 1)])
    assert reply.status == 201, why(reply)
    assert reply.json()["order"]["status"] == "pending"
    p1 = reply.json()["order"]["id"]
    reply = create_order(local_api, buyer, shop.event_id, [line(tt, 2)])
    assert reply.status == 201, why(reply)
    p2 = reply.json()["order"]["id"]
    reply = local_api.send(Request("POST", f"/api/orders/{p2}/cancel", headers=buyer.auth()))
    assert reply.status == 200, why(reply)
    assert reply.json()["order"]["status"] == "cancelled"
    f_buyer = register(local_api)
    f = paid_order(local_api, f_buyer, shop.event_id, [line(tt, 1)])
    assert f["order"]["status"] == "paid" and len(f["tickets"]) == 1
    return Fixture(shop, tt, buyer, p1, p2, f_buyer, f["order"]["id"], f["tickets"][0]["id"])


def _no_code(tickets: list[dict]) -> list[dict]:
    return [{k: v for k, v in t.items() if k != "code"} for t in tickets]


def snapshot(api, fx: Fixture, target: str) -> dict:
    """Everything a refusal must leave alone, read through the public API (codes dropped)."""
    t = _get(api, f"/api/orders/{target}", fx.buyer)
    f = _get(api, f"/api/orders/{fx.f_id}", fx.f_buyer)
    ledger = _get(api, f"/api/orgs/{fx.shop.org_id}/ledger?limit=200", fx.shop.owner)
    for reply in (t, f, ledger):
        assert reply.status == 200, why(reply)
    items = ledger.json()["items"]
    return {
        "target": t.json()["order"],
        "target_tickets": _no_code(t.json()["tickets"]),
        "f": f.json()["order"],
        "f_tickets": _no_code(f.json()["tickets"]),
        "ledger_items": len(items),
        "ledger_refunds": sum(1 for e in items if e["type"] == "refund"),
        "summary": ledger.json()["summary"],
    }


def assert_unchanged(before: dict, after: dict) -> None:
    """Item by item, without printing bodies (no codes are in them, but keep messages short)."""
    for item in before:
        same = before[item] == after[item]
        assert same, f"{item} changed after the refusal"
    assert before["target_tickets"] == [], "the target order has no tickets"
    (ticket,) = before["f_tickets"]
    assert (before["f"]["status"], ticket["status"], ticket["refunded_cents"]) == ("paid", "valid", 0)
    assert before["ledger_refunds"] == 0


CASES = {
    "A_pending_empty": ("p1", "empty", 409, "invalid_order_state"),
    "B_cancelled_empty": ("p2", "empty", 409, "invalid_order_state"),
    "C_pending_foreign_ticket": ("p1", "foreign", 400, "validation_error"),
    "D_cancelled_foreign_ticket": ("p2", "foreign", 400, "validation_error"),
}


@pytest.mark.parametrize("case", list(CASES))
def test_ref01_refusals_write_nothing(local_api, fx, case):
    which, ids, status, code = CASES[case]
    target = getattr(fx, which)
    ticket_ids = [] if ids == "empty" else [fx.f_ticket]
    key = uuid.uuid4().hex
    before = snapshot(local_api, fx, target)
    assert_error(refund(local_api, fx.shop, target, ticket_ids, key=key), status, code)
    assert_unchanged(before, snapshot(local_api, fx, target))
    # The refusal stored nothing: the same key again is the same refusal, not a replay.
    assert_error(refund(local_api, fx.shop, target, ticket_ids, key=key), status, code)
    assert_unchanged(before, snapshot(local_api, fx, target))


# --- unchanged neighbours (built answers pinned) ------------------------------------------------


def test_ref01_paid_order_with_an_empty_list_is_still_400(local_api, fx):
    before = snapshot(local_api, fx, fx.p1)
    assert_error(refund(local_api, fx.shop, fx.f_id, []), 400, "validation_error")
    assert_unchanged(before, snapshot(local_api, fx, fx.p1))


def test_ref01_fully_refunded_order_is_still_409_invalid_order_state(local_api, fx):
    assert refund(local_api, fx.shop, fx.f_id, [fx.f_ticket]).status == 201
    assert_error(refund(local_api, fx.shop, fx.f_id, [fx.f_ticket]), 409, "invalid_order_state")


def test_ref01_non_member_is_404_before_the_new_409(local_api, fx):
    stranger = register(local_api)
    assert_error(refund(local_api, fx.shop, fx.p1, [], user=stranger), 404, "not_found")


def test_ref01_staff_is_403_before_the_new_409(local_api, fx):
    staff = register(local_api)
    add_member(local_api, fx.shop.owner, fx.shop.org_id, staff, "staff")
    assert_error(refund(local_api, fx.shop, fx.p1, [], user=staff), 403, "forbidden")


def test_ref01_unknown_ticket_id_on_a_pending_or_cancelled_order_is_still_400(local_api, fx):
    for target in (fx.p1, fx.p2):
        assert_error(refund(local_api, fx.shop, target, [str(uuid.uuid4())]), 400, "validation_error")


@pytest.mark.parametrize("payload", [
    {},
    {"ticket_ids": None},
    {"ticket_ids": "abc"},
    {"ticket_ids": [1]},
    {"ticket_ids": [], "extra": 1},
])
def test_ref01_malformed_bodies_on_a_pending_order_are_still_400(local_api, fx, payload):
    reply = local_api.send(Request("POST", f"/api/orgs/{fx.shop.org_id}/orders/{fx.p1}/refunds",
                                   payload, fx.shop.owner.auth(uuid.uuid4().hex)))
    assert_error(reply, 400, "validation_error")


def test_ref01_missing_idempotency_key_with_an_empty_list_is_still_400(local_api, fx):
    reply = local_api.send(Request("POST", f"/api/orgs/{fx.shop.org_id}/orders/{fx.p1}/refunds",
                                   {"ticket_ids": []}, fx.shop.owner.auth()))
    assert_error(reply, 400, "validation_error")


def _expire(api, fx: Fixture, order_id: str) -> None:
    """Back-date the hold (the one DB step), then let the API expire it: creating any order of
    the event expires overdue holds first (orders' pre-step)."""
    psql(f"UPDATE orders SET expires_at = now() - interval '1 second' WHERE id = '{checked(order_id)}'")
    assert create_order(api, register(api), fx.shop.event_id, [line(fx.tt, 1)]).status == 201
    view = _get(api, f"/api/orders/{order_id}", fx.buyer)
    assert view.status == 200 and view.json()["order"]["status"] == "expired"


@pytest.mark.parametrize("ids, status, code", [
    ("empty", 409, "invalid_order_state"),      # (a) Arjun, final: expired joins pending/cancelled
    ("foreign", 400, "validation_error"),       # (b) a ticket of another order is still 400
])
def test_ref01_db_assisted_expired_order(local_api, fx, ids, status, code):
    _expire(local_api, fx, fx.p1)
    ticket_ids = [] if ids == "empty" else [fx.f_ticket]
    key = uuid.uuid4().hex
    before = snapshot(local_api, fx, fx.p1)
    assert before["target"]["status"] == "expired"
    assert_error(refund(local_api, fx.shop, fx.p1, ticket_ids, key=key), status, code)
    assert_unchanged(before, snapshot(local_api, fx, fx.p1))
    assert_error(refund(local_api, fx.shop, fx.p1, ticket_ids, key=key), status, code)
    assert_unchanged(before, snapshot(local_api, fx, fx.p1))


# --- keys: consumed by a success vs left free by a refusal (Arjun, final) ------------------------


def two_ticket_order(api, fx: Fixture) -> tuple[User, str, list[str]]:
    buyer = register(api)
    g = paid_order(api, buyer, fx.shop.event_id, [line(fx.tt, 2)])
    assert g["order"]["status"] == "paid" and len(g["tickets"]) == 2
    return buyer, g["order"]["id"], [t["id"] for t in g["tickets"]]


def refund_entries(api, fx: Fixture) -> tuple[int, dict]:
    reply = _get(api, f"/api/orgs/{fx.shop.org_id}/ledger?limit=200", fx.shop.owner)
    assert reply.status == 200, why(reply)
    return sum(1 for e in reply.json()["items"] if e["type"] == "refund"), reply.json()["summary"]


def test_ref01_key_consumed_by_a_success_conflicts_on_a_different_body(local_api, fx):
    """(c) K succeeds; K with a different (valid) body -> 409 idempotency_conflict; K with the
    same body -> the original 201 verbatim. Exactly one refund throughout."""
    buyer, g, (t1, t2) = two_ticket_order(local_api, fx)
    key = uuid.uuid4().hex
    first = refund(local_api, fx.shop, g, [t1], key=key)
    assert first.status == 201, why(first)
    after_first = refund_entries(local_api, fx)
    order_after = _get(local_api, f"/api/orders/{g}", buyer).json()["order"]
    assert after_first[0] == 1 and order_after["status"] == "partially_refunded"

    assert_error(refund(local_api, fx.shop, g, [t2], key=key), 409, "idempotency_conflict")
    assert refund_entries(local_api, fx) == after_first
    same = _get(local_api, f"/api/orders/{g}", buyer).json()["order"] == order_after
    assert same, "the order changed after the conflict"

    again = refund(local_api, fx.shop, g, [t1], key=key)
    assert again.status == 201 and again.body == first.body, why(again)
    assert refund_entries(local_api, fx) == after_first


@pytest.mark.parametrize("refusal", ["409_invalid_order_state", "400_validation_error"])
def test_ref01_key_of_a_refused_request_stays_available(local_api, fx, refusal):
    """(d) K refused (nothing stored), then K with a valid body on a refundable order -> 201."""
    _buyer, g, (t1, _t2) = two_ticket_order(local_api, fx)
    key = uuid.uuid4().hex
    if refusal == "409_invalid_order_state":
        assert_error(refund(local_api, fx.shop, fx.p1, [], key=key), 409, "invalid_order_state")
    else:
        assert_error(refund(local_api, fx.shop, fx.p1, [fx.f_ticket], key=key), 400, "validation_error")
    assert refund_entries(local_api, fx)[0] == 0
    reply = refund(local_api, fx.shop, g, [t1], key=key)
    assert reply.status == 201, why(reply)
    assert reply.json()["refund"]["ticket_ids"] == [t1]
    assert refund_entries(local_api, fx)[0] == 1
