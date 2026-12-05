"""Waitlist promotion from the orders paths: order cancel and expiry (sweep and pay's own check).

`app.inventory.release_inventory` hands every released unit to `app.waitlist.on_inventory_released`
in the releasing transaction, so a cancelled or expired hold goes to the first waiting user
(price > 0: a pending order holding the unit; price 0: a paid order with its ticket) before
anyone else can buy it, and only an empty waitlist puts it back on public sale.

Run against a running stack (APP_BASE_URL is required; the module skips without it). Tests
named `test_db_assisted_*` also use GATEHOUSE_COMPOSE (tests/db_assist.py) to make an order due.
"""

from __future__ import annotations

import time

from tests.db_assist import db_sql, require_app_base_url  # noqa: F401  (db_sql is a fixture)
from tests.http_harness import Request
from tests.orders_assist import (  # noqa: F401  (shop is a fixture)
    TICKET_KEYS, assert_error, expire_now, holds_reconcile, line, order, publish, published, register, shop,
)

require_app_base_url()

SUCCESS = "4242424242424242"


def wl(shop, tt: str, suffix: str = "") -> str:
    return f"/api/events/{shop.event_id}/ticket-types/{tt}/waitlist{suffix}"


def join(api, shop, tt, user) -> None:
    assert api.send(Request("POST", wl(shop, tt), headers=user.auth())).status == 201


def position(api, shop, tt, user):
    return api.send(Request("GET", wl(shop, tt, "/me"), headers=user.auth()))


def cancel(api, user, order_id: str):
    return api.send(Request("POST", f"/api/orders/{order_id}/cancel", None, user.auth()))


def pay(api, user, order_id: str):
    return api.send(Request("POST", f"/api/orders/{order_id}/pay", {"card_number": SUCCESS}, user.auth()))


def my_orders(api, user) -> list[dict]:
    reply = api.send(Request("GET", "/api/me/orders", headers=user.auth()))
    assert reply.status == 200
    return reply.json()["items"]


def my_tickets(api, user) -> list[dict]:
    reply = api.send(Request("GET", "/api/me/tickets", headers=user.auth()))
    assert reply.status == 200
    return reply.json()["items"]


def new_order(api, shop, buyer, *lines) -> dict:
    reply = order(api, buyer, shop.event_id, list(lines))
    assert reply.status == 201
    return reply.json()["order"]


def promoted_order(api, user, tt: str, price: int, status: str) -> dict:
    (o,) = my_orders(api, user)
    assert o["status"] == status and o["total_cents"] == price
    assert o["items"] == [{"ticket_type_id": tt, "quantity": 1, "unit_price_cents": price}]
    return o


def free_and_priced(shop, priced_quantity: int) -> tuple[str, str]:
    """One 0-price unit plus a priced type, so an order of both is pending (total > 0)."""
    free = shop.ticket_type(1, price=0)
    priced = shop.ticket_type(priced_quantity, price=700)
    publish(shop.api, shop.owner, shop.org_id, shop.event_id)
    return free, priced


def wait_until(predicate, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.2)
    return predicate()


# --- order cancel ---------------------------------------------------------------------------


def test_cancel_promotes_the_first_waiter_and_the_chain_continues(local_api, shop):
    (tt,) = published(shop, 1, price=500)
    buyer = register(local_api)
    held = new_order(local_api, shop, buyer, line(tt))
    w1, w2 = register(local_api), register(local_api)
    join(local_api, shop, tt, w1)
    join(local_api, shop, tt, w2)

    assert cancel(local_api, buyer, held["id"]).status == 200
    # The unit went to w1 as a pending order holding it; it never reached public sale.
    assert shop.remaining(tt) == 0
    first = promoted_order(local_api, w1, tt, 500, "pending")
    assert first["expires_at"]
    assert_error(position(local_api, shop, tt, w1), 404, "not_found")
    assert position(local_api, shop, tt, w2).json() == {"position": 1}
    assert_error(order(local_api, register(local_api), shop.event_id, [line(tt)]), 409, "sold_out")

    # w1 cancels the promoted order: the unit moves on to w2.
    assert cancel(local_api, w1, first["id"]).status == 200
    assert shop.remaining(tt) == 0
    second = promoted_order(local_api, w2, tt, 500, "pending")
    assert_error(position(local_api, shop, tt, w2), 404, "not_found")

    # w2 pays: an ordinary paid order with its ticket.
    reply = pay(local_api, w2, second["id"])
    assert reply.status == 200
    assert reply.json()["order"]["status"] == "paid"
    (ticket,) = my_tickets(local_api, w2)
    assert set(ticket) == TICKET_KEYS and ticket["ticket_type_id"] == tt and ticket["status"] == "valid"
    assert shop.remaining(tt) == 0


def test_cancel_with_an_empty_waitlist_returns_units_to_public_sale(local_api, shop):
    (tt,) = published(shop, 2, price=500)
    buyer = register(local_api)
    held = new_order(local_api, shop, buyer, line(tt, 2))
    w = register(local_api)
    join(local_api, shop, tt, w)
    assert cancel(local_api, buyer, held["id"]).status == 200
    # Two units released, one waiter: one promoted, one back on sale.
    assert shop.remaining(tt) == 1
    promoted_order(local_api, w, tt, 500, "pending")


def test_free_type_released_by_cancel_promotes_to_a_paid_order_with_its_ticket(local_api, shop):
    free, priced = free_and_priced(shop, priced_quantity=3)
    buyer = register(local_api)
    held = new_order(local_api, shop, buyer, line(free), line(priced))  # total > 0: pending
    assert held["status"] == "pending"
    w = register(local_api)
    join(local_api, shop, free, w)

    assert cancel(local_api, buyer, held["id"]).status == 200
    assert shop.remaining(free) == 0
    assert shop.remaining(priced) == 3
    o = promoted_order(local_api, w, free, 0, "paid")
    assert o["paid_at"]
    (ticket,) = my_tickets(local_api, w)
    assert ticket["order_id"] == o["id"] and ticket["ticket_type_id"] == free
    assert ticket["status"] == "valid" and ticket["price_cents"] == 0
    assert_error(position(local_api, shop, free, w), 404, "not_found")


# --- expiry ---------------------------------------------------------------------------------


def test_db_assisted_the_sweep_promotes_on_expiry_and_the_chain_continues(local_api, shop, db_sql):
    (tt,) = published(shop, 1, price=500)
    buyer = register(local_api)
    held = new_order(local_api, shop, buyer, line(tt))
    w1, w2 = register(local_api), register(local_api)
    join(local_api, shop, tt, w1)
    join(local_api, shop, tt, w2)

    expire_now(db_sql, held["id"])
    # No request touches this event: the background sweep alone expires and promotes.
    assert wait_until(lambda: len(my_orders(local_api, w1)) == 1)
    first = promoted_order(local_api, w1, tt, 500, "pending")
    assert shop.remaining(tt) == 0
    assert position(local_api, shop, tt, w2).json() == {"position": 1}

    # The promoted order expires in turn: the unit moves on to w2.
    expire_now(db_sql, first["id"])
    assert wait_until(lambda: len(my_orders(local_api, w2)) == 1)
    second = promoted_order(local_api, w2, tt, 500, "pending")
    assert shop.remaining(tt) == 0

    # And when the last waiter's hold expires, the waitlist is empty: back on public sale.
    expire_now(db_sql, second["id"])
    assert wait_until(lambda: shop.remaining(tt) == 1)
    assert holds_reconcile(db_sql, tt)


def test_db_assisted_pay_on_an_overdue_order_is_409_and_still_promotes(local_api, shop, db_sql):
    (tt,) = published(shop, 1, price=500)
    buyer = register(local_api)
    held = new_order(local_api, shop, buyer, line(tt))
    w = register(local_api)
    join(local_api, shop, tt, w)
    expire_now(db_sql, held["id"])
    # Pay judges expiry itself (or finds the sweep already did): 409 either way, and the
    # released unit has gone to the waiter, not back to public sale.
    assert_error(pay(local_api, buyer, held["id"]), 409, "invalid_order_state")
    assert wait_until(lambda: len(my_orders(local_api, w)) == 1)
    promoted_order(local_api, w, tt, 500, "pending")
    assert shop.remaining(tt) == 0
    assert holds_reconcile(db_sql, tt)


def test_db_assisted_free_type_released_by_expiry_promotes_to_a_paid_order(local_api, shop, db_sql):
    free, priced = free_and_priced(shop, priced_quantity=2)
    buyer = register(local_api)
    held = new_order(local_api, shop, buyer, line(free), line(priced))
    w = register(local_api)
    join(local_api, shop, free, w)
    expire_now(db_sql, held["id"])
    assert wait_until(lambda: len(my_tickets(local_api, w)) == 1)
    o = promoted_order(local_api, w, free, 0, "paid")
    (ticket,) = my_tickets(local_api, w)
    assert ticket["order_id"] == o["id"] and ticket["status"] == "valid"
    assert shop.remaining(free) == 0 and shop.remaining(priced) == 2
    assert holds_reconcile(db_sql, free, priced)
