"""Slice 3, step A: creating orders under competition, idempotency and order reads.

Run against a running stack:
    APP_BASE_URL=http://127.0.0.1:8080 .venv/bin/python -m pytest -q tests/test_orders.py

Fresh users, orgs and events per test; no database reset needed. Tokens and ticket codes
are never printed. Tests named `test_db_assisted_*` also read the database through
GATEHOUSE_COMPOSE (see tests/db_assist.py) and are skipped when it is unset.
"""

from __future__ import annotations

import uuid

import pytest

from tests.db_assist import checked, db_sql, require_app_base_url  # noqa: F401  (db_sql is a fixture)
from tests.http_harness import Request
from tests.orders_assist import (  # noqa: F401  (shop is a fixture)
    ORDER_KEYS, TICKET_KEYS, User, assert_error, expire_now, holds_reconcile, line, new_event,
    order, publish, published, register, send_many, shop, staff_of,
)

require_app_base_url()

# --- acceptance 1: two buyers race for the last unit ----------------------------------------


def test_two_buyers_race_for_the_last_unit_twenty_times(local_api, shop, send_together):
    first, second = register(local_api), register(local_api)
    tts = published(shop, *([1] * 20))
    for tt in tts:
        body = {"items": [line(tt)]}
        left, right = send_together(
            Request("POST", f"/api/events/{shop.event_id}/orders", body, first.auth(uuid.uuid4().hex)),
            Request("POST", f"/api/events/{shop.event_id}/orders", body, second.auth(uuid.uuid4().hex)),
        )
        assert sorted([left.status, right.status]) == [201, 409]
        winner, loser = (left, right) if left.status == 201 else (right, left)
        assert_error(loser, 409, "sold_out")
        data = winner.json()
        assert set(data) == {"order", "tickets"}
        assert data["order"]["status"] == "pending"
        assert data["tickets"] == []
        assert shop.remaining(tt) == 0


def test_db_assisted_race_leaves_no_ticket_and_no_ledger_entry(local_api, shop, send_together, db_sql):
    first, second = register(local_api), register(local_api)
    (tt,) = published(shop, 1)
    body = {"items": [line(tt)]}
    left, right = send_together(
        Request("POST", f"/api/events/{shop.event_id}/orders", body, first.auth("race")),
        Request("POST", f"/api/events/{shop.event_id}/orders", body, second.auth("race")),
    )
    assert sorted([left.status, right.status]) == [201, 409]
    event = checked(shop.event_id)
    assert db_sql(f"SELECT count(*) FROM orders WHERE event_id = '{event}'") == "1"
    assert db_sql(f"SELECT count(*) FROM tickets WHERE event_id = '{event}'") == "0"
    assert db_sql(
        f"SELECT count(*) FROM ledger_entries l JOIN orders o ON o.id = l.order_id WHERE o.event_id = '{event}'"
    ) == "0"
    assert db_sql(f"SELECT sold || ',' || held FROM ticket_types WHERE id = '{checked(tt)}'") == "0,1"


def test_thirty_buyers_for_five_units(local_api, shop):
    (tt,) = published(shop, 5)
    buyers = [register(local_api) for _ in range(30)]
    replies = send_many(local_api, [
        Request("POST", f"/api/events/{shop.event_id}/orders", {"items": [line(tt)]}, b.auth(uuid.uuid4().hex))
        for b in buyers
    ])
    statuses = sorted(r.status for r in replies)
    assert statuses == [201] * 5 + [409] * 25
    for r in replies:
        if r.status == 409:
            assert_error(r, 409, "sold_out")
    assert shop.remaining(tt) == 0


# --- acceptance 2: replay ------------------------------------------------------------------


def test_replay_returns_the_original_response_byte_for_byte(local_api, shop):
    tt_a, tt_b = published(shop, 10, 10)
    buyer = register(local_api)
    first = order(local_api, buyer, shop.event_id, [line(tt_a, 2), line(tt_b, 1)], key="replay-key")
    assert first.status == 201
    for items in (
        [line(tt_a, 2), line(tt_b, 1)],
        [line(tt_b, 1), line(tt_a, 2)],  # reordered
        [line(tt_a, 1), line(tt_b, 1), line(tt_a, 1)],  # split
    ):
        again = order(local_api, buyer, shop.event_id, items, key="replay-key")
        assert again.status == 201
        assert again.body == first.body
    assert shop.remaining(tt_a) == 8 and shop.remaining(tt_b) == 9


def test_db_assisted_replay_creates_one_order_row(local_api, shop, db_sql):
    (tt,) = published(shop, 3)
    buyer = register(local_api)
    for _ in range(3):
        assert order(local_api, buyer, shop.event_id, [line(tt)], key="once").status == 201
    assert db_sql(f"SELECT count(*) FROM orders WHERE user_id = '{checked(buyer.id)}'") == "1"


def test_replay_after_sell_out_is_still_the_original_201(local_api, shop):
    (tt,) = published(shop, 1)
    buyer = register(local_api)
    first = order(local_api, buyer, shop.event_id, [line(tt)], key="k")
    assert first.status == 201 and shop.remaining(tt) == 0
    again = order(local_api, buyer, shop.event_id, [line(tt)], key="k")
    assert again.status == 201 and again.body == first.body


def test_twenty_concurrent_requests_with_one_key_make_one_order(local_api, shop):
    (tt,) = published(shop, 50)
    buyer = register(local_api)
    body = {"items": [line(tt, 3)]}
    replies = send_many(local_api, [
        Request("POST", f"/api/events/{shop.event_id}/orders", body, buyer.auth("same-key"))
        for _ in range(20)
    ])
    assert [r.status for r in replies] == [201] * 20
    assert len({r.body for r in replies}) == 1
    assert shop.remaining(tt) == 47


def test_same_key_with_a_different_body_is_a_conflict(local_api, shop):
    (tt,) = published(shop, 10)
    buyer = register(local_api)
    assert order(local_api, buyer, shop.event_id, [line(tt, 1)], key="k").status == 201
    assert_error(order(local_api, buyer, shop.event_id, [line(tt, 2)], key="k"), 409, "idempotency_conflict")
    assert shop.remaining(tt) == 9


def test_same_key_for_another_event_is_a_conflict(local_api, shop):
    (tt,) = published(shop, 10)
    other_event = new_event(local_api, shop.owner, shop.org_id)
    other_tt = shop.ticket_type(10, event_id=other_event)
    publish(local_api, shop.owner, shop.org_id, other_event)
    buyer = register(local_api)
    assert order(local_api, buyer, shop.event_id, [line(tt)], key="k").status == 201
    assert_error(order(local_api, buyer, other_event, [line(other_tt)], key="k"), 409, "idempotency_conflict")
    assert shop.remaining(other_tt, other_event) == 10


def test_keys_are_scoped_per_user(local_api, shop):
    (tt,) = published(shop, 10)
    a, b = register(local_api), register(local_api)
    ra = order(local_api, a, shop.event_id, [line(tt)], key="shared")
    rb = order(local_api, b, shop.event_id, [line(tt)], key="shared")
    assert ra.status == rb.status == 201
    assert ra.json()["order"]["id"] != rb.json()["order"]["id"]
    assert shop.remaining(tt) == 8


def test_a_sold_out_attempt_does_not_use_up_its_key(local_api, shop):
    tt_gone, tt_left = published(shop, 1, 5)
    assert order(local_api, register(local_api), shop.event_id, [line(tt_gone)]).status == 201
    buyer = register(local_api)
    assert_error(order(local_api, buyer, shop.event_id, [line(tt_gone)], key="k"), 409, "sold_out")
    # Nothing was stored for "k", so a different request with it is not a conflict.
    assert order(local_api, buyer, shop.event_id, [line(tt_left)], key="k").status == 201


def test_a_rejected_request_does_not_use_up_its_key(local_api, shop):
    (tt,) = published(shop, 5, max_per_order=2)
    buyer = register(local_api)
    assert_error(order(local_api, buyer, shop.event_id, [line(tt, 3)], key="k"), 400, "max_per_order_exceeded")
    assert order(local_api, buyer, shop.event_id, [line(tt, 2)], key="k").status == 201


# --- acceptance 3: all or nothing ---------------------------------------------------------------


def test_multi_line_order_with_one_unfillable_line_changes_nothing(local_api, shop):
    tt_a, tt_b, tt_c = published(shop, 5, 1, 7)
    buyer = register(local_api)
    reply = order(local_api, buyer, shop.event_id, [line(tt_a, 2), line(tt_b, 2), line(tt_c, 3)])
    assert_error(reply, 409, "sold_out")
    assert (shop.remaining(tt_a), shop.remaining(tt_b), shop.remaining(tt_c)) == (5, 1, 7)


def test_opposite_order_two_type_orders_never_deadlock(local_api, shop, send_together):
    tt_a, tt_b = published(shop, 200, 200, max_per_order=1000)
    x, y = register(local_api), register(local_api)
    for _ in range(50):
        left, right = send_together(
            Request("POST", f"/api/events/{shop.event_id}/orders",
                    {"items": [line(tt_a), line(tt_b)]}, x.auth(uuid.uuid4().hex)),
            Request("POST", f"/api/events/{shop.event_id}/orders",
                    {"items": [line(tt_b), line(tt_a)]}, y.auth(uuid.uuid4().hex)),
        )
        assert (left.status, right.status) == (201, 201)
    assert shop.remaining(tt_a) == 100 and shop.remaining(tt_b) == 100


# --- shape ---------------------------------------------------------------------------------


def test_pending_order_shape(local_api, shop):
    tt_a, tt_b = published(shop, 10, 10)
    buyer = register(local_api)
    reply = order(local_api, buyer, shop.event_id, [line(tt_b, 2), line(tt_a, 1), line(tt_b, 1)])
    assert reply.status == 201
    data = reply.json()
    o = data["order"]
    assert set(o) == ORDER_KEYS
    assert o["user_id"] == buyer.id and o["event_id"] == shop.event_id
    assert o["status"] == "pending"
    # Lines merged per ticket type, listed in ticket-type creation order.
    assert o["items"] == [
        {"ticket_type_id": tt_a, "quantity": 1, "unit_price_cents": 1000},
        {"ticket_type_id": tt_b, "quantity": 3, "unit_price_cents": 1000},
    ]
    assert o["total_cents"] == 4000
    assert o["card_last4"] is None and o["paid_at"] is None
    assert o["expires_at"].endswith("Z") and o["expires_at"] > o["created_at"]
    assert data["tickets"] == []


def test_get_order_buyer_and_org_owner_see_it_a_stranger_does_not(local_api, shop):
    (tt,) = published(shop, 10)
    buyer = register(local_api)
    created = order(local_api, buyer, shop.event_id, [line(tt)])
    order_id = created.json()["order"]["id"]
    path = f"/api/orders/{order_id}"
    mine = local_api.send(Request("GET", path, headers=buyer.auth()))
    assert mine.status == 200 and mine.json() == created.json()
    assert local_api.send(Request("GET", path, headers=shop.owner.auth())).status == 200
    assert_error(local_api.send(Request("GET", path, headers=register(local_api).auth())), 404, "not_found")
    assert_error(local_api.send(Request("GET", path)), 401, "unauthenticated")
    assert_error(local_api.send(Request("GET", f"/api/orders/{uuid.uuid4()}", headers=buyer.auth())), 404, "not_found")
    assert_error(local_api.send(Request("GET", "/api/orders/nope", headers=buyer.auth())), 404, "not_found")


# --- validation and precedence ----------------------------------------------------------------


@pytest.mark.parametrize(
    "key", [None, "", "x" * 256, "café"], ids=["missing", "empty", "too-long", "non-ascii"]
)
def test_bad_idempotency_key_is_400(local_api, shop, key):
    (tt,) = published(shop, 5)
    buyer = register(local_api)
    headers = {"Authorization": f"Bearer {buyer.token}"}
    if key is not None:
        headers["Idempotency-Key"] = key
    reply = local_api.send(Request("POST", f"/api/events/{shop.event_id}/orders", {"items": [line(tt)]}, headers))
    assert_error(reply, 400, "validation_error")
    assert shop.remaining(tt) == 5


def test_key_bounds_are_accepted(local_api, shop):
    (tt,) = published(shop, 5)
    buyer = register(local_api)
    for key in ("k", "x" * 255, " ~!{}"):
        assert order(local_api, buyer, shop.event_id, [line(tt)], key=key).status == 201


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"items": []},
        {"items": "x"},
        {"items": [{"ticket_type_id": "TT", "quantity": 0}]},
        {"items": [{"ticket_type_id": "TT", "quantity": -1}]},
        {"items": [{"ticket_type_id": "TT", "quantity": True}]},
        {"items": [{"ticket_type_id": "TT", "quantity": 1.0}]},
        {"items": [{"ticket_type_id": "TT", "quantity": "1"}]},
        {"items": [{"quantity": 1}]},
        {"items": [{"ticket_type_id": "TT"}]},
        {"items": [{"ticket_type_id": "TT", "quantity": 1, "price_cents": 0}]},
        {"items": [{"ticket_type_id": "TT", "quantity": 1}], "total_cents": 0},
        {"items": [{"ticket_type_id": 5, "quantity": 1}]},
        [],
    ],
    ids=[
        "empty", "no-lines", "not-a-list", "zero", "negative", "bool", "float", "string",
        "no-type", "no-quantity", "extra-line-field", "extra-field", "number-id", "array",
    ],
)
def test_bad_body_is_400(local_api, shop, body):
    (tt,) = published(shop, 5)
    buyer = register(local_api)

    def fill(value):
        if isinstance(value, dict):
            return {k: (tt if v == "TT" else fill(v)) for k, v in value.items()}
        if isinstance(value, list):
            return [fill(v) for v in value]
        return value

    reply = local_api.send(Request("POST", f"/api/events/{shop.event_id}/orders", fill(body), buyer.auth("k")))
    assert_error(reply, 400, "validation_error")
    assert shop.remaining(tt) == 5


def test_ticket_type_of_another_event_unknown_or_malformed_is_400(local_api, shop):
    (tt,) = published(shop, 5)
    other_event = new_event(local_api, shop.owner, shop.org_id)
    foreign = shop.ticket_type(5, event_id=other_event)
    publish(local_api, shop.owner, shop.org_id, other_event)
    buyer = register(local_api)
    for items in ([line(foreign)], [line(tt), line(foreign)], [line(str(uuid.uuid4()))], [line("not-an-id")]):
        assert_error(order(local_api, buyer, shop.event_id, items), 400, "validation_error")
    assert shop.remaining(tt) == 5 and shop.remaining(foreign, other_event) == 5


def test_max_per_order_also_when_split_across_lines(local_api, shop):
    (tt,) = published(shop, 50, max_per_order=4)
    buyer = register(local_api)
    assert_error(order(local_api, buyer, shop.event_id, [line(tt, 5)]), 400, "max_per_order_exceeded")
    assert_error(order(local_api, buyer, shop.event_id, [line(tt, 3), line(tt, 2)]), 400, "max_per_order_exceeded")
    assert_error(order(local_api, buyer, shop.event_id, [line(tt, 10**30)]), 400, "max_per_order_exceeded")
    assert order(local_api, buyer, shop.event_id, [line(tt, 2), line(tt, 2)]).status == 201
    assert shop.remaining(tt) == 46


def test_draft_unknown_and_malformed_events_are_404(local_api, shop):
    tt = shop.ticket_type(5)  # the shop's event stays a draft
    buyer = register(local_api)
    for event_id in (shop.event_id, str(uuid.uuid4()), "not-an-id"):
        assert_error(order(local_api, buyer, event_id, [line(tt)]), 404, "not_found")


def test_no_token_is_401(local_api, shop):
    (tt,) = published(shop, 5)
    reply = local_api.send(Request("POST", f"/api/events/{shop.event_id}/orders", {"items": [line(tt)]},
                                   {"Idempotency-Key": "k"}))
    assert_error(reply, 401, "unauthenticated")
    reply = local_api.send(Request("POST", f"/api/events/{uuid.uuid4()}/orders", {"bad": 1}))
    assert_error(reply, 401, "unauthenticated")


def test_precedence_samples(local_api, shop):
    (tt,) = published(shop, 1)
    buyer = register(local_api)
    # Unknown event with a bad body and no key -> 404.
    reply = local_api.send(Request("POST", f"/api/events/{uuid.uuid4()}/orders", {"bad": 1},
                                   {"Authorization": f"Bearer {buyer.token}"}))
    assert_error(reply, 404, "not_found")
    # Sell the only unit, then a bad body on the sold-out type -> 400, not 409.
    assert order(local_api, register(local_api), shop.event_id, [line(tt)]).status == 201
    assert_error(order(local_api, buyer, shop.event_id, [line(tt, 0)]), 400, "validation_error")
    assert_error(order(local_api, buyer, shop.event_id, [line(tt, 2)]), 409, "sold_out")


# --- sales window ---------------------------------------------------------------------------------


def test_sales_window_not_open_or_already_closed_is_409(local_api, shop):
    not_yet = shop.ticket_type(5, sales_start="2029-01-01T00:00:00Z")
    over = shop.ticket_type(5, sales_end="2020-01-01T00:00:00Z")
    fine = shop.ticket_type(5, sales_start="2020-01-01T00:00:00Z", sales_end="2029-12-31T00:00:00Z")
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)
    assert_error(order(local_api, buyer, shop.event_id, [line(not_yet)]), 409, "sales_closed")
    assert_error(order(local_api, buyer, shop.event_id, [line(over)]), 409, "sales_closed")
    assert_error(order(local_api, buyer, shop.event_id, [line(fine), line(over)]), 409, "sales_closed")
    assert shop.remaining(fine) == 5
    assert order(local_api, buyer, shop.event_id, [line(fine)]).status == 201


def test_event_already_started_is_sales_closed(local_api, shop):
    started = new_event(local_api, shop.owner, shop.org_id, starts="2020-01-01T10:00", ends="2020-01-01T12:00")
    tt = shop.ticket_type(5, event_id=started)
    publish(local_api, shop.owner, shop.org_id, started)
    assert_error(order(local_api, register(local_api), started, [line(tt)]), 409, "sales_closed")
    assert shop.remaining(tt, started) == 5


def test_sales_closed_comes_before_sold_out(local_api, shop):
    over = shop.ticket_type(1, sales_end="2020-01-01T00:00:00Z")
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    assert_error(order(local_api, register(local_api), shop.event_id, [line(over, 2)]), 409, "sales_closed")


# --- expired holds (database-assisted: the hold time is 10 minutes) ------------------------------




def test_db_assisted_an_expired_hold_is_released_before_the_next_order(local_api, shop, db_sql):
    (tt,) = published(shop, 1)
    first, second = register(local_api), register(local_api)
    held = order(local_api, first, shop.event_id, [line(tt)])
    assert held.status == 201 and shop.remaining(tt) == 0
    order_id = held.json()["order"]["id"]
    expire_now(db_sql, order_id)
    # The expired hold no longer counts: the next buyer gets the unit, not sold_out.
    assert order(local_api, second, shop.event_id, [line(tt)]).status == 201
    assert shop.remaining(tt) == 0
    seen = local_api.send(Request("GET", f"/api/orders/{order_id}", headers=first.auth()))
    assert seen.json()["order"]["status"] == "expired"
    assert db_sql(f"SELECT sold || ',' || held FROM ticket_types WHERE id = '{checked(tt)}'") == "0,1"


def test_db_assisted_sweeping_crossed_holds_during_opposite_order_creates_never_5xx(
    local_api, shop, send_together, db_sql
):
    tt_a, tt_b = published(shop, 500, 500)
    x, y, z = register(local_api), register(local_api), register(local_api)
    for _ in range(10):
        # Two pending orders whose holds cross (one on B only, one on A only), both overdue.
        for tt in (tt_b, tt_a):
            expire_now(db_sql, order(local_api, z, shop.event_id, [line(tt)]).json()["order"]["id"])
        left, right = send_together(
            Request("POST", f"/api/events/{shop.event_id}/orders",
                    {"items": [line(tt_a), line(tt_b)]}, x.auth(uuid.uuid4().hex)),
            Request("POST", f"/api/events/{shop.event_id}/orders",
                    {"items": [line(tt_b), line(tt_a)]}, y.auth(uuid.uuid4().hex)),
        )
        assert (left.status, right.status) == (201, 201)
    assert shop.remaining(tt_a) == 480 and shop.remaining(tt_b) == 480
    assert holds_reconcile(db_sql, tt_a, tt_b)
    event = checked(shop.event_id)
    assert db_sql(
        f"SELECT count(*) FROM orders WHERE event_id = '{event}' AND status = 'pending' AND user_id = '{checked(z.id)}'"
    ) == "0"


# --- zero-total orders --------------------------------------------------------------------------




def test_a_free_order_is_paid_at_once_with_one_ticket_per_unit(local_api, shop):
    (tt,) = published(shop, 5, price=0)
    buyer = register(local_api)
    reply = order(local_api, buyer, shop.event_id, [line(tt, 2)])
    assert reply.status == 201
    data = reply.json()
    o = data["order"]
    assert o["status"] == "paid" and o["total_cents"] == 0
    assert o["expires_at"] is None and o["paid_at"] is not None and o["card_last4"] is None
    tickets = data["tickets"]
    assert len(tickets) == 2
    for t in tickets:
        assert set(t) == TICKET_KEYS
        assert t["order_id"] == o["id"] and t["event_id"] == shop.event_id
        assert t["ticket_type_id"] == tt and t["status"] == "valid" and t["price_cents"] == 0
        holder_ok = t["holder_email"] == buyer.email and t["holder_name"] == "Buyer"
        assert holder_ok  # a bare boolean: a failure never prints an email
        assert t["checked_in_at"] is None
    distinct_codes = len({t["code"] for t in tickets})
    assert distinct_codes == 2  # counted first: a failure never prints a ticket code
    assert shop.remaining(tt) == 3


def test_db_assisted_a_free_order_sells_without_a_hold_or_ledger_entry(local_api, shop, db_sql):
    (tt,) = published(shop, 5, price=0)
    reply = order(local_api, register(local_api), shop.event_id, [line(tt, 3)])
    assert reply.status == 201
    order_id = checked(reply.json()["order"]["id"])
    assert db_sql(f"SELECT sold || ',' || held FROM ticket_types WHERE id = '{checked(tt)}'") == "3,0"
    assert db_sql(f"SELECT count(*) FROM ledger_entries WHERE order_id = '{order_id}'") == "0"
    assert db_sql(f"SELECT count(*) FROM tickets WHERE order_id = '{order_id}'") == "3"


# --- review findings on step A (Astra) ------------------------------------------------------------


def test_one_line_of_n_and_n_unit_lines_are_the_same_request(local_api, shop):
    (tt,) = published(shop, 500, max_per_order=200)
    buyer = register(local_api)
    whole = order(local_api, buyer, shop.event_id, [line(tt, 150)], key="split-150")
    assert whole.status == 201
    split = order(local_api, buyer, shop.event_id, [line(tt)] * 150, key="split-150")
    assert split.status == 201 and split.body == whole.body
    assert shop.remaining(tt) == 350
    # And the split form is accepted on its own, first.
    other = order(local_api, buyer, shop.event_id, [line(tt)] * 150, key="split-first")
    assert other.status == 201
    assert other.json()["order"]["items"] == [{"ticket_type_id": tt, "quantity": 150, "unit_price_cents": 1000}]


def test_db_assisted_the_only_expired_hold_beyond_a_hundred_other_overdue_orders(local_api, shop, db_sql):
    tt_other, tt_wanted = published(shop, 1000, 1)
    first, second = register(local_api), register(local_api)
    held = order(local_api, first, shop.event_id, [line(tt_wanted)])
    assert held.status == 201
    expire_now(db_sql, held.json()["order"]["id"])
    # 120 more overdue pending orders on the other type of the same event, with ids that sort
    # before any random UUID, so an event-wide batch of 100 never reaches the wanted hold.
    prefix = f"00000000-{uuid.uuid4().hex[:4]}-4000-8000-"
    owner, event, other = checked(shop.owner.id), checked(shop.event_id), checked(tt_other)
    db_sql(
        "WITH new AS (SELECT '" + prefix + "' || lpad(n::text, 12, '0') AS id "
        "FROM generate_series(1, 120) AS n), "
        "o AS (INSERT INTO orders (id, user_id, event_id, status, total_cents, expires_at) "
        f"SELECT id, '{owner}', '{event}', 'pending', 1000, now() - interval '1 minute' FROM new "
        "RETURNING id), "
        "i AS (INSERT INTO order_items (order_id, ticket_type_id, quantity, unit_price_cents) "
        f"SELECT id, '{other}', 1, 1000 FROM o RETURNING 1) "
        f"UPDATE ticket_types SET held = held + (SELECT count(*) FROM i) WHERE id = '{other}'"
    )
    reply = order(local_api, second, shop.event_id, [line(tt_wanted)])
    assert reply.status == 201
    assert db_sql(f"SELECT sold || ',' || held FROM ticket_types WHERE id = '{checked(tt_wanted)}'") == "0,1"
    assert holds_reconcile(db_sql, tt_other, tt_wanted)




def test_db_assisted_staff_of_the_events_org_may_read_an_order_staff_elsewhere_may_not(
    local_api, shop, staff_of
):
    (tt,) = published(shop, 5)
    created = order(local_api, register(local_api), shop.event_id, [line(tt)])
    path = f"/api/orders/{created.json()['order']['id']}"
    same, elsewhere = register(local_api), register(local_api)
    staff_of(shop.org_id, same)
    reply = local_api.send(Request("POST", "/api/orgs", {"name": "Other", "slug": f"o-{uuid.uuid4().hex[:16]}"},
                                   shop.owner.auth()))
    staff_of(reply.json()["org"]["id"], elsewhere)
    seen = local_api.send(Request("GET", path, headers=same.auth()))
    assert seen.status == 200 and seen.json() == created.json()
    assert_error(local_api.send(Request("GET", path, headers=elsewhere.auth())), 404, "not_found")


# --- Astra's re-review of 814d5f5 -------------------------------------------------------------


def test_db_assisted_a_due_hold_being_released_by_a_failing_basket_still_sells(
    local_api, shop, send_together, db_sql
):
    published(shop, 1)
    hoarder, blocker, loser, winner = (register(local_api) for _ in range(4))
    for _ in range(20):
        wanted, gone = shop.ticket_type(1), shop.ticket_type(1)
        expire_now(db_sql, order(local_api, hoarder, shop.event_id, [line(wanted)]).json()["order"]["id"])
        assert order(local_api, blocker, shop.event_id, [line(gone)]).status == 201  # not overdue
        unfillable, single = send_together(
            Request("POST", f"/api/events/{shop.event_id}/orders",
                    {"items": [line(wanted), line(gone)]}, loser.auth(uuid.uuid4().hex)),
            Request("POST", f"/api/events/{shop.event_id}/orders",
                    {"items": [line(wanted)]}, winner.auth(uuid.uuid4().hex)),
        )
        assert_error(unfillable, 409, "sold_out")
        assert single.status == 201
        assert shop.remaining(wanted) == 0
        assert holds_reconcile(db_sql, wanted, gone)


def test_db_assisted_another_events_ticket_type_is_400_and_touches_nothing_there(local_api, shop, db_sql):
    """The foreign event's row is held by a psql session for the duration: that keeps the
    background sweep (event FOR SHARE first) away from it, while a pre-step that selected
    orders by ticket type alone (the old bug) would still expire the foreign order."""
    import threading

    (foreign,) = published(shop, 3)
    overdue = order(local_api, register(local_api), shop.event_id, [line(foreign)]).json()["order"]["id"]
    here = new_event(local_api, shop.owner, shop.org_id)
    own = shop.ticket_type(3, event_id=here)
    publish(local_api, shop.owner, shop.org_id, here)
    buyer = register(local_api)
    marker = f"hold_{uuid.uuid4().hex[:12]}"
    holder = threading.Thread(target=db_sql, args=(
        f"BEGIN; SELECT 1 FROM events WHERE id = '{checked(shop.event_id)}' FOR NO KEY UPDATE; "
        f"SELECT pg_sleep(6) AS {marker}; COMMIT;",
    ))
    holder.start()
    try:
        for _ in range(100):
            if db_sql(f"SELECT count(*) FROM pg_stat_activity WHERE query LIKE '%AS {marker}%' "
                      "AND pid <> pg_backend_pid()") == "1":
                break
        else:
            raise AssertionError("the event lock was not taken")
        expire_now(db_sql, overdue)
        for items in ([line(foreign)], [line(own), line(foreign)]):
            assert_error(order(local_api, buyer, here, items), 400, "validation_error")
        # Plain reads are not blocked by the row lock.
        assert db_sql(f"SELECT status FROM orders WHERE id = '{checked(overdue)}'") == "pending"
        assert db_sql(f"SELECT sold || ',' || held FROM ticket_types WHERE id = '{checked(foreign)}'") == "0,1"
    finally:
        holder.join()


def test_db_assisted_more_than_a_hundred_matching_overdue_holds_are_all_released(local_api, shop, db_sql):
    (tt,) = published(shop, 150)
    owner, event, wanted = checked(shop.owner.id), checked(shop.event_id), checked(tt)
    db_sql(
        "WITH o AS (INSERT INTO orders (id, user_id, event_id, status, total_cents, expires_at) "
        f"SELECT gen_random_uuid()::text, '{owner}', '{event}', 'pending', 1000, "
        "now() - interval '1 minute' FROM generate_series(1, 150) RETURNING id), "
        "i AS (INSERT INTO order_items (order_id, ticket_type_id, quantity, unit_price_cents) "
        f"SELECT id, '{wanted}', 1, 1000 FROM o RETURNING 1) "
        f"UPDATE ticket_types SET held = held + (SELECT count(*) FROM i) WHERE id = '{wanted}'"
    )
    # The background sweep may already be expiring some of them (100 per event per tick);
    # either way the first order must succeed and every overdue hold must end up released.
    assert order(local_api, register(local_api), shop.event_id, [line(tt)]).status == 201
    assert shop.remaining(tt) == 149
    assert db_sql(
        f"SELECT count(*) FROM orders WHERE event_id = '{event}' AND status = 'expired'"
    ) == "150"
    assert holds_reconcile(db_sql, tt)


def test_db_assisted_replay_wins_over_a_hidden_event(local_api, shop, db_sql):
    (tt,) = published(shop, 5)
    buyer = register(local_api)
    first = order(local_api, buyer, shop.event_id, [line(tt)], key="before-cancel")
    assert first.status == 201
    db_sql(f"UPDATE events SET status = 'cancelled' WHERE id = '{checked(shop.event_id)}'")
    again = order(local_api, buyer, shop.event_id, [line(tt)], key="before-cancel")
    assert again.status == 201 and again.body == first.body
    assert_error(order(local_api, buyer, shop.event_id, [line(tt)], key="after-cancel"), 404, "not_found")
    assert_error(order(local_api, buyer, shop.event_id, [line(tt, 2)], key="before-cancel"), 404, "not_found")
