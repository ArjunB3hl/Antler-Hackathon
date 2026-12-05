"""Addendum B spec-gap audit (orders): one test per published sentence nothing else proved.

Sections 1 "Using a code", 2 "What a ticket costs", 3 "Buying seats", 4 "Who sees the code"
(GET /api/orders/{id}). Through the public API; `test_db_assisted_*` tests also use
GATEHOUSE_COMPOSE. Never prints tokens, codes or emails.
"""

from __future__ import annotations

import uuid

from tests.db_assist import db_sql, require_app_base_url  # noqa: F401  (db_sql is a fixture)
from tests.http_harness import Request
from tests.orders_assist import (  # noqa: F401  (shop is a fixture)
    assert_error, holds_reconcile, line, new_event, publish, register, send_many, shop,
)
from tests.test_orders_addendum_b import (
    checkout, get_order, pay, priced_type, promo, promo_redemptions, seat_map, seated_type, seats,
    set_tax,
)

require_app_base_url()


def refund_all(api, shop, order_id: str, ticket_ids: list[str]):
    return api.send(Request("POST", f"/api/orgs/{shop.org_id}/orders/{order_id}/refunds",
                            {"ticket_ids": ticket_ids}, shop.owner.auth(uuid.uuid4().hex)))


def error_message(reply) -> str:
    return reply.json()["error"]["message"]


# --- 1. Using a code -----------------------------------------------------------------------


def test_the_four_invalid_promo_cases_are_400_with_one_message(local_api, shop):
    a, b = priced_type(shop, price=1000), priced_type(shop, price=1000)
    promo(shop, "SLEEPING", active=False)
    promo(shop, "LATER", starts_at="2027-06-01T00:00:00Z")
    promo(shop, "BYGONE", ends_at="2026-01-01T00:00:00Z")
    promo(shop, "BONLY", ticket_type_ids=[b])
    other = new_event(local_api, shop.owner, shop.org_id)
    reply = local_api.send(Request("POST", f"/api/orgs/{shop.org_id}/events/{other}/promo-codes",
                                   {"code": "ELSEWHERE", "discount_type": "percent", "discount_value": 10},
                                   shop.owner.auth()))
    assert reply.status == 201
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)

    messages = set()
    for code in ("NOSUCHCODE", "ELSEWHERE", "SLEEPING", "LATER", "BYGONE", "BONLY", "ab"):
        reply = checkout(local_api, buyer, shop, [line(a)], code=code)
        assert_error(reply, 400, "invalid_promo_code")
        messages.add(error_message(reply))
    assert len(messages) == 1
    # Nothing was held or redeemed by any of them.
    assert shop.remaining(a) == 50
    # The type-limited code still works on an order that has an eligible type.
    assert checkout(local_api, buyer, shop, [line(a), line(b)], code="bonly").status == 201


def test_db_assisted_a_paid_then_refunded_first_order_still_blocks_a_second_use(local_api, shop, db_sql):
    tt = priced_type(shop, price=1000)
    pid = promo(shop, "KEEPIT")
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)
    o = checkout(local_api, buyer, shop, [line(tt, 2)], code="KEEPIT").json()["order"]
    tickets = pay(local_api, buyer, o["id"]).json()["tickets"]
    # Paid: the code is used.
    assert_error(checkout(local_api, buyer, shop, [line(tt)], code="KEEPIT"), 409, "promo_code_already_used")
    # Refunds never release a redemption.
    assert refund_all(local_api, shop, o["id"], [t["id"] for t in tickets]).status in (200, 201)
    assert promo_redemptions(shop, pid) == 1
    assert_error(checkout(local_api, buyer, shop, [line(tt)], code="KEEPIT"), 409, "promo_code_already_used")


def test_an_order_with_many_tickets_is_one_redemption(local_api, shop):
    a, b = priced_type(shop, price=1000), priced_type(shop, price=400)
    pid = promo(shop, "BULK", max_redemptions=2)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    assert checkout(local_api, register(local_api), shop, [line(a, 5), line(b, 3)], code="BULK").status == 201
    assert promo_redemptions(shop, pid) == 1
    assert checkout(local_api, register(local_api), shop, [line(a, 4)], code="BULK").status == 201
    assert promo_redemptions(shop, pid) == 2
    assert_error(checkout(local_api, register(local_api), shop, [line(a)], code="BULK"), 409, "promo_code_exhausted")


def test_db_assisted_many_buyers_at_once_never_exceed_max_redemptions(local_api, shop, db_sql):
    tt = priced_type(shop, price=1000)
    pid = promo(shop, "THREE", max_redemptions=3)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    users = [register(local_api) for _ in range(10)]
    path = f"/api/events/{shop.event_id}/orders"
    replies = send_many(local_api, [
        Request("POST", path, {"items": [line(tt)], "promo_code": "THREE"}, u.auth(uuid.uuid4().hex))
        for u in users
    ])
    assert sorted(r.status for r in replies) == [201] * 3 + [409] * 7
    for r in replies:
        if r.status == 409:
            assert_error(r, 409, "promo_code_exhausted")
    assert promo_redemptions(shop, pid) == 3
    assert holds_reconcile(db_sql, tt)


def test_db_assisted_one_buyer_with_many_keys_at_once_redeems_once(local_api, shop, db_sql):
    tt = priced_type(shop, price=1000)
    pid = promo(shop, "JUSTONCE")
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)
    path = f"/api/events/{shop.event_id}/orders"
    replies = send_many(local_api, [
        Request("POST", path, {"items": [line(tt)], "promo_code": "JUSTONCE"}, buyer.auth(uuid.uuid4().hex))
        for _ in range(6)
    ])
    assert sorted(r.status for r in replies) == [201] + [409] * 5
    for r in replies:
        if r.status == 409:
            assert_error(r, 409, "promo_code_already_used")
    assert promo_redemptions(shop, pid) == 1
    assert holds_reconcile(db_sql, tt)


def test_the_promo_code_is_part_of_the_idempotency_body(local_api, shop):
    tt = priced_type(shop, price=1000)
    pid_a = promo(shop, "CODEA")
    pid_b = promo(shop, "CODEB")
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)

    with_code = uuid.uuid4().hex
    assert checkout(local_api, buyer, shop, [line(tt)], code="CODEA", key=with_code).status == 201
    assert_error(checkout(local_api, buyer, shop, [line(tt)], code="CODEB", key=with_code), 409, "idempotency_conflict")
    assert_error(checkout(local_api, buyer, shop, [line(tt)], key=with_code), 409, "idempotency_conflict")
    # Same code in another case is the same body: a replay, not another redemption.
    assert checkout(local_api, buyer, shop, [line(tt)], code="codea", key=with_code).status == 201

    without_code = uuid.uuid4().hex
    other = register(local_api)
    assert checkout(local_api, other, shop, [line(tt)], key=without_code).status == 201
    assert_error(checkout(local_api, other, shop, [line(tt)], code="CODEB", key=without_code),
                 409, "idempotency_conflict")
    assert (promo_redemptions(shop, pid_a), promo_redemptions(shop, pid_b)) == (1, 0)


# --- 2. What a ticket costs ----------------------------------------------------------------


def test_an_amount_discount_is_capped_at_the_price_and_never_touches_the_fee(local_api, shop):
    set_tax(shop, 1000)
    tt = priced_type(shop, price=1000, fee=100)
    promo(shop, "MINUS300", discount_type="amount", discount_value=300)
    promo(shop, "MINUSALL", discount_type="amount", discount_value=5000)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)

    o = checkout(local_api, register(local_api), shop, [line(tt, 2)], code="MINUS300").json()["order"]
    (it,) = o["items"]
    assert (it["unit_discount_cents"], it["unit_fee_cents"], it["unit_tax_cents"]) == (300, 100, 80)
    assert (o["subtotal_cents"], o["discount_cents"], o["fees_cents"], o["tax_cents"], o["total_cents"]) == (
        2000, 600, 200, 160, 1760)

    buyer = register(local_api)
    o = checkout(local_api, buyer, shop, [line(tt)], code="MINUSALL").json()["order"]
    assert (o["discount_cents"], o["fees_cents"], o["tax_cents"], o["total_cents"]) == (1000, 100, 10, 110)
    assert o["status"] == "pending"
    (ticket,) = pay(local_api, buyer, o["id"]).json()["tickets"]
    assert (ticket["price_paid_cents"], ticket["fee_cents"], ticket["tax_cents"]) == (0, 100, 10)


def test_a_zero_price_ticket_with_a_fee_is_not_free_and_a_zero_total_is(local_api, shop):
    zero_with_fee = priced_type(shop, price=0, fee=150)
    priced = priced_type(shop, price=1000, fee=0)
    pid = promo(shop, "ALLOFF", discount_value=100, ticket_type_ids=[priced])
    publish(local_api, shop.owner, shop.org_id, shop.event_id)

    o = checkout(local_api, register(local_api), shop, [line(zero_with_fee)]).json()["order"]
    assert o["status"] == "pending" and o["total_cents"] == 150 and o["paid_at"] is None

    buyer = register(local_api)
    reply = checkout(local_api, buyer, shop, [line(priced, 2)], code="ALLOFF")
    assert reply.status == 201
    body = reply.json()
    assert body["order"]["status"] == "paid" and body["order"]["total_cents"] == 0
    assert body["order"]["discount_cents"] == 2000 and body["order"]["expires_at"] is None
    assert len(body["tickets"]) == 2 and {t["price_paid_cents"] for t in body["tickets"]} == {0}
    assert promo_redemptions(shop, pid) == 1
    assert shop.remaining(priced) == 48


# --- 3. Buying seats -----------------------------------------------------------------------


def test_seat_line_shape_errors_are_400_validation_error(local_api, shop):
    seated = seated_type(shop, ["A1", "A2", "A3"])
    plain = priced_type(shop, price=500)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)
    cases = [
        [line(seated, 1)],                           # quantity for a seated type
        [seats(plain, "A1")],                        # seats for an unseated type
        [seats(seated, "Z9")],                       # unknown label
        [seats(seated, "A1", "a1")],                 # the same seat twice (case ignored)
        [seats(seated, "A1"), seats(seated, "A1")],  # the same seat twice across lines
    ]
    for lines in cases:
        assert_error(checkout(local_api, buyer, shop, lines), 400, "validation_error")
    assert seat_map(shop, seated) == {"A1": "available", "A2": "available", "A3": "available"}
    assert shop.remaining(seated) == 3 and shop.remaining(plain) == 50


def test_one_unavailable_seat_holds_nothing(local_api, shop):
    tt = seated_type(shop, ["A1", "A2", "A3"])
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    assert checkout(local_api, register(local_api), shop, [seats(tt, "A2")]).status == 201
    assert_error(checkout(local_api, register(local_api), shop, [seats(tt, "A1", "A2")]), 409, "seat_unavailable")
    assert seat_map(shop, tt) == {"A1": "available", "A2": "held", "A3": "available"}
    assert shop.remaining(tt) == 2


def test_max_per_order_counts_seats(local_api, shop):
    reply = local_api.send(Request(
        "POST", f"/api/orgs/{shop.org_id}/events/{shop.event_id}/ticket-types",
        {"name": "Box", "price_cents": 1000, "seats": ["B1", "B2", "B3", "B4"], "max_per_order": 2},
        shop.owner.auth()))
    assert reply.status == 201
    tt = reply.json()["ticket_type"]["id"]
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)
    assert_error(checkout(local_api, buyer, shop, [seats(tt, "B1", "B2", "B3")]), 400, "max_per_order_exceeded")
    assert_error(checkout(local_api, buyer, shop, [seats(tt, "B1", "B2"), seats(tt, "B3")]),
                 400, "max_per_order_exceeded")
    ok = checkout(local_api, buyer, shop, [seats(tt, "b2", "B1")])
    assert ok.status == 201
    (it,) = ok.json()["order"]["items"]
    assert it["quantity"] == 2 and it["seats"] == ["B1", "B2"]


def test_db_assisted_overlapping_seat_requests_at_once_never_share_a_seat(local_api, shop, db_sql):
    labels = [f"R{i}" for i in range(1, 9)]
    tt = seated_type(shop, labels)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    users = [register(local_api) for _ in range(7)]
    path = f"/api/events/{shop.event_id}/orders"
    # Buyer i asks for R(i+1) and R(i+2): every neighbouring pair overlaps by one seat.
    replies = send_many(local_api, [
        Request("POST", path, {"items": [seats(tt, labels[i], labels[i + 1])]}, u.auth(uuid.uuid4().hex))
        for i, u in enumerate(users)
    ])
    assert all(r.status in (201, 409) for r in replies)
    won: list[str] = []
    for r in replies:
        if r.status == 201:
            won += r.json()["order"]["items"][0]["seats"]
        else:
            assert_error(r, 409, "seat_unavailable")
    assert won and len(won) == len(set(won))
    assert {label for label, status in seat_map(shop, tt).items() if status == "held"} == set(won)
    assert shop.remaining(tt) == len(labels) - len(won)
    assert holds_reconcile(db_sql, tt)


# --- 4. Who sees the code (buyer view) --------------------------------------------------------


def test_the_buyer_view_shows_the_new_holder_email_of_a_transferred_ticket(local_api, shop):
    tt = priced_type(shop, price=1000)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer, friend = register(local_api), register(local_api)
    o = checkout(local_api, buyer, shop, [line(tt, 2)]).json()["order"]
    first, second = pay(local_api, buyer, o["id"]).json()["tickets"]
    reply = local_api.send(Request("POST", f"/api/tickets/{second['id']}/transfer",
                                   {"to_email": friend.email}, buyer.auth()))
    assert reply.status == 200
    view = {t["id"]: t for t in get_order(local_api, buyer, o["id"])["tickets"]}
    assert view[second["id"]]["holder_email"] == friend.email and "code" not in view[second["id"]]
    assert view[first["id"]]["holder_email"] == first["holder_email"] and "code" in view[first["id"]]
