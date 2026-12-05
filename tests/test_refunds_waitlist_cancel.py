"""Event cancellation: POST /api/orgs/{orgId}/events/{eventId}/cancel and its cascade.

    APP_BASE_URL=http://127.0.0.1:18088 GATEHOUSE_COMPOSE='docker compose -p gatehouse-e-dev ...' \
        .venv/bin/python -m pytest -q tests/test_refunds_waitlist_cancel.py
"""

from __future__ import annotations

import uuid

import pytest

from tests.http_harness import Request
from tests.refunds_waitlist_support import (
    add_member, assert_error, check_in, checked, counters, create_order, ledger, line, new_shop,
    paid_order, psql, refund, register, require_app_base_url, send_many, webhook_events, why,
)

require_app_base_url()


def cancel(api, shop, user=None):
    who = user or shop.owner
    return api.send(Request("POST", f"/api/orgs/{shop.org_id}/events/{shop.event_id}/cancel",
                            headers=who.auth()))


def tids(data) -> list[str]:
    return [t["id"] for t in data["tickets"]]


def invariants(shop, tts: list[str]) -> None:
    """After a cancel: nothing pending or paid, every ticket void, counters zero, waitlist empty,
    and refunded_cents equals the total price of every ticket voided by a refund or the cancel."""
    e = checked(shop.event_id)
    statuses = psql(f"SELECT coalesce(string_agg(DISTINCT status, ','), '') FROM orders WHERE event_id = '{e}'")
    assert not ({"pending", "paid", "partially_refunded"} & set(statuses.split(",")))
    assert psql(f"SELECT count(*) FROM tickets WHERE event_id = '{e}' AND status <> 'void'") == "0"
    for tt in tts:
        assert counters(tt) == (0, 0)
    assert psql("SELECT count(*) FROM waitlist_entries w JOIN ticket_types t ON t.id = w.ticket_type_id "
                f"WHERE t.event_id = '{e}'") == "0"
    gross, refunded, _ = ledger(shop.org_id)
    paid_tickets = int(psql(f"SELECT coalesce(sum(price_cents), 0) FROM tickets WHERE event_id = '{e}' "
                            "AND order_id IS NOT NULL"))
    assert refunded == paid_tickets
    paid_total = int(psql(f"SELECT coalesce(sum(total_cents), 0) FROM orders WHERE event_id = '{e}' "
                          "AND status IN ('paid', 'partially_refunded', 'refunded')"))
    assert gross == paid_total


# --- the route ------------------------------------------------------------------------------


def test_cancel_published_event_then_public_404_and_edits_409(local_api):
    shop = new_shop(local_api)
    tt = shop.ticket_type(5, price=0)
    shop.publish()
    reply = cancel(local_api, shop)
    assert reply.status == 200
    event = reply.json()["event"]
    assert event["id"] == shop.event_id and event["status"] == "cancelled"
    assert_error(local_api.send(Request("GET", f"/api/events/{shop.event_id}")), 404, "not_found")
    assert_error(cancel(local_api, shop), 409, "event_cancelled")
    reply = local_api.send(Request("POST", f"/api/orgs/{shop.org_id}/events/{shop.event_id}/publish",
                                   headers=shop.owner.auth()))
    assert_error(reply, 409, "event_cancelled")
    buyer = register(local_api)
    assert_error(create_order(local_api, buyer, shop.event_id, [line(tt)]), 404, "not_found")
    reply = local_api.send(Request("POST", f"/api/events/{shop.event_id}/ticket-types/{tt}/waitlist",
                                   headers=buyer.auth()))
    assert_error(reply, 404, "not_found")


def test_draft_and_started_events_can_be_cancelled(local_api):
    draft = new_shop(local_api)
    assert cancel(local_api, draft).status == 200
    past = new_shop(local_api, starts="2020-01-01T10:00", ends="2020-01-01T12:00")
    past.ticket_type(1, price=0)
    past.publish()
    assert cancel(local_api, past).json()["event"]["status"] == "cancelled"


def test_who_may_cancel(local_api):
    shop = new_shop(local_api)
    staff = register(local_api)
    add_member(local_api, shop.owner, shop.org_id, staff, "staff")
    assert_error(cancel(local_api, shop, staff), 403, "forbidden")
    assert_error(cancel(local_api, shop, register(local_api)), 404, "not_found")
    other = new_shop(local_api)
    reply = local_api.send(Request("POST", f"/api/orgs/{shop.org_id}/events/{other.event_id}/cancel",
                                   headers=staff.auth()))
    assert_error(reply, 404, "not_found")  # 404 before 403
    reply = local_api.send(Request("POST", f"/api/orgs/{shop.org_id}/events/nope/cancel", headers=shop.owner.auth()))
    assert_error(reply, 404, "not_found")
    reply = local_api.send(Request("POST", f"/api/orgs/{shop.org_id}/events/{shop.event_id}/cancel"))
    assert_error(reply, 401, "unauthenticated")
    reply = local_api.send(Request("GET", f"/api/orgs/{shop.org_id}/events/{shop.event_id}", headers=shop.owner.auth()))
    if reply.status == 200:
        assert reply.json()["event"]["status"] == "draft"


# --- the cascade ---------------------------------------------------------------------------------


def test_db_assisted_cascade_counts(local_api):
    shop = new_shop(local_api)
    a = shop.ticket_type(10, price=1000)
    b = shop.ticket_type(2, price=0)
    shop.publish()
    buyers = [register(local_api) for _ in range(5)]
    paid = paid_order(local_api, buyers[0], shop.event_id, [line(a, 2), line(b, 1)])     # 2000
    partial = paid_order(local_api, buyers[1], shop.event_id, [line(a, 3)])              # 3000
    free = paid_order(local_api, buyers[2], shop.event_id, [line(b, 1)])                 # 0
    pending = create_order(local_api, buyers[3], shop.event_id, [line(a, 2)])
    assert pending.status == 201
    assert refund(local_api, shop, partial["order"]["id"], tids(partial)[:1]).status == 201
    check_in(tids(paid)[0])
    # Type b is sold out: one person waits.
    reply = local_api.send(Request("POST", f"/api/events/{shop.event_id}/ticket-types/{b}/waitlist",
                                   headers=buyers[4].auth()))
    assert reply.status == 201
    assert ledger(shop.org_id) == (5000, 1000, 1)

    reply = cancel(local_api, shop)
    assert reply.status == 200

    e = checked(shop.event_id)
    by_status = dict(line_.split("|") for line_ in psql(
        f"SELECT id, status FROM orders WHERE event_id = '{e}'").splitlines())
    assert by_status[paid["order"]["id"]] == "refunded"
    assert by_status[partial["order"]["id"]] == "refunded"
    assert by_status[free["order"]["id"]] == "refunded"
    assert by_status[pending.json()["order"]["id"]] == "cancelled"
    # Ledger: paid (2000) + partial's two remaining (2000); nothing for the free order.
    assert ledger(shop.org_id) == (5000, 5000, 3)
    assert webhook_events(shop.org_id, "order.refunded") == 1 + 3
    assert webhook_events(shop.org_id, "event.cancelled") == 1
    assert webhook_events(shop.org_id, "waitlist.promoted") == 0
    invariants(shop, [a, b])
    body = psql(f"SELECT body FROM webhook_events WHERE org_id = '{checked(shop.org_id)}' "
                "AND type = 'event.cancelled'")
    assert '"status":"cancelled"' in body


def test_db_assisted_cancel_racing_create_orders(local_api):
    shop = new_shop(local_api)
    tt = shop.ticket_type(100, price=300)
    shop.publish()
    buyers = [register(local_api) for _ in range(20)]
    reqs = [Request("POST", f"/api/events/{shop.event_id}/orders", {"items": [line(tt)]}, u.auth(uuid.uuid4().hex))
            for u in buyers]
    reqs.insert(10, Request("POST", f"/api/orgs/{shop.org_id}/events/{shop.event_id}/cancel",
                            headers=shop.owner.auth()))
    replies = send_many(local_api, reqs)
    assert replies[10].status == 200
    for r in replies[:10] + replies[11:]:
        assert r.status in (201, 404), r.status
    invariants(shop, [tt])


@pytest.mark.parametrize("iteration", range(5))
def test_db_assisted_cancel_racing_refunds_with_a_waitlist(local_api, iteration):
    shop = new_shop(local_api)
    tt = shop.ticket_type(4, price=250)
    free_tt = shop.ticket_type(2, price=0)
    shop.publish()
    orders = [paid_order(local_api, register(local_api), shop.event_id, [line(tt, 2)]) for _ in range(2)]
    free_orders = [paid_order(local_api, register(local_api), shop.event_id, [line(free_tt, 1)]) for _ in range(2)]
    for kind in (tt, free_tt):
        for _ in range(3):
            reply = local_api.send(Request("POST", f"/api/events/{shop.event_id}/ticket-types/{kind}/waitlist",
                                           headers=register(local_api).auth()))
            assert reply.status == 201, why(reply)
    reqs = []
    for o in orders + free_orders:
        for t in tids(o):
            reqs.append(Request("POST", f"/api/orgs/{shop.org_id}/orders/{o['order']['id']}/refunds",
                                {"ticket_ids": [t]}, shop.owner.auth(uuid.uuid4().hex)))
    reqs.insert(iteration, Request("POST", f"/api/orgs/{shop.org_id}/events/{shop.event_id}/cancel",
                                   headers=shop.owner.auth()))
    replies = send_many(local_api, reqs)
    assert replies[iteration].status == 200, why(replies[iteration])
    for r in replies:
        assert r.status in (200, 201, 409), why(r)
    invariants(shop, [tt, free_tt])
    assert_no_duplicate_refund_events(shop)


def assert_no_duplicate_refund_events(shop) -> None:
    """One order.refunded per refund row, each naming its own refund row exactly once.

    Since Arjun's 2026-12-05 decision an event cancel also writes a refund row per refunded
    order and its event carries `{"refund", "order"}`, so every order.refunded has a refund.
    """
    org = checked(shop.org_id)
    out = psql(
        "SELECT count(*), count(DISTINCT body::jsonb -> 'data' -> 'refund' ->> 'id'), "
        "count(*) FILTER (WHERE NOT (body::jsonb -> 'data' ? 'refund')) "
        f"FROM webhook_events WHERE org_id = '{org}' AND type = 'order.refunded'")
    events, distinct_refunds, without_refund = (int(x) for x in out.split("|"))
    rows = int(psql(f"SELECT count(*) FROM refunds WHERE org_id = '{org}'"))
    assert (events, distinct_refunds, without_refund) == (rows, rows, 0)
    orphans = psql(
        f"SELECT count(*) FROM webhook_events w WHERE w.org_id = '{org}' AND w.type = 'order.refunded' "
        "AND NOT EXISTS (SELECT 1 FROM refunds r WHERE r.id = w.body::jsonb -> 'data' -> 'refund' ->> 'id' "
        "AND r.order_id = w.body::jsonb -> 'data' -> 'order' ->> 'id')")
    assert int(orphans) == 0


def test_db_assisted_cancel_after_promotions(local_api):
    """Refunds promote one priced (pending) and one free (paid) waiter; the cancel then clears both."""
    shop = new_shop(local_api)
    priced = shop.ticket_type(1, price=800)
    free = shop.ticket_type(1, price=0)
    shop.publish()
    a = paid_order(local_api, register(local_api), shop.event_id, [line(priced)])
    b = paid_order(local_api, register(local_api), shop.event_id, [line(free)])
    for kind in (priced, free):
        reply = local_api.send(Request("POST", f"/api/events/{shop.event_id}/ticket-types/{kind}/waitlist",
                                       headers=register(local_api).auth()))
        assert reply.status == 201
    assert refund(local_api, shop, a["order"]["id"], tids(a)).status == 201
    assert refund(local_api, shop, b["order"]["id"], tids(b)).status == 201
    assert counters(priced) == (0, 1) and counters(free) == (1, 0)
    assert webhook_events(shop.org_id, "waitlist.promoted") == 2
    assert cancel(local_api, shop).status == 200
    invariants(shop, [priced, free])
    e = checked(shop.event_id)
    assert psql(f"SELECT count(*) FROM orders WHERE event_id = '{e}' AND status = 'cancelled'") == "1"
    # The promoted free order is refunded by the cancel without a ledger entry (0 amount).
    assert ledger(shop.org_id) == (800, 800, 2)
    assert_no_duplicate_refund_events(shop)


def test_db_assisted_large_event_cancels_in_one_request(local_api):
    """10,000 paid tickets in 5,000 orders, inserted in SQL; the cancel must finish and balance.

    Heavy: run it through the host runner. The client waits up to 120 s; the elapsed time is
    printed (no secrets) so it can be reported, but no timing is asserted.
    """
    import os
    from tests.http_harness import LocalAPI
    shop = new_shop(local_api)
    tt = shop.ticket_type(10_000, price=100, max_per_order=2)
    shop.publish()
    buyer = register(local_api)
    e, t, u, org = (checked(shop.event_id), checked(tt), checked(buyer.id), checked(shop.org_id))
    psql(
        "CREATE TEMP TABLE big AS SELECT gen_random_uuid()::text AS id FROM generate_series(1, 5000); "
        f"INSERT INTO orders (id, user_id, event_id, status, total_cents, paid_at) "
        f"SELECT id, '{u}', '{e}', 'paid', 200, now() FROM big; "
        f"INSERT INTO order_items (order_id, ticket_type_id, quantity, unit_price_cents) "
        f"SELECT id, '{t}', 2, 100 FROM big; "
        "INSERT INTO tickets (id, order_id, event_id, ticket_type_id, holder_email, holder_email_key, "
        "holder_name, code, price_cents, price_paid_cents) "  # Addendum B: the paid snapshot
        f"SELECT gen_random_uuid()::text, b.id, '{e}', '{t}', 'big@example.test', 'big@example.test', 'Big', "
        "replace(gen_random_uuid()::text, '-', '') || replace(gen_random_uuid()::text, '-', ''), 100, 100 "
        "FROM big b CROSS JOIN generate_series(1, 2); "
        "INSERT INTO ledger_entries (id, org_id, order_id, type, amount_cents) "
        f"SELECT gen_random_uuid()::text, '{org}', id, 'payment', 200 FROM big; "
        f"UPDATE ticket_types SET sold = 10000 WHERE id = '{t}'"
    )
    slow = LocalAPI(os.environ["APP_BASE_URL"], timeout=120)
    reply = cancel(slow, shop)
    print(f"large cancel: status={reply.status} elapsed_ms={reply.elapsed_ms:.0f}")
    assert reply.status == 200
    invariants(shop, [tt])
    assert ledger(shop.org_id) == (1_000_000, 1_000_000, 5000)
    assert webhook_events(shop.org_id, "order.refunded") == 5000
