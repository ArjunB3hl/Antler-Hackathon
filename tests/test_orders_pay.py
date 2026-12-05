"""Slice 3, step B: mock payment, free orders, and lock-strength races.

Run against a running stack (APP_BASE_URL is required; the module skips without it):
    APP_BASE_URL=http://127.0.0.1:18083 GATEHOUSE_COMPOSE="docker compose -p ... -f ..." \
        .venv/bin/python -m pytest -q tests/test_orders_pay.py

Tests named `test_db_assisted_*` also use GATEHOUSE_COMPOSE (tests/db_assist.py) and skip
without it. Card numbers, tokens and ticket codes are never printed.
"""

from __future__ import annotations

import time
import uuid

import pytest

from tests.db_assist import (  # noqa: F401  (db_sql and log_marker_count are fixtures)
    assert_no_markers, checked, count_markers, db_sql, log_marker_count, require_app_base_url,
)
from tests.http_harness import Request
from tests.orders_assist import (  # noqa: F401  (shop and staff_of are fixtures)
    TICKET_KEYS, assert_error, expire_now, line, order, published, register, send_many, shop,
    staff_of,
)

require_app_base_url()

SUCCESS = "4242424242424242"
DECLINE = "4000000000000002"


def pay(api, user, order_id: str, card=SUCCESS, body=None):
    payload = {"card_number": card} if body is None else body
    return api.send(Request("POST", f"/api/orders/{order_id}/pay", payload, user.auth()))


def get_order(api, user, order_id: str):
    reply = api.send(Request("GET", f"/api/orders/{order_id}", headers=user.auth()))
    assert reply.status == 200
    return reply.json()


def no_card_in(reply) -> bool:
    return SUCCESS.encode() not in reply.body and DECLINE.encode() not in reply.body


def pending_order(api, shop, buyer, *lines):
    reply = order(api, buyer, shop.event_id, list(lines))
    assert reply.status == 201 and reply.json()["order"]["status"] == "pending"
    return reply.json()["order"]


# --- acceptance ---------------------------------------------------------------------------------


def test_success_card_pays_issues_one_ticket_per_unit(local_api, shop):
    tt_a, tt_b = published(shop, 10, 10, price=1500)
    buyer = register(local_api)
    o = pending_order(local_api, shop, buyer, line(tt_a, 2), line(tt_b, 1))
    reply = pay(local_api, buyer, o["id"])
    assert reply.status == 200 and no_card_in(reply)
    data = reply.json()
    assert set(data) == {"order", "tickets"}
    paid = data["order"]
    assert paid["id"] == o["id"] and paid["status"] == "paid"
    assert paid["card_last4"] == "4242" and paid["paid_at"] is not None
    assert paid["total_cents"] == 4500 and paid["items"] == o["items"]
    tickets = data["tickets"]
    assert sorted(t["ticket_type_id"] for t in tickets) == sorted([tt_a, tt_a, tt_b])
    for t in tickets:
        assert set(t) == TICKET_KEYS
        assert t["order_id"] == o["id"] and t["event_id"] == shop.event_id
        assert t["status"] == "valid" and t["price_cents"] == 1500 and t["checked_in_at"] is None
        holder_ok = t["holder_email"] == buyer.email and t["holder_name"] == "Buyer"
        assert holder_ok  # a bare boolean: a failure never prints an email
        long_code = len(t["code"]) >= 32
        assert long_code  # a bare boolean: a failure never prints a ticket code
    distinct_codes = len({t["code"] for t in tickets})
    assert distinct_codes == 3
    # Units move from held to sold: remaining is unchanged by paying.
    assert shop.remaining(tt_a) == 8 and shop.remaining(tt_b) == 9
    same_as_get = get_order(local_api, buyer, o["id"]) == data
    assert same_as_get  # a bare boolean: a failure never prints ticket codes


def test_db_assisted_payment_writes_one_ledger_entry_for_the_total(local_api, shop, db_sql):
    (tt,) = published(shop, 10, price=2500)
    buyer = register(local_api)
    o = pending_order(local_api, shop, buyer, line(tt, 3))
    assert pay(local_api, buyer, o["id"]).status == 200
    oid = checked(o["id"])
    assert db_sql(
        f"SELECT org_id || ',' || type || ',' || amount_cents FROM ledger_entries WHERE order_id = '{oid}'"
    ) == f"{shop.org_id},payment,7500"
    assert db_sql(f"SELECT sold || ',' || held FROM ticket_types WHERE id = '{checked(tt)}'") == "3,0"
    assert db_sql(f"SELECT count(*) FROM tickets WHERE order_id = '{oid}'") == "3"


def test_decline_keeps_the_order_pending_with_its_hold_then_success_pays(local_api, shop):
    (tt,) = published(shop, 5)
    buyer = register(local_api)
    o = pending_order(local_api, shop, buyer, line(tt, 2))
    declined = pay(local_api, buyer, o["id"], DECLINE)
    assert_error(declined, 402, "payment_declined")
    assert no_card_in(declined)
    seen = get_order(local_api, buyer, o["id"])
    assert seen["order"]["status"] == "pending" and seen["tickets"] == []
    assert seen["order"]["card_last4"] is None
    assert shop.remaining(tt) == 3
    assert pay(local_api, buyer, o["id"]).status == 200
    assert shop.remaining(tt) == 3


def test_paying_again_is_409_and_changes_nothing(local_api, shop):
    (tt,) = published(shop, 5)
    buyer = register(local_api)
    o = pending_order(local_api, shop, buyer, line(tt, 2))
    first = pay(local_api, buyer, o["id"])
    assert first.status == 200
    for card in (SUCCESS, DECLINE):
        assert_error(pay(local_api, buyer, o["id"], card), 409, "invalid_order_state")
    assert get_order(local_api, buyer, o["id"]) == first.json()
    assert shop.remaining(tt) == 3


def test_db_assisted_ten_racing_pays_charge_once(local_api, shop, db_sql):
    (tt,) = published(shop, 5)
    buyer = register(local_api)
    o = pending_order(local_api, shop, buyer, line(tt, 2))
    replies = send_many(local_api, [
        Request("POST", f"/api/orders/{o['id']}/pay", {"card_number": SUCCESS}, buyer.auth())
        for _ in range(10)
    ])
    assert sorted(r.status for r in replies) == [200] + [409] * 9
    for r in replies:
        if r.status == 409:
            assert_error(r, 409, "invalid_order_state")
    oid = checked(o["id"])
    assert db_sql(f"SELECT count(*) FROM tickets WHERE order_id = '{oid}'") == "2"
    assert db_sql(f"SELECT count(*) FROM ledger_entries WHERE order_id = '{oid}'") == "1"
    assert shop.remaining(tt) == 3


# --- who may pay --------------------------------------------------------------------------------


def test_only_the_buyer_may_pay(local_api, shop):
    (tt,) = published(shop, 5)
    buyer = register(local_api)
    o = pending_order(local_api, shop, buyer, line(tt))
    assert_error(pay(local_api, register(local_api), o["id"]), 404, "not_found")
    assert_error(pay(local_api, shop.owner, o["id"]), 403, "forbidden")
    # Precedence: 404 and 403 come before a bad body.
    assert_error(pay(local_api, register(local_api), o["id"], body={"x": 1}), 404, "not_found")
    assert_error(pay(local_api, shop.owner, o["id"], body={"x": 1}), 403, "forbidden")
    reply = local_api.send(Request("POST", f"/api/orders/{o['id']}/pay", {"card_number": SUCCESS}))
    assert_error(reply, 401, "unauthenticated")
    for bad in (str(uuid.uuid4()), "nope"):
        assert_error(pay(local_api, buyer, bad), 404, "not_found")
    assert get_order(local_api, buyer, o["id"])["order"]["status"] == "pending"


def test_db_assisted_staff_who_is_not_the_buyer_gets_403(local_api, shop, staff_of):
    (tt,) = published(shop, 5)
    o = pending_order(local_api, shop, register(local_api), line(tt))
    staff = register(local_api)
    staff_of(shop.org_id, staff)
    assert_error(pay(local_api, staff, o["id"]), 403, "forbidden")


# --- card validation ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "card",
    ["4242 4242 4242 4242", "", "4242424242424243", " 4242424242424242", 4242424242424242, None, True,
     ["4242424242424242"], {"n": "4242424242424242"}],
    ids=["spaced", "empty", "other-number", "leading-space", "number", "null", "bool", "list", "object"],
)
def test_any_other_card_value_is_invalid_card(local_api, shop, card):
    (tt,) = published(shop, 5)
    buyer = register(local_api)
    o = pending_order(local_api, shop, buyer, line(tt))
    reply = pay(local_api, buyer, o["id"], card)
    assert_error(reply, 400, "invalid_card")
    assert no_card_in(reply)
    assert get_order(local_api, buyer, o["id"])["order"]["status"] == "pending"


@pytest.mark.parametrize(
    "body",
    [{}, {"card_number": SUCCESS, "cvv": "123"}, {"card": SUCCESS}, [SUCCESS]],
    ids=["missing", "extra-field", "wrong-name", "array"],
)
def test_malformed_pay_body_is_validation_error(local_api, shop, body):
    (tt,) = published(shop, 5)
    buyer = register(local_api)
    o = pending_order(local_api, shop, buyer, line(tt))
    reply = pay(local_api, buyer, o["id"], body=body)
    assert_error(reply, 400, "validation_error")
    assert no_card_in(reply)


CARD_MARKERS = (SUCCESS, DECLINE, "4242424242424241")


def test_db_assisted_no_card_number_in_logs(local_api, shop, log_marker_count):
    (tt,) = published(shop, 5)
    buyer = register(local_api)
    for card, status in ((DECLINE, 402), (SUCCESS, 200), ("4242424242424241", 400)):
        o = pending_order(local_api, shop, buyer, line(tt))
        assert pay(local_api, buyer, o["id"], card).status == status  # the probe ran as intended
    for service in ("api", "db"):
        found = log_marker_count(service, CARD_MARKERS)
        assert_no_markers(f"{service} logs", found)


def test_the_log_scan_reports_only_a_sanitized_count():
    planted = "line one\nPOST /api/orders/x/pay card=" + SUCCESS + " trailing\n"
    found = count_markers(planted, CARD_MARKERS)
    assert found == 1
    with pytest.raises(pytest.fail.Exception) as failure:
        assert_no_markers("synthetic logs", found)
    message = str(failure.value)
    assert message == "1 forbidden marker occurrence(s) found in synthetic logs"
    assert all(marker not in message for marker in CARD_MARKERS)


# --- expiry at pay time (the order still says pending) -----------------------------------------


def test_db_assisted_paying_an_overdue_order_is_409_and_expires_it(local_api, shop, db_sql):
    (tt,) = published(shop, 2)
    buyer = register(local_api)
    o = pending_order(local_api, shop, buyer, line(tt, 2))
    expire_now(db_sql, o["id"])
    assert_error(pay(local_api, buyer, o["id"]), 409, "invalid_order_state")
    seen = get_order(local_api, buyer, o["id"])
    assert seen["order"]["status"] == "expired" and seen["tickets"] == []
    assert shop.remaining(tt) == 2
    assert db_sql(f"SELECT count(*) FROM ledger_entries WHERE order_id = '{checked(o['id'])}'") == "0"


# --- free orders --------------------------------------------------------------------------------


def test_free_order_replays_the_same_tickets_and_cannot_be_paid(local_api, shop):
    (tt,) = published(shop, 5, price=0)
    buyer = register(local_api)
    first = order(local_api, buyer, shop.event_id, [line(tt, 2)], key="free")
    assert first.status == 201 and first.json()["order"]["status"] == "paid"
    assert len(first.json()["tickets"]) == 2
    again = order(local_api, buyer, shop.event_id, [line(tt, 1), line(tt, 1)], key="free")
    assert again.status == 201 and again.body == first.body
    assert_error(pay(local_api, buyer, first.json()["order"]["id"]), 409, "invalid_order_state")
    assert shop.remaining(tt) == 3


# --- lock strength: never a 5xx, never a deadlock --------------------------------------------


def deadlocks(db_sql, settle: bool = False) -> int:
    if settle:
        time.sleep(1.5)  # backends flush their statistics at most once a second
    return int(db_sql("SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()"))


def add_type_request(shop) -> Request:
    return Request("POST", f"/api/orgs/{shop.org_id}/events/{shop.event_id}/ticket-types",
                   {"name": "Late", "price_cents": 500, "quantity": 5}, shop.owner.auth())


def test_db_assisted_pay_racing_add_ticket_type_and_publish(local_api, shop, send_together, db_sql):
    (tt,) = published(shop, 200, max_per_order=1)
    buyer = register(local_api)
    orders = [pending_order(local_api, shop, buyer, line(tt))["id"] for _ in range(100)]
    before = deadlocks(db_sql)
    publish_request = Request("POST", f"/api/orgs/{shop.org_id}/events/{shop.event_id}/publish",
                              headers=shop.owner.auth())
    for i, order_id in enumerate(orders):
        other = add_type_request(shop) if i < 50 else publish_request
        left, right = send_together(
            Request("POST", f"/api/orders/{order_id}/pay", {"card_number": SUCCESS}, buyer.auth()), other,
        )
        assert left.status == 200
        assert right.status == (201 if i < 50 else 200)
    assert deadlocks(db_sql, settle=True) == before


def test_db_assisted_create_order_racing_add_ticket_type(local_api, shop, send_together, db_sql):
    (tt,) = published(shop, 200, max_per_order=1)
    buyer = register(local_api)
    before = deadlocks(db_sql)
    for _ in range(50):
        left, right = send_together(
            Request("POST", f"/api/events/{shop.event_id}/orders", {"items": [line(tt)]},
                    buyer.auth(uuid.uuid4().hex)),
            add_type_request(shop),
        )
        assert (left.status, right.status) == (201, 201)
    assert deadlocks(db_sql, settle=True) == before
    assert shop.remaining(tt) == 150


# --- reads and cancellation racing pay ---------------------------------------------------------


def test_reads_racing_pay_see_only_the_whole_before_or_the_whole_after(local_api, shop):
    (tt,) = published(shop, 100, max_per_order=3)
    buyer = register(local_api)
    for _ in range(10):
        o = pending_order(local_api, shop, buyer, line(tt, 3))
        path = f"/api/orders/{o['id']}"
        replies = send_many(local_api, [
            Request("POST", f"{path}/pay", {"card_number": SUCCESS}, buyer.auth()),
            *[Request("GET", path, headers=buyer.auth()) for _ in range(9)],
        ])
        assert replies[0].status == 200
        for reply in replies[1:]:
            assert reply.status == 200
            seen = reply.json()
            state = (seen["order"]["status"], len(seen["tickets"]), seen["order"]["card_last4"])
            assert state in {("pending", 0, None), ("paid", 3, "4242")}


SIMULATED_EVENT_CANCEL = """
BEGIN;
SELECT 1 FROM events WHERE id = '{event}' FOR NO KEY UPDATE;
SELECT pg_sleep(0.2);
SELECT id FROM orders WHERE event_id = '{event}' ORDER BY id FOR NO KEY UPDATE;
UPDATE ticket_types t SET held = t.held - h.units
FROM (SELECT i.ticket_type_id, sum(i.quantity)::int AS units FROM order_items i
      JOIN orders o ON o.id = i.order_id
      WHERE o.event_id = '{event}' AND o.status = 'pending' GROUP BY i.ticket_type_id) h
WHERE t.id = h.ticket_type_id;
UPDATE orders SET status = 'cancelled' WHERE event_id = '{event}' AND status = 'pending';
UPDATE events SET status = 'cancelled' WHERE id = '{event}';
COMMIT;
"""


def test_db_assisted_pay_racing_an_event_cancellation_never_deadlocks(local_api, shop, db_sql):
    """Stands in for the refunds-waitlist writer's cascade (event FOR NO KEY UPDATE, then the
    event's orders ascending, then ticket types) until their route arrives through integration."""
    import threading
    import time as _time

    from tests.orders_assist import new_event, publish as publish_event

    buyer = register(local_api)
    before = deadlocks(db_sql)
    outcomes = []
    for _ in range(6):
        event = new_event(local_api, shop.owner, shop.org_id)
        tt = shop.ticket_type(10, event_id=event)
        publish_event(local_api, shop.owner, shop.org_id, event)
        o = order(local_api, buyer, event, [line(tt, 2)])
        assert o.status == 201
        order_id = o.json()["order"]["id"]
        cancel = threading.Thread(target=db_sql, args=(SIMULATED_EVENT_CANCEL.format(event=checked(event)),))
        cancel.start()
        _time.sleep(0.6)  # psql through docker compose exec takes a moment to start
        paid = pay(local_api, buyer, order_id)
        cancel.join()
        assert paid.status in (200, 409)
        if paid.status == 409:
            assert_error(paid, 409, "invalid_order_state")
        status = get_order(local_api, buyer, order_id)["order"]["status"]
        assert status == ("paid" if paid.status == 200 else "cancelled")
        outcomes.append(paid.status)
    assert deadlocks(db_sql, settle=True) == before
