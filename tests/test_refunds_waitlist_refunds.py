"""Refunds: POST /api/orgs/{orgId}/orders/{orderId}/refunds.

    APP_BASE_URL=http://127.0.0.1:18088 GATEHOUSE_COMPOSE='docker compose -p gatehouse-e-dev ...' \
        .venv/bin/python -m pytest -q tests/test_refunds_waitlist_refunds.py

Paid orders with a price need the pay route or GATEHOUSE_COMPOSE (see paid_order); tests that
read the database are skipped without GATEHOUSE_COMPOSE.
"""

from __future__ import annotations

import uuid

import pytest

from tests.http_harness import Request
from tests.refunds_waitlist_support import (
    add_member, assert_error, check_in, counters, create_order, ledger, line, new_shop,
    paid_order, refund, register, require_app_base_url, send_many, webhook_events,
)

require_app_base_url()

REFUND_KEYS = {"id", "order_id", "amount_cents", "ticket_ids", "created_at"}


@pytest.fixture
def setup(local_api):
    shop = new_shop(local_api)
    tt = shop.ticket_type(10, price=1500)
    shop.publish()
    buyer = register(local_api)
    data = paid_order(local_api, buyer, shop.event_id, [line(tt, 3)])
    return shop, tt, buyer, data


def ids(data) -> list[str]:
    return [t["id"] for t in data["tickets"]]


# --- the happy paths ------------------------------------------------------------------------


def test_partial_then_full_refund(local_api, setup):
    shop, tt, buyer, data = setup
    order_id = data["order"]["id"]
    t1, t2, t3 = ids(data)
    assert shop.remaining(tt) == 7

    reply = refund(local_api, shop, order_id, [t1])
    assert reply.status == 201
    body = reply.json()
    assert set(body) == {"refund", "order"}
    assert set(body["refund"]) == REFUND_KEYS
    assert body["refund"]["order_id"] == order_id
    assert body["refund"]["amount_cents"] == 1500
    assert body["refund"]["ticket_ids"] == [t1]
    assert body["refund"]["created_at"].endswith("Z")
    assert body["order"]["status"] == "partially_refunded"
    assert body["order"]["id"] == order_id
    assert shop.remaining(tt) == 8

    reply = refund(local_api, shop, order_id, [t3, t2])
    assert reply.status == 201
    body = reply.json()
    assert body["refund"]["amount_cents"] == 3000
    assert body["order"]["status"] == "refunded"
    assert shop.remaining(tt) == 10

    view = local_api.send(Request("GET", f"/api/orders/{order_id}", headers=buyer.auth())).json()
    assert view["order"]["status"] == "refunded"
    assert {t["status"] for t in view["tickets"]} == {"void"}


def test_refund_never_exposes_codes(local_api, setup):
    shop, _tt, _buyer, data = setup
    reply = refund(local_api, shop, data["order"]["id"], ids(data)[:1])
    assert reply.status == 201
    leaked = sum(t["code"].encode() in reply.body for t in data["tickets"])
    assert leaked == 0  # a count only: pytest must never print a ticket code


def test_free_ticket_refund_is_zero_and_writes_ledger_entry(local_api):
    shop = new_shop(local_api)
    tt = shop.ticket_type(5, price=0)
    shop.publish()
    buyer = register(local_api)
    data = paid_order(local_api, buyer, shop.event_id, [line(tt, 2)])
    reply = refund(local_api, shop, data["order"]["id"], ids(data))
    assert reply.status == 201
    assert reply.json()["refund"]["amount_cents"] == 0
    assert reply.json()["order"]["status"] == "refunded"
    assert shop.remaining(tt) == 5
    _gross, refunded, entries = ledger(shop.org_id)
    assert (refunded, entries) == (0, 1)


def test_db_assisted_ledger_counters_and_webhook(local_api, setup):
    shop, tt, _buyer, data = setup
    before = ledger(shop.org_id)
    assert before == (4500, 0, 0)
    assert counters(tt) == (3, 0)
    reply = refund(local_api, shop, data["order"]["id"], ids(data)[:2])
    assert reply.status == 201
    assert ledger(shop.org_id) == (4500, 3000, 1)
    assert counters(tt) == (1, 0)
    assert webhook_events(shop.org_id, "order.refunded") == 1


# --- validation (400) -------------------------------------------------------------------------


@pytest.mark.parametrize("payload", [
    {"ticket_ids": []},
    {"ticket_ids": "abc"},
    {"ticket_ids": [1, 2]},
    {"ticket_ids": None},
    {},
    {"ticket_ids": ["x"], "extra": 1},
])
def test_bad_bodies_are_400(local_api, setup, payload):
    shop, _tt, _buyer, data = setup
    reply = local_api.send(Request("POST", f"/api/orgs/{shop.org_id}/orders/{data['order']['id']}/refunds",
                                   payload, shop.owner.auth(uuid.uuid4().hex)))
    assert_error(reply, 400, "validation_error")


def test_duplicate_ids_are_400(local_api, setup):
    shop, _tt, _buyer, data = setup
    t1 = ids(data)[0]
    assert_error(refund(local_api, shop, data["order"]["id"], [t1, t1]), 400, "validation_error")


def test_ticket_of_other_order_or_unknown_is_400_and_nothing_refunded(local_api, setup):
    shop, tt, buyer, data = setup
    other = paid_order(local_api, buyer, shop.event_id, [line(tt, 1)])
    t1 = ids(data)[0]
    assert_error(refund(local_api, shop, data["order"]["id"], [t1, ids(other)[0]]), 400, "validation_error")
    assert_error(refund(local_api, shop, data["order"]["id"], [t1, str(uuid.uuid4())]), 400, "validation_error")
    assert_error(refund(local_api, shop, data["order"]["id"], [t1, "not-an-id\u0000"]), 400, "validation_error")
    assert shop.remaining(tt) == 6
    reply = refund(local_api, shop, data["order"]["id"], [t1])
    assert reply.status == 201


@pytest.mark.parametrize("key", [None, "", "x" * 256, "café"])
def test_bad_idempotency_key_is_400(local_api, setup, key):
    shop, _tt, _buyer, data = setup
    headers = shop.owner.auth()
    if key is not None:
        headers["Idempotency-Key"] = key
    reply = local_api.send(Request("POST", f"/api/orgs/{shop.org_id}/orders/{data['order']['id']}/refunds",
                                   {"ticket_ids": ids(data)[:1]}, headers))
    if key == "café":
        # http.client cannot send non-latin-1 headers the same way; latin-1 é is non-ASCII anyway.
        assert reply.status in (400, None)
        if reply.status is None:
            return
    assert_error(reply, 400, "validation_error")


# --- state conflicts (409) ----------------------------------------------------------------------


def test_already_refunded_ticket_is_409_and_nothing_refunded(local_api, setup):
    shop, tt, _buyer, data = setup
    t1, t2, _t3 = ids(data)
    assert refund(local_api, shop, data["order"]["id"], [t1]).status == 201
    assert_error(refund(local_api, shop, data["order"]["id"], [t2, t1]), 409, "already_refunded")
    assert shop.remaining(tt) == 8


def test_checked_in_ticket_is_409_and_nothing_refunded(local_api, setup):
    shop, tt, _buyer, data = setup
    t1, t2, t3 = ids(data)
    check_in(t2)
    assert_error(refund(local_api, shop, data["order"]["id"], [t1, t2]), 409, "ticket_checked_in")
    assert shop.remaining(tt) == 7
    # The remaining two can be refunded; the checked-in one keeps the order partially refunded.
    reply = refund(local_api, shop, data["order"]["id"], [t1, t3])
    assert reply.status == 201
    assert reply.json()["order"]["status"] == "partially_refunded"


def test_pending_order_refund_is_400_because_it_has_no_tickets(local_api):
    shop = new_shop(local_api)
    tt = shop.ticket_type(5, price=100)
    shop.publish()
    buyer = register(local_api)
    reply = create_order(local_api, buyer, shop.event_id, [line(tt, 1)])
    assert reply.status == 201
    order_id = reply.json()["order"]["id"]
    # A pending order has no tickets; any id is "not a ticket of this order" -> 400 first.
    assert_error(refund(local_api, shop, order_id, [str(uuid.uuid4())]), 400, "validation_error")


def test_fully_refunded_order_is_invalid_order_state(local_api, setup):
    shop, _tt, _buyer, data = setup
    assert refund(local_api, shop, data["order"]["id"], ids(data)).status == 201
    assert_error(refund(local_api, shop, data["order"]["id"], ids(data)[:1]), 409, "invalid_order_state")


# --- who may refund (401, 404, 403) ---------------------------------------------------------------


def test_unauthenticated_is_401(local_api, setup):
    shop, _tt, _buyer, data = setup
    reply = local_api.send(Request("POST", f"/api/orgs/{shop.org_id}/orders/{data['order']['id']}/refunds",
                                   {"ticket_ids": ids(data)[:1]}, {"Idempotency-Key": "k"}))
    assert_error(reply, 401, "unauthenticated")


def test_staff_is_403_and_buyer_or_stranger_404(local_api, setup):
    shop, tt, buyer, data = setup
    staff = register(local_api)
    add_member(local_api, shop.owner, shop.org_id, staff, "staff")
    assert_error(refund(local_api, shop, data["order"]["id"], ids(data)[:1], user=staff), 403, "forbidden")
    # Precedence: staff with a bad body still gets 403 (403 before 400).
    reply = local_api.send(Request("POST", f"/api/orgs/{shop.org_id}/orders/{data['order']['id']}/refunds",
                                   {"nope": 1}, staff.auth("k")))
    assert_error(reply, 403, "forbidden")
    # Staff and an unknown order: 404 before 403.
    assert_error(refund(local_api, shop, str(uuid.uuid4()), ids(data)[:1], user=staff), 404, "not_found")
    assert_error(refund(local_api, shop, data["order"]["id"], ids(data)[:1], user=buyer), 404, "not_found")
    assert shop.remaining(tt) == 7


def test_other_tenant_order_is_404(local_api, setup):
    shop, _tt, _buyer, data = setup
    other = new_shop(local_api)
    # The other org's owner, through their own org path, asking for this order.
    reply = refund(local_api, other, data["order"]["id"], ids(data)[:1])
    assert_error(reply, 404, "not_found")
    # Malformed ids are 404 too.
    reply = local_api.send(Request("POST", f"/api/orgs/{shop.org_id}/orders/nope/refunds",
                                   {"ticket_ids": ids(data)[:1]}, shop.owner.auth("k")))
    assert_error(reply, 404, "not_found")
    reply = local_api.send(Request("POST", f"/api/orgs/nope/orders/{data['order']['id']}/refunds",
                                   {"ticket_ids": ids(data)[:1]}, shop.owner.auth("k")))
    assert_error(reply, 404, "not_found")


# --- idempotency ------------------------------------------------------------------------------------


def test_same_key_same_body_replays_in_any_order(local_api, setup):
    shop, tt, _buyer, data = setup
    t1, t2, _ = ids(data)
    first = refund(local_api, shop, data["order"]["id"], [t1, t2], key="refund-key-1")
    assert first.status == 201
    again = refund(local_api, shop, data["order"]["id"], [t2, t1], key="refund-key-1")
    assert again.status == 201
    assert again.body == first.body
    assert shop.remaining(tt) == 9


def test_same_key_different_body_or_order_is_conflict(local_api, setup):
    shop, tt, buyer, data = setup
    t1, t2, _ = ids(data)
    assert refund(local_api, shop, data["order"]["id"], [t1], key="k-conf").status == 201
    assert_error(refund(local_api, shop, data["order"]["id"], [t2], key="k-conf"), 409, "idempotency_conflict")
    other = paid_order(local_api, buyer, shop.event_id, [line(tt, 1)])
    assert_error(refund(local_api, shop, other["order"]["id"], ids(other), key="k-conf"), 409,
                 "idempotency_conflict")


def test_failed_request_does_not_use_up_key(local_api, setup):
    shop, _tt, _buyer, data = setup
    t1 = ids(data)[0]
    check_in(t1)
    assert_error(refund(local_api, shop, data["order"]["id"], [t1], key="k-retry"), 409, "ticket_checked_in")
    t2 = ids(data)[1]
    assert refund(local_api, shop, data["order"]["id"], [t2], key="k-retry").status == 201


def test_db_assisted_same_key_ten_times_refunds_once(local_api, setup):
    shop, _tt, _buyer, data = setup
    req = Request("POST", f"/api/orgs/{shop.org_id}/orders/{data['order']['id']}/refunds",
                  {"ticket_ids": ids(data)[:1]}, shop.owner.auth("same-key-x10"))
    replies = send_many(local_api, [req] * 10)
    assert [r.status for r in replies] == [201] * 10
    assert len({r.body for r in replies}) == 1
    assert ledger(shop.org_id)[1:] == (1500, 1)


def test_db_assisted_ten_keys_one_ticket_refunds_once(local_api, setup):
    shop, tt, _buyer, data = setup
    t1 = ids(data)[0]
    reqs = [Request("POST", f"/api/orgs/{shop.org_id}/orders/{data['order']['id']}/refunds",
                    {"ticket_ids": [t1]}, shop.owner.auth(f"k-{i}")) for i in range(10)]
    replies = send_many(local_api, reqs)
    statuses = sorted(r.status for r in replies)
    assert statuses == [201] + [409] * 9
    for r in replies:
        if r.status == 409:
            assert r.json()["error"]["code"] == "already_refunded"
    assert ledger(shop.org_id)[1:] == (1500, 1)
    assert counters(tt) == (2, 0)


def test_db_assisted_concurrent_buying_and_refunding_keeps_the_ledger_invariant(local_api):
    shop = new_shop(local_api)
    tt = shop.ticket_type(200, price=700)
    shop.publish()
    buyers = [register(local_api) for _ in range(4)]
    orders = [paid_order(local_api, b, shop.event_id, [line(tt, 3)]) for b in buyers]
    reqs = []
    for o in orders:
        for t in ids(o):
            reqs.append(Request("POST", f"/api/orgs/{shop.org_id}/orders/{o['order']['id']}/refunds",
                                {"ticket_ids": [t]}, shop.owner.auth(uuid.uuid4().hex)))
    for b in buyers:
        reqs.append(Request("POST", f"/api/events/{shop.event_id}/orders",
                            {"items": [line(tt, 2)]}, b.auth(uuid.uuid4().hex)))
    replies = send_many(local_api, reqs)
    assert all(r.status == 201 for r in replies), sorted({r.status for r in replies})
    gross, refunded, _ = ledger(shop.org_id)
    voided_by_refund = int(psql_scalar(
        "SELECT coalesce(sum(t.price_cents),0) FROM tickets t JOIN refunds r ON t.id = ANY(r.ticket_ids) "
        f"WHERE r.org_id = '{shop.org_id}'"))
    assert refunded == voided_by_refund == 12 * 700
    paid_total = int(psql_scalar(
        "SELECT coalesce(sum(total_cents),0) FROM orders o JOIN events e ON e.id = o.event_id "
        f"WHERE e.org_id = '{shop.org_id}' AND o.status IN ('paid','partially_refunded','refunded')"))
    assert gross == paid_total
    sold, held = counters(tt)
    assert sold == int(psql_scalar(f"SELECT count(*) FROM tickets WHERE ticket_type_id = '{tt}' AND status <> 'void'"))
    assert held == 8


def psql_scalar(sql: str) -> str:
    from tests.refunds_waitlist_support import psql
    return psql(sql)


def test_db_assisted_replay_needs_current_authorization(local_api, setup):
    """REFUND-REPLAY: a demoted former owner's replay is 403, a removed one's 404, nothing new written."""
    from tests.refunds_waitlist_support import checked, psql
    shop, _tt, _buyer, data = setup
    second = register(local_api)
    add_member(local_api, shop.owner, shop.org_id, second, "owner")
    t1 = ids(data)[0]
    assert refund(local_api, shop, data["order"]["id"], [t1], key="old-key", user=second).status == 201
    psql(f"UPDATE memberships SET role = 'staff' WHERE org_id = '{checked(shop.org_id)}' "
         f"AND user_id = '{checked(second.id)}'")
    assert_error(refund(local_api, shop, data["order"]["id"], [t1], key="old-key", user=second), 403, "forbidden")
    psql(f"DELETE FROM memberships WHERE org_id = '{checked(shop.org_id)}' AND user_id = '{checked(second.id)}'")
    assert_error(refund(local_api, shop, data["order"]["id"], [t1], key="old-key", user=second), 404, "not_found")
    assert ledger(shop.org_id)[1:] == (1500, 1)


def test_foreign_and_unknown_orders_give_identical_404s_even_with_a_used_key(local_api, setup):
    shop, _tt, _buyer, data = setup
    t1 = ids(data)[0]
    assert refund(local_api, shop, data["order"]["id"], [t1], key="used-key").status == 201
    other = new_shop(local_api)
    other_tt = other.ticket_type(3, price=0)
    other.publish()
    other_order = paid_order(local_api, register(local_api), other.event_id, [line(other_tt, 1)])
    # The owner of org A names an org-B order (with org B's ticket) and an unknown order.
    foreign = refund(local_api, shop, other_order["order"]["id"], ids(other_order), key="used-key")
    unknown = refund(local_api, shop, str(uuid.uuid4()), [t1], key="used-key")
    assert_error(foreign, 404, "not_found")
    assert foreign.body == unknown.body
    assert other_order["order"]["id"].encode() not in foreign.body
    assert ledger(shop.org_id)[1:] == (1500, 1)
    assert ledger(other.org_id)[1:] == (0, 0)


@pytest.mark.parametrize("iteration", range(5))
def test_refund_racing_check_in_has_exactly_one_winner(local_api, iteration):
    """Refund and check-in lock the ticket row the same way: one wins, the other gets its 409."""
    shop = new_shop(local_api)
    tt = shop.ticket_type(5, price=300)
    shop.publish()
    data = paid_order(local_api, register(local_api), shop.event_id, [line(tt, 1)])
    ticket = data["tickets"][0]
    reqs = [
        Request("POST", f"/api/orgs/{shop.org_id}/orders/{data['order']['id']}/refunds",
                {"ticket_ids": [ticket["id"]]}, shop.owner.auth(uuid.uuid4().hex)),
        Request("POST", f"/api/orgs/{shop.org_id}/events/{shop.event_id}/check-in",
                {"code": ticket["code"]}, shop.owner.auth()),
    ]
    if iteration % 2:
        reqs.reverse()
    replies = {r.path.rsplit("/", 1)[-1]: rep for r, rep in zip(reqs, send_many(local_api, reqs))}
    refund_reply, checkin_reply = replies["refunds"], replies["check-in"]
    if refund_reply.status == 201:
        assert_error(checkin_reply, 409, "ticket_void")
        assert shop.remaining(tt) == 5
    else:
        assert checkin_reply.status == 200
        assert_error(refund_reply, 409, "ticket_checked_in")
        assert shop.remaining(tt) == 4
