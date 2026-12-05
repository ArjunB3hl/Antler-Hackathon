"""Addendum B, orders Step 3: buyer views after a transfer, the ledger identities (B5), and
orders without promo, fee, tax or seats keeping their pre-Addendum-B shape and lifecycle.

Through the public API; `test_db_assisted_*` tests also read or age rows via GATEHOUSE_COMPOSE.
Never prints tokens, codes or emails.
"""

from __future__ import annotations

import uuid

from tests.db_assist import checked, db_sql, require_app_base_url  # noqa: F401  (db_sql is a fixture)
from tests.http_harness import Request
from tests.orders_assist import (  # noqa: F401  (shop is a fixture)
    ORDER_KEYS, TICKET_KEYS, User, assert_error, expire_now, line, order, publish, published,
    register, shop,
)
from tests.test_orders_addendum_b import (
    cancel, checkout, get_order, ledger, pay, priced_type, promo, seated_type, seats, set_tax,
)

require_app_base_url()


def transfer(api, user: User, ticket_id: str, to_email: str):
    return api.send(Request("POST", f"/api/tickets/{ticket_id}/transfer", {"to_email": to_email}, user.auth()))


def my(api, user: User, what: str) -> list[dict]:
    reply = api.send(Request("GET", f"/api/me/{what}?limit=200", headers=user.auth()))
    assert reply.status == 200
    return reply.json()["items"]


# --- buyer and org views after a transfer --------------------------------------------------


def test_after_a_transfer_the_buyer_no_longer_sees_that_tickets_code_and_the_org_still_does(local_api, shop):
    tt = seated_type(shop, ["A1", "A2"], price=1000)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer, friend = register(local_api), register(local_api)
    o = checkout(local_api, buyer, shop, [seats(tt, "A1", "A2")]).json()["order"]
    paid = pay(local_api, buyer, o["id"]).json()
    by_seat = {t["seat"]: t for t in paid["tickets"]}
    assert set(by_seat) == {"A1", "A2"} and all("code" in t for t in paid["tickets"])

    assert transfer(local_api, buyer, by_seat["A2"]["id"], friend.email).status == 200

    # Buyer, GET order: both tickets listed, a code only on the one they still hold.
    view = get_order(local_api, buyer, o["id"])
    assert len(view["tickets"]) == 2
    mine = {t["seat"]: t for t in view["tickets"]}
    assert set(mine["A1"]) == TICKET_KEYS
    assert set(mine["A2"]) == TICKET_KEYS - {"code"}
    assert mine["A2"]["transfer_count"] == 1

    # Buyer, /me/orders: the same policy.
    (listed,) = [x for x in my(local_api, buyer, "orders") if x["id"] == o["id"]]
    assert set(listed) == ORDER_KEYS | {"tickets"}
    assert {t["seat"]: ("code" in t) for t in listed["tickets"]} == {"A1": True, "A2": False}

    # The new holder sees the code; the buyer's ticket list no longer has that ticket.
    (theirs,) = my(local_api, friend, "tickets")
    assert theirs["id"] == by_seat["A2"]["id"] and "code" in theirs
    assert [t["seat"] for t in my(local_api, buyer, "tickets")] == ["A1"]

    # Org owner (not the buyer), GET order: unchanged organizer view, every code.
    org_view = get_order(local_api, shop.owner, o["id"])
    assert all(set(t) == TICKET_KEYS for t in org_view["tickets"])
    # The org order list is unchanged: orders without tickets.
    reply = local_api.send(Request("GET", f"/api/orgs/{shop.org_id}/orders", headers=shop.owner.auth()))
    (row,) = [x for x in reply.json()["items"] if x["id"] == o["id"]]
    assert set(row) == ORDER_KEYS


def test_a_stranger_gets_404_on_the_order_and_no_codes_anywhere(local_api, shop):
    tt = priced_type(shop, price=500)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)
    o = checkout(local_api, buyer, shop, [line(tt)]).json()["order"]
    assert pay(local_api, buyer, o["id"]).status == 200
    stranger = register(local_api)
    assert_error(local_api.send(Request("GET", f"/api/orders/{o['id']}", headers=stranger.auth())), 404, "not_found")
    assert my(local_api, stranger, "orders") == [] and my(local_api, stranger, "tickets") == []


# --- B5: ledger identities -----------------------------------------------------------------


def refund(api, shop, order_id: str, ticket_ids: list[str]):
    return api.send(Request("POST", f"/api/orgs/{shop.org_id}/orders/{order_id}/refunds",
                            {"ticket_ids": ticket_ids}, shop.owner.auth(uuid.uuid4().hex)))


def test_db_assisted_ledger_identities_hold_after_a_partial_refund_and_an_event_cancel(local_api, shop, db_sql):
    set_tax(shop, 1000)
    tt = priced_type(shop, price=1001, fee=4)
    promo(shop, "HALF", discount_value=50)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    b1, b2 = register(local_api), register(local_api)
    o1 = checkout(local_api, b1, shop, [line(tt, 2)], code="HALF").json()["order"]   # 2 x 556
    o2 = checkout(local_api, b2, shop, [line(tt)]).json()["order"]                   # 1 x (1001+4+101)
    assert (o1["total_cents"], o2["total_cents"]) == (1112, 1106)
    t1 = pay(local_api, b1, o1["id"]).json()["tickets"]
    assert pay(local_api, b2, o2["id"]).status == 200

    # Refund one of o1's tickets: price paid + tax back (501 + 51), the fee is kept.
    assert refund(local_api, shop, o1["id"], [t1[0]["id"]]).status in (200, 201)
    s = ledger(shop)["summary"]
    assert s["gross_cents"] == 1112 + 1106
    assert s["refunded_cents"] == 552
    assert s["net_cents"] == s["gross_cents"] - s["refunded_cents"]
    assert s["fees_cents"] == 3 * 4             # every fee charged, none refunded
    assert s["tax_cents"] == 51 + 51 + 101 - 51  # tax charged minus the refunded ticket's tax

    def void_refunded() -> int:
        return int(db_sql("SELECT coalesce(sum(t.refunded_cents), 0) FROM tickets t JOIN orders o "
                          f"ON o.id = t.order_id WHERE o.event_id = '{checked(shop.event_id)}' "
                          "AND t.status = 'void'"))

    assert void_refunded() == s["refunded_cents"]

    # Cancel the event: every still-valid ticket is refunded in full (price paid + fee + tax).
    reply = local_api.send(Request("POST", f"/api/orgs/{shop.org_id}/events/{shop.event_id}/cancel",
                                   None, shop.owner.auth(uuid.uuid4().hex)))
    assert reply.status == 200
    s = ledger(shop)["summary"]
    assert s["gross_cents"] == 1112 + 1106
    assert s["refunded_cents"] == 552 + 556 + 1106
    assert s["net_cents"] == s["gross_cents"] - s["refunded_cents"]
    assert s["fees_cents"] == 4                 # only the first refund kept its fee
    assert s["tax_cents"] == 0
    assert void_refunded() == s["refunded_cents"]
    entries = ledger(shop)["items"]
    assert sum(e["amount_cents"] for e in entries if e["type"] == "payment") == s["gross_cents"]
    assert sum(e["amount_cents"] for e in entries if e["type"] == "refund") == s["refunded_cents"]


# --- orders with no promo, fee, tax or seats ------------------------------------------------


def test_db_assisted_a_plain_order_keeps_the_pre_addendum_shape_through_its_lifecycle(local_api, shop, db_sql):
    tt, = published(shop, 10, price=700)
    buyer = register(local_api)
    key = uuid.uuid4().hex
    first = order(local_api, buyer, shop.event_id, [line(tt, 2)], key=key)
    assert first.status == 201
    o = first.json()["order"]
    assert (o["subtotal_cents"], o["discount_cents"], o["fees_cents"], o["tax_cents"], o["promo_code"]) == (
        1400, 0, 0, 0, None)
    assert o["total_cents"] == o["subtotal_cents"]
    assert o["items"] == [{"ticket_type_id": tt, "quantity": 2, "unit_price_cents": 700, "unit_discount_cents": 0,
                           "unit_fee_cents": 0, "unit_tax_cents": 0, "seats": None}]
    # Replay, pay, and the tickets carry price paid = price, no fee, tax or seat.
    assert order(local_api, buyer, shop.event_id, [line(tt, 2)], key=key).json() == first.json()
    tickets = pay(local_api, buyer, o["id"]).json()["tickets"]
    assert {(t["price_cents"], t["price_paid_cents"], t["fee_cents"], t["tax_cents"], t["refunded_cents"],
             t["seat"], t["transfer_count"]) for t in tickets} == {(700, 700, 0, 0, 0, None, 0)}
    s = ledger(shop)["summary"]
    assert (s["gross_cents"], s["fees_cents"], s["tax_cents"]) == (1400, 0, 0)

    # Cancel and expiry still release the units.
    c = order(local_api, buyer, shop.event_id, [line(tt, 3)]).json()["order"]
    assert cancel(local_api, buyer, c["id"]).status == 200
    e = order(local_api, buyer, shop.event_id, [line(tt, 4)]).json()["order"]
    expire_now(db_sql, e["id"])
    # 10 - 2 sold = 8 only once the expired hold of 4 is back.
    assert order(local_api, register(local_api), shop.event_id, [line(tt, 8)]).status == 201
    assert get_order(local_api, buyer, e["id"])["order"]["status"] == "expired"
