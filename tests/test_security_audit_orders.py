"""Regression tests for the security audit of 5 December 2026: order and ticket work bounds.

Finding 1  (ticket inserts are batched; GET /api/me/orders hydrates only the returned orders)
Finding 14 (a summed quantity too large to print is refused with the usual 400, not a 500)
Finding 15 (more seat labels than a type can have are refused before any lock or lookup)

Public API only, fresh fixtures, bounded sizes. Run against a disposable stack:
    APP_BASE_URL=http://127.0.0.1:<port> python -m pytest -q tests/test_security_audit_orders.py
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from tests.db_assist import require_app_base_url
from tests.http_harness import Request
from tests.orders_assist import (  # noqa: F401  (shop is a fixture)
    assert_error, line, order, published, register, shop,
)
from app.routes.order_lists import PAGE_TICKET_BUDGET, _within_ticket_budget

require_app_base_url()


def test_an_order_larger_than_one_insert_batch_gets_every_ticket_once(local_api, shop):
    (tt,) = published(shop, 700, price=0, max_per_order=700)
    buyer = register(local_api)
    reply = order(local_api, buyer, shop.event_id, [line(tt, 601)])
    assert reply.status == 201
    body = reply.json()
    assert body["order"]["status"] == "paid"            # a zero-total order is paid at once
    tickets = body["tickets"]
    assert len(tickets) == 601
    assert len({t["id"] for t in tickets}) == 601
    assert len({t["code"] for t in tickets}) == 601
    assert {t["ticket_type_id"] for t in tickets} == {tt}
    assert shop.remaining(tt) == 99
    # The same order read back lists the same tickets in the same order.
    again = local_api.send(Request("GET", f"/api/orders/{body['order']['id']}", None, buyer.auth()))
    assert again.status == 200
    assert [t["id"] for t in again.json()["tickets"]] == [t["id"] for t in tickets]


def test_my_orders_pages_carry_the_tickets_of_exactly_the_returned_orders(local_api, shop):
    (tt,) = published(shop, 50, price=0, max_per_order=10)
    buyer = register(local_api)
    made = [order(local_api, buyer, shop.event_id, [line(tt, n)]).json()["order"]["id"]
            for n in (1, 2, 3)]
    seen: list[tuple[str, int]] = []
    cursor = None
    for _ in range(5):
        path = "/api/me/orders?limit=1" + (f"&cursor={cursor}" if cursor else "")
        page = local_api.send(Request("GET", path, None, buyer.auth()))
        assert page.status == 200
        items = page.json()["items"]
        assert len(items) <= 1
        seen += [(o["id"], len(o["tickets"])) for o in items]
        cursor = page.json()["next_cursor"]
        if cursor is None:
            break
    assert seen == [(made[0], 1), (made[1], 2), (made[2], 3)]


def test_the_page_ticket_budget_keeps_whole_orders_and_at_least_one():
    rows = [("a",), ("b",), ("c",)]
    small = {"a": [("t", 2)], "b": [("t", 3)], "c": [("t", 4)]}
    assert _within_ticket_budget(rows, small) == 3
    big = {"a": [("t", PAGE_TICKET_BUDGET + 1)], "b": [("t", 1)], "c": [("t", 1)]}
    assert _within_ticket_budget(rows, big) == 1          # the first order is always returned
    edge = {"a": [("t", PAGE_TICKET_BUDGET)], "b": [("t", 1)], "c": [("t", 1)]}
    assert _within_ticket_budget(rows, edge) == 1
    assert _within_ticket_budget([], {}) == 0


def _raw_order(api_base: str, token: str, event_id: str, raw_body: str, key: str):
    request = urllib.request.Request(
        f"{api_base}/api/events/{event_id}/orders", data=raw_body.encode(), method="POST",
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": key,
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:
            return reply.status, json.loads(reply.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_two_lines_summing_past_4300_digits_get_the_usual_400_not_a_500(local_api, shop):
    import os
    (tt,) = published(shop, 50, max_per_order=4)
    buyer = register(local_api)
    huge = "9" * 4300
    raw = ('{"items":[{"ticket_type_id":"%s","quantity":%s},'
           '{"ticket_type_id":"%s","quantity":1}]}' % (tt, huge, tt))
    status, body = _raw_order(os.environ["APP_BASE_URL"].rstrip("/"), buyer.token,
                              shop.event_id, raw, "audit-14")
    assert status == 400, body
    assert body["error"]["code"] == "max_per_order_exceeded"
    assert shop.remaining(tt) == 50
    # A sane order with the same key still goes through: the refusal stored nothing.
    assert order(local_api, buyer, shop.event_id, [line(tt, 2)], key="audit-14").status == 201


def test_more_seat_labels_than_a_type_can_have_are_a_400_and_change_nothing(local_api, shop):
    reply = local_api.send(Request(
        "POST", f"/api/orgs/{shop.org_id}/events/{shop.event_id}/ticket-types",
        {"name": "Seated", "price_cents": 500, "seats": ["A1", "A2"]}, shop.owner.auth()))
    assert reply.status == 201
    tt = reply.json()["ticket_type"]["id"]
    from tests.orders_assist import publish
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)
    labels = [f"S{i}" for i in range(5001)]
    reply = local_api.send(Request(
        "POST", f"/api/events/{shop.event_id}/orders",
        {"items": [{"ticket_type_id": tt, "seats": labels}]}, buyer.auth("audit-15")))
    assert_error(reply, 400, "validation_error")
    assert reply.elapsed_ms < 2000, f"took {reply.elapsed_ms:.0f} ms"
    # The real seats are still orderable.
    ok = local_api.send(Request(
        "POST", f"/api/events/{shop.event_id}/orders",
        {"items": [{"ticket_type_id": tt, "seats": ["a1"]}]}, buyer.auth("audit-15b")))
    assert ok.status == 201


def test_resolve_seats_binds_the_baskets_keys_without_renormalizing_them():
    """Security audit 15: the Basket's keys (normalized, sorted, distinct) are bound as they are."""
    import asyncio

    from app.seats import resolve_seats

    class Conn:
        bound = None

        async def execute(self, _sql, params):
            Conn.bound = params

            class Cur:
                async def fetchall(self):
                    return []
            return Cur()

    keys = ["a1", "b2", "étage-1"]
    assert asyncio.run(resolve_seats(Conn(), "tt", keys)) == []
    assert Conn.bound == ("tt", keys) and Conn.bound[1] is keys
