"""Waitlist: join, leave, position, and promotion when inventory is released.

    APP_BASE_URL=http://127.0.0.1:18088 GATEHOUSE_COMPOSE='docker compose -p gatehouse-e-dev ...' \
        .venv/bin/python -m pytest -q tests/test_refunds_waitlist_waitlist.py
"""

from __future__ import annotations

import uuid

from tests.http_harness import Request
from tests.refunds_waitlist_support import (
    assert_error, counters, create_order, line, new_shop, paid_order, refund, register,
    require_app_base_url, send_many, webhook_events,
)

require_app_base_url()


def wl(shop, tt: str, suffix: str = "") -> str:
    return f"/api/events/{shop.event_id}/ticket-types/{tt}/waitlist{suffix}"


def join(api, shop, tt, user):
    return api.send(Request("POST", wl(shop, tt), headers=user.auth()))


def leave(api, shop, tt, user):
    return api.send(Request("DELETE", wl(shop, tt), headers=user.auth()))


def position(api, shop, tt, user):
    return api.send(Request("GET", wl(shop, tt, "/me"), headers=user.auth()))


def sold_out_shop(api, price: int = 0, quantity: int = 1):
    """A published event whose only ticket type is sold out; returns (shop, tt, holder order)."""
    shop = new_shop(api)
    tt = shop.ticket_type(quantity, price=price)
    shop.publish()
    holder = register(api)
    data = paid_order(api, holder, shop.event_id, [line(tt, quantity)])
    assert shop.remaining(tt) == 0
    return shop, tt, data


def test_positions_are_first_come_first_served_and_move_up(local_api):
    shop, tt, _ = sold_out_shop(local_api)
    users = [register(local_api) for _ in range(5)]
    for n, u in enumerate(users, start=1):
        reply = join(local_api, shop, tt, u)
        assert reply.status == 201
        assert reply.json() == {"position": n}
    assert position(local_api, shop, tt, users[3]).json() == {"position": 4}
    assert leave(local_api, shop, tt, users[1]).status == 204
    assert_error(position(local_api, shop, tt, users[1]), 404, "not_found")
    assert [position(local_api, shop, tt, u).json()["position"] for u in users[:1] + users[2:]] == [1, 2, 3, 4]
    assert_error(leave(local_api, shop, tt, users[1]), 404, "not_found")
    # Rejoining goes to the back.
    assert join(local_api, shop, tt, users[1]).json() == {"position": 5}


def test_join_twice_is_409(local_api):
    shop, tt, _ = sold_out_shop(local_api)
    u = register(local_api)
    assert join(local_api, shop, tt, u).status == 201
    assert_error(join(local_api, shop, tt, u), 409, "already_on_waitlist")


def test_not_sold_out_is_409(local_api):
    shop = new_shop(local_api)
    tt = shop.ticket_type(3, price=0)
    shop.publish()
    assert_error(join(local_api, shop, tt, register(local_api)), 409, "not_sold_out")


def test_held_units_count_as_sold_out(local_api):
    shop = new_shop(local_api)
    tt = shop.ticket_type(2, price=500)
    shop.publish()
    assert create_order(local_api, register(local_api), shop.event_id, [line(tt, 2)]).status == 201
    assert join(local_api, shop, tt, register(local_api)).status == 201


def test_started_event_is_sales_closed(local_api):
    shop = new_shop(local_api, starts="2020-01-01T10:00", ends="2020-01-01T12:00")
    tt = shop.ticket_type(1, price=0)
    shop.publish()
    assert_error(join(local_api, shop, tt, register(local_api)), 409, "sales_closed")


def test_unpublished_unknown_and_foreign_types_are_404(local_api):
    shop = new_shop(local_api)
    tt = shop.ticket_type(1, price=0)
    u = register(local_api)
    assert_error(join(local_api, shop, tt, u), 404, "not_found")  # draft
    assert_error(position(local_api, shop, tt, u), 404, "not_found")
    assert_error(leave(local_api, shop, tt, u), 404, "not_found")
    shop.publish()
    other, other_tt, _ = sold_out_shop(local_api)
    assert_error(join(local_api, shop, other_tt, u), 404, "not_found")
    assert_error(join(local_api, shop, str(uuid.uuid4()), u), 404, "not_found")
    reply = local_api.send(Request("POST", f"/api/events/nope/ticket-types/{tt}/waitlist", headers=u.auth()))
    assert_error(reply, 404, "not_found")


def test_unauthenticated_is_401(local_api):
    shop, tt, _ = sold_out_shop(local_api)
    for method, suffix in (("POST", ""), ("DELETE", ""), ("GET", "/me")):
        assert_error(local_api.send(Request(method, wl(shop, tt, suffix))), 401, "unauthenticated")
    # 401 before 404.
    assert_error(local_api.send(Request("POST", f"/api/events/{uuid.uuid4()}/ticket-types/{uuid.uuid4()}/waitlist")),
                 401, "unauthenticated")


def test_free_type_promotion_on_refund_issues_a_paid_order_with_a_ticket(local_api):
    shop, tt, data = sold_out_shop(local_api, price=0, quantity=1)
    waiting = [register(local_api) for _ in range(2)]
    for u in waiting:
        assert join(local_api, shop, tt, u).status == 201
    reply = refund(local_api, shop, data["order"]["id"], [data["tickets"][0]["id"]])
    assert reply.status == 201
    assert shop.remaining(tt) == 0
    assert_error(position(local_api, shop, tt, waiting[0]), 404, "not_found")
    assert position(local_api, shop, tt, waiting[1]).json() == {"position": 1}
    tickets = local_api.send(Request("GET", "/api/me/tickets", headers=waiting[0].auth()))
    if tickets.status == 200:
        items = tickets.json()["items"]
        assert len(items) == 1 and items[0]["ticket_type_id"] == tt and items[0]["status"] == "valid"


def test_db_assisted_paid_type_promotion_holds_the_unit_and_fires_webhook(local_api):
    shop, tt, data = sold_out_shop(local_api, price=900, quantity=2)
    w = register(local_api)
    assert join(local_api, shop, tt, w).status == 201
    reply = refund(local_api, shop, data["order"]["id"], [t["id"] for t in data["tickets"]])
    assert reply.status == 201
    # One unit promoted (held), the second goes back on public sale (waitlist now empty).
    assert counters(tt) == (0, 1)
    assert shop.remaining(tt) == 1
    assert webhook_events(shop.org_id, "waitlist.promoted") == 1
    orders = local_api.send(Request("GET", "/api/me/orders", headers=w.auth()))
    if orders.status == 200:
        (o,) = orders.json()["items"]
        assert o["status"] == "pending" and o["total_cents"] == 900 and o["expires_at"]
        assert o["items"] == [{"ticket_type_id": tt, "quantity": 1, "unit_price_cents": 900,
                               "unit_discount_cents": 0, "unit_fee_cents": 0, "unit_tax_cents": 0,
                               "seats": None}]  # Addendum B item shape


def test_db_assisted_refund_raced_by_public_buyers_goes_to_the_waiting_user(local_api):
    shop, tt, data = sold_out_shop(local_api, price=400, quantity=1)
    w = register(local_api)
    assert join(local_api, shop, tt, w).status == 201
    buyers = [register(local_api) for _ in range(10)]
    reqs = [Request("POST", f"/api/orgs/{shop.org_id}/orders/{data['order']['id']}/refunds",
                    {"ticket_ids": [data["tickets"][0]["id"]]}, shop.owner.auth(uuid.uuid4().hex))]
    reqs += [Request("POST", f"/api/events/{shop.event_id}/orders", {"items": [line(tt)]},
                     b.auth(uuid.uuid4().hex)) for b in buyers]
    replies = send_many(local_api, reqs)
    assert replies[0].status == 201
    for r in replies[1:]:
        assert_error(r, 409, "sold_out")
    assert counters(tt) == (0, 1)
    assert_error(position(local_api, shop, tt, w), 404, "not_found")


def test_join_racing_a_release_never_leaves_a_waiter_beside_free_stock(local_api):
    for _ in range(5):
        shop, tt, data = sold_out_shop(local_api, price=0, quantity=1)
        w = register(local_api)
        reqs = [
            Request("POST", f"/api/orgs/{shop.org_id}/orders/{data['order']['id']}/refunds",
                    {"ticket_ids": [data["tickets"][0]["id"]]}, shop.owner.auth(uuid.uuid4().hex)),
            Request("POST", wl(shop, tt), headers=w.auth()),
        ]
        refund_reply, join_reply = send_many(local_api, reqs)
        assert refund_reply.status == 201
        if join_reply.status == 201:
            # Joined first, then promoted by the refund.
            assert shop.remaining(tt) == 0
            assert_error(position(local_api, shop, tt, w), 404, "not_found")
        else:
            assert_error(join_reply, 409, "not_sold_out")
            assert shop.remaining(tt) == 1


# --- the release hook on order cancel and expiry (wired by the orders area) -------------------


def _pending_shop(api, price: int = 600):
    """A 1-unit priced type held by one pending order; returns (shop, tt, holder, order id)."""
    shop = new_shop(api)
    tt = shop.ticket_type(1, price=price)
    shop.publish()
    holder = register(api)
    reply = create_order(api, holder, shop.event_id, [line(tt)])
    assert reply.status == 201
    return shop, tt, holder, reply.json()["order"]["id"]


def _my_orders(api, user) -> list[dict]:
    reply = api.send(Request("GET", "/api/me/orders", headers=user.auth()))
    assert reply.status == 200
    return reply.json()["items"]


def test_order_cancel_promotes_and_the_chain_continues(local_api):
    shop, tt, holder, order_id = _pending_shop(local_api)
    w1, w2 = register(local_api), register(local_api)
    assert join(local_api, shop, tt, w1).json() == {"position": 1}
    assert join(local_api, shop, tt, w2).json() == {"position": 2}
    reply = local_api.send(Request("POST", f"/api/orders/{order_id}/cancel", headers=holder.auth()))
    assert reply.status == 200
    (promoted,) = _my_orders(local_api, w1)
    assert promoted["status"] == "pending" and promoted["total_cents"] == 600
    assert position(local_api, shop, tt, w2).json() == {"position": 1}
    assert shop.remaining(tt) == 0
    # The promoted user cancels: the next one in line is promoted.
    reply = local_api.send(Request("POST", f"/api/orders/{promoted['id']}/cancel", headers=w1.auth()))
    assert reply.status == 200
    (second,) = _my_orders(local_api, w2)
    assert second["status"] == "pending"
    assert_error(position(local_api, shop, tt, w2), 404, "not_found")
    # Nobody waits now: the next release goes back on sale.
    assert local_api.send(Request("POST", f"/api/orders/{second['id']}/cancel", headers=w2.auth())).status == 200
    assert shop.remaining(tt) == 1


def test_db_assisted_expiry_promotes_before_a_public_buyer(local_api):
    from tests.refunds_waitlist_support import psql, checked
    shop, tt, _holder, order_id = _pending_shop(local_api)
    w = register(local_api)
    assert join(local_api, shop, tt, w).status == 201
    psql(f"UPDATE orders SET expires_at = now() - interval '1 second' WHERE id = '{checked(order_id)}'")
    # A public order on the type expires the overdue hold first; the unit goes to the waiter.
    assert_error(create_order(local_api, register(local_api), shop.event_id, [line(tt)]), 409, "sold_out")
    (promoted,) = _my_orders(local_api, w)
    assert promoted["status"] == "pending"
    assert psql(f"SELECT status FROM orders WHERE id = '{checked(order_id)}'") == "expired"
    assert counters(tt) == (0, 1)
