"""Slice 3, step C: order cancel, the background expiry sweep, and the order and ticket lists.

Run against a running stack (APP_BASE_URL is required; the module skips without it). Tests
named `test_db_assisted_*` also use GATEHOUSE_COMPOSE (tests/db_assist.py).
"""

from __future__ import annotations

import time
import uuid

from tests.db_assist import checked, db_sql, require_app_base_url  # noqa: F401  (db_sql is a fixture)
from tests.http_harness import Request
from tests.orders_assist import (  # noqa: F401  (shop and staff_of are fixtures)
    ORDER_KEYS, TICKET_KEYS, assert_error, expire_now, holds_reconcile, line, new_event, order,
    publish, published, register, shop, staff_of,
)

require_app_base_url()

SUCCESS = "4242424242424242"


def cancel(api, user, order_id: str, body=None):
    return api.send(Request("POST", f"/api/orders/{order_id}/cancel", body, user.auth()))


def pay(api, user, order_id: str):
    return api.send(Request("POST", f"/api/orders/{order_id}/pay", {"card_number": SUCCESS}, user.auth()))


def status_of(api, user, order_id: str) -> str:
    reply = api.send(Request("GET", f"/api/orders/{order_id}", headers=user.auth()))
    assert reply.status == 200
    return reply.json()["order"]["status"]


def new_order(api, shop, buyer, *lines) -> dict:
    reply = order(api, buyer, shop.event_id, list(lines))
    assert reply.status == 201
    return reply.json()["order"]


# --- cancel -------------------------------------------------------------------------------------


def test_cancel_releases_the_hold_at_once_and_a_second_cancel_is_409(local_api, shop):
    tt_a, tt_b = published(shop, 5, 5)
    buyer = register(local_api)
    o = new_order(local_api, shop, buyer, line(tt_a, 2), line(tt_b, 1))
    assert shop.remaining(tt_a) == 3
    reply = cancel(local_api, buyer, o["id"], body={"ignored": True})
    assert reply.status == 200
    body = reply.json()
    assert set(body) == {"order"} and set(body["order"]) == ORDER_KEYS
    assert body["order"]["id"] == o["id"] and body["order"]["status"] == "cancelled"
    assert shop.remaining(tt_a) == 5 and shop.remaining(tt_b) == 5
    assert_error(cancel(local_api, buyer, o["id"]), 409, "invalid_order_state")
    assert_error(pay(local_api, buyer, o["id"]), 409, "invalid_order_state")


def test_a_paid_order_cannot_be_cancelled(local_api, shop):
    (tt,) = published(shop, 5)
    buyer = register(local_api)
    o = new_order(local_api, shop, buyer, line(tt))
    assert pay(local_api, buyer, o["id"]).status == 200
    assert_error(cancel(local_api, buyer, o["id"]), 409, "invalid_order_state")
    assert status_of(local_api, buyer, o["id"]) == "paid"
    assert shop.remaining(tt) == 4


def test_only_the_buyer_may_cancel(local_api, shop):
    (tt,) = published(shop, 5)
    buyer = register(local_api)
    o = new_order(local_api, shop, buyer, line(tt))
    assert_error(cancel(local_api, register(local_api), o["id"]), 404, "not_found")
    assert_error(cancel(local_api, shop.owner, o["id"]), 403, "forbidden")
    assert_error(local_api.send(Request("POST", f"/api/orders/{o['id']}/cancel")), 401, "unauthenticated")
    for bad in (str(uuid.uuid4()), "nope"):
        assert_error(cancel(local_api, buyer, bad), 404, "not_found")
    assert status_of(local_api, buyer, o["id"]) == "pending"


def test_db_assisted_staff_who_is_not_the_buyer_cannot_cancel(local_api, shop, staff_of):
    (tt,) = published(shop, 5)
    o = new_order(local_api, shop, register(local_api), line(tt))
    staff = register(local_api)
    staff_of(shop.org_id, staff)
    assert_error(cancel(local_api, staff, o["id"]), 403, "forbidden")


def test_cancel_racing_pay_exactly_one_wins(local_api, shop, send_together):
    (tt,) = published(shop, 50)
    buyer = register(local_api)
    outcomes = []
    for _ in range(10):
        o = new_order(local_api, shop, buyer, line(tt))
        paid, cancelled = send_together(
            Request("POST", f"/api/orders/{o['id']}/pay", {"card_number": SUCCESS}, buyer.auth()),
            Request("POST", f"/api/orders/{o['id']}/cancel", None, buyer.auth()),
        )
        assert sorted([paid.status, cancelled.status]) == [200, 409]
        final = status_of(local_api, buyer, o["id"])
        assert final == ("paid" if paid.status == 200 else "cancelled")
        outcomes.append(final)
    # Paid orders keep their unit (sold); cancelled ones gave it back.
    assert shop.remaining(tt) == 50 - outcomes.count("paid")


# --- expiry -------------------------------------------------------------------------------------


def test_db_assisted_pay_and_cancel_on_an_overdue_order_are_409_at_once(local_api, shop, db_sql):
    (tt,) = published(shop, 4)
    buyer = register(local_api)
    first, second = new_order(local_api, shop, buyer, line(tt, 2)), new_order(local_api, shop, buyer, line(tt, 2))
    expire_now(db_sql, first["id"])
    expire_now(db_sql, second["id"])
    assert_error(cancel(local_api, buyer, first["id"]), 409, "invalid_order_state")
    assert_error(pay(local_api, buyer, second["id"]), 409, "invalid_order_state")
    assert status_of(local_api, buyer, first["id"]) == "expired"
    assert status_of(local_api, buyer, second["id"]) == "expired"
    assert shop.remaining(tt) == 4


def test_db_assisted_the_sweep_expires_due_orders_without_any_other_request(local_api, shop, db_sql):
    (tt,) = published(shop, 3)
    buyer = register(local_api)
    o = new_order(local_api, shop, buyer, line(tt, 3))
    assert shop.remaining(tt) == 0
    expire_now(db_sql, o["id"])
    deadline = time.monotonic() + 10  # the sweep runs every 250 ms; generous under host load
    while time.monotonic() < deadline:
        if db_sql(f"SELECT status FROM orders WHERE id = '{checked(o['id'])}'") == "expired":
            break
        time.sleep(0.25)
    assert db_sql(f"SELECT status FROM orders WHERE id = '{checked(o['id'])}'") == "expired"
    assert shop.remaining(tt) == 3
    assert holds_reconcile(db_sql, tt)


# --- lists --------------------------------------------------------------------------------------


def walk(api, user, path: str, limit: int) -> list[dict]:
    items, cursor = [], None
    while True:
        query = f"?limit={limit}" + (f"&cursor={cursor}" if cursor else "")
        reply = api.send(Request("GET", path + query, headers=user.auth()))
        assert reply.status == 200
        body = reply.json()
        assert set(body) == {"items", "next_cursor"} and len(body["items"]) <= limit
        items += body["items"]
        cursor = body["next_cursor"]
        if cursor is None:
            return items


def test_my_orders_lists_only_mine_oldest_first(local_api, shop):
    tt_a, tt_b = published(shop, 20, 20)
    me, other = register(local_api), register(local_api)
    mine = [new_order(local_api, shop, me, line(tt_a)),
            new_order(local_api, shop, me, line(tt_b, 2), line(tt_a)),
            new_order(local_api, shop, me, line(tt_b))]
    new_order(local_api, shop, other, line(tt_a))
    assert pay(local_api, me, mine[1]["id"]).status == 200
    listed = walk(local_api, me, "/api/me/orders", 2)
    assert [o["id"] for o in listed] == [o["id"] for o in mine]
    assert all(set(o) == ORDER_KEYS | {"tickets"} for o in listed)  # Addendum B R1.5
    assert [len(o["tickets"]) for o in listed] == [0, 3, 0]
    assert all(set(t) == TICKET_KEYS for t in listed[1]["tickets"])  # buyer holds all: codes
    assert listed[1]["status"] == "paid" and listed[1]["items"] == mine[1]["items"]
    assert walk(local_api, register(local_api), "/api/me/orders", 50) == []


def test_my_tickets_lists_tickets_held_by_my_email(local_api, shop):
    (tt,) = published(shop, 20)
    me, other = register(local_api), register(local_api)
    first = new_order(local_api, shop, me, line(tt, 2))
    second = new_order(local_api, shop, me, line(tt, 1))
    new_order(local_api, shop, me, line(tt, 1))  # pending: no tickets yet
    theirs = new_order(local_api, shop, other, line(tt))
    for o, who in ((first, me), (second, me), (theirs, other)):
        assert pay(local_api, who, o["id"]).status == 200
    listed = walk(local_api, me, "/api/me/tickets", 2)
    assert [t["order_id"] for t in listed] == [first["id"], first["id"], second["id"]]
    for t in listed:
        assert set(t) == TICKET_KEYS and t["holder_email"] == me.email and t["status"] == "valid"


def test_org_orders_for_owner_and_staff_only(local_api, shop):
    (tt,) = published(shop, 20)
    second_event = new_event(local_api, shop.owner, shop.org_id)
    tt2 = shop.ticket_type(20, event_id=second_event)
    publish(local_api, shop.owner, shop.org_id, second_event)
    buyer = register(local_api)
    placed = [new_order(local_api, shop, buyer, line(tt))]
    reply = order(local_api, buyer, second_event, [line(tt2)])
    placed.append(reply.json()["order"])
    placed.append(new_order(local_api, shop, register(local_api), line(tt, 2)))
    listed = walk(local_api, shop.owner, f"/api/orgs/{shop.org_id}/orders", 2)
    assert [o["id"] for o in listed] == [o["id"] for o in placed]
    path = f"/api/orgs/{shop.org_id}/orders"
    assert_error(local_api.send(Request("GET", path, headers=buyer.auth())), 404, "not_found")
    assert_error(local_api.send(Request("GET", path)), 401, "unauthenticated")
    assert_error(local_api.send(Request("GET", f"/api/orgs/{uuid.uuid4()}/orders", headers=shop.owner.auth())),
                 404, "not_found")
    # Another org's list does not include these orders.
    stranger = register(local_api)
    other = local_api.send(Request("POST", "/api/orgs", {"name": "O", "slug": f"o-{uuid.uuid4().hex[:16]}"},
                                   stranger.auth())).json()["org"]["id"]
    assert walk(local_api, stranger, f"/api/orgs/{other}/orders", 50) == []


def test_db_assisted_staff_may_list_org_orders(local_api, shop, staff_of):
    (tt,) = published(shop, 5)
    o = new_order(local_api, shop, register(local_api), line(tt))
    staff = register(local_api)
    staff_of(shop.org_id, staff)
    listed = walk(local_api, staff, f"/api/orgs/{shop.org_id}/orders", 50)
    assert [x["id"] for x in listed] == [o["id"]]


def test_list_cursors_are_bound_to_their_list_and_bad_limits_are_400(local_api, shop):
    (tt,) = published(shop, 10)
    me = register(local_api)
    for _ in range(2):
        new_order(local_api, shop, me, line(tt))
    cursor = local_api.send(Request("GET", "/api/me/orders?limit=1", headers=me.auth())).json()["next_cursor"]
    assert cursor
    someone = register(local_api)
    for path in (f"/api/me/orders?cursor={cursor}", f"/api/me/tickets?cursor={cursor}"):
        assert_error(local_api.send(Request("GET", path, headers=someone.auth())), 400, "validation_error")
    assert_error(local_api.send(Request("GET", f"/api/orgs/{shop.org_id}/orders?cursor={cursor}",
                                        headers=shop.owner.auth())), 400, "validation_error")
    for path in ("/api/me/orders?limit=0", "/api/me/tickets?limit=x", f"/api/orgs/{shop.org_id}/orders?limit=-1"):
        user = shop.owner if "orgs" in path else me
        assert_error(local_api.send(Request("GET", path, headers=user.auth())), 400, "validation_error")
    # 404 before 400 for a non-member with a bad cursor.
    assert_error(local_api.send(Request("GET", f"/api/orgs/{shop.org_id}/orders?cursor=bad", headers=me.auth())),
                 404, "not_found")
