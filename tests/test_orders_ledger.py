"""Slice 3, step B: GET /api/orgs/{orgId}/ledger and the order.paid webhook event.

Run against a running stack (APP_BASE_URL is required; the module skips without it). Tests
named `test_db_assisted_*` also use GATEHOUSE_COMPOSE (tests/db_assist.py).
"""

from __future__ import annotations

import uuid

from tests.db_assist import checked, db_sql, require_app_base_url  # noqa: F401  (db_sql is a fixture)
from tests.http_harness import Request
from tests.orders_assist import (  # noqa: F401  (shop and staff_of are fixtures)
    assert_error, line, order, published, register, send_many, shop, staff_of,
)

require_app_base_url()

SUCCESS = "4242424242424242"
ENTRY_KEYS = {"id", "org_id", "order_id", "type", "amount_cents", "created_at"}


def ledger(api, user, org_id: str, query: str = ""):
    return api.send(Request("GET", f"/api/orgs/{org_id}/ledger{query}", headers=user.auth()))


def paid_order(api, shop, buyer, *lines) -> dict:
    created = order(api, buyer, shop.event_id, list(lines))
    assert created.status == 201
    order_id = created.json()["order"]["id"]
    paid = api.send(Request("POST", f"/api/orders/{order_id}/pay", {"card_number": SUCCESS}, buyer.auth()))
    assert paid.status == 200
    return paid.json()["order"]


def test_ledger_lists_payments_oldest_first_with_a_whole_org_summary(local_api, shop):
    tt_a, tt_b, tt_free = shop.ticket_type(50, 1000), shop.ticket_type(50, 2500), shop.ticket_type(50, 0)
    from tests.orders_assist import publish
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)
    paid = [
        paid_order(local_api, shop, buyer, line(tt_a, 2)),
        paid_order(local_api, shop, buyer, line(tt_b, 1)),
        paid_order(local_api, shop, buyer, line(tt_a, 1), line(tt_b, 2)),
    ]
    # Neither a free order nor a pending one writes an entry.
    assert order(local_api, buyer, shop.event_id, [line(tt_free, 2)]).status == 201
    assert order(local_api, buyer, shop.event_id, [line(tt_a, 1)]).status == 201
    reply = ledger(local_api, shop.owner, shop.org_id)
    assert reply.status == 200
    body = reply.json()
    assert set(body) == {"items", "next_cursor", "summary"}
    assert body["next_cursor"] is None
    assert [e["order_id"] for e in body["items"]] == [o["id"] for o in paid]
    for entry, o in zip(body["items"], paid):
        assert set(entry) == ENTRY_KEYS
        assert entry["org_id"] == shop.org_id and entry["type"] == "payment"
        assert entry["amount_cents"] == o["total_cents"] and entry["created_at"].endswith("Z")
    gross = sum(o["total_cents"] for o in paid)
    assert gross == 2000 + 2500 + 6000
    assert body["summary"] == {"gross_cents": gross, "refunded_cents": 0, "net_cents": gross,
        "fees_cents": 0, "tax_cents": 0}


def test_ledger_pages_and_the_summary_covers_every_page(local_api, shop):
    (tt,) = published(shop, 50, price=700)
    buyer = register(local_api)
    ids = [paid_order(local_api, shop, buyer, line(tt))["id"] for _ in range(5)]
    seen, cursor, pages = [], None, 0
    while True:
        query = "?limit=2" + (f"&cursor={cursor}" if cursor else "")
        reply = ledger(local_api, shop.owner, shop.org_id, query)
        assert reply.status == 200
        body = reply.json()
        assert len(body["items"]) <= 2
        assert body["summary"] == {"gross_cents": 3500, "refunded_cents": 0, "net_cents": 3500,
        "fees_cents": 0, "tax_cents": 0}
        seen += [e["order_id"] for e in body["items"]]
        pages += 1
        cursor = body["next_cursor"]
        if cursor is None:
            break
    assert seen == ids and pages == 3


def test_ledger_is_per_org(local_api, shop):
    (tt,) = published(shop, 10)
    paid_order(local_api, shop, register(local_api), line(tt))
    stranger = register(local_api)
    reply = local_api.send(Request("POST", "/api/orgs", {"name": "Empty", "slug": f"e-{uuid.uuid4().hex[:16]}"},
                                   stranger.auth()))
    other_org = reply.json()["org"]["id"]
    body = ledger(local_api, stranger, other_org).json()
    assert body["items"] == [] and body["next_cursor"] is None
    assert body["summary"] == {"gross_cents": 0, "refunded_cents": 0, "net_cents": 0,
        "fees_cents": 0, "tax_cents": 0}
    # A cursor of one org's ledger is refused by another's.
    paid_order(local_api, shop, register(local_api), line(tt))
    cursor = ledger(local_api, shop.owner, shop.org_id, "?limit=1").json()["next_cursor"]
    assert cursor
    assert_error(ledger(local_api, stranger, other_org, f"?cursor={cursor}"), 400, "validation_error")


def test_ledger_access_and_bad_pagination(local_api, shop):
    published(shop, 5)
    assert_error(ledger(local_api, register(local_api), shop.org_id), 404, "not_found")
    assert_error(ledger(local_api, shop.owner, str(uuid.uuid4())), 404, "not_found")
    assert_error(ledger(local_api, shop.owner, "nope"), 404, "not_found")
    reply = local_api.send(Request("GET", f"/api/orgs/{shop.org_id}/ledger"))
    assert_error(reply, 401, "unauthenticated")
    for query in ("?limit=0", "?limit=abc", "?cursor=not-a-cursor"):
        assert_error(ledger(local_api, shop.owner, shop.org_id, query), 400, "validation_error")
    assert ledger(local_api, shop.owner, shop.org_id, "?limit=1000").status == 200


def test_db_assisted_staff_may_not_view_the_ledger(local_api, shop, staff_of):
    published(shop, 5)
    staff = register(local_api)
    staff_of(shop.org_id, staff)
    assert_error(ledger(local_api, staff, shop.org_id), 403, "forbidden")


def test_concurrent_buying_keeps_the_summary_equal_to_paid_totals(local_api, shop):
    tt_a, tt_b = published(shop, 100, 100, price=1300)
    buyers = [register(local_api) for _ in range(10)]
    created = [order(local_api, b, shop.event_id, [line(tt_a, 1 + i % 3), line(tt_b, 1)]).json()["order"]
               for i, b in enumerate(buyers)]
    replies = send_many(local_api, [
        Request("POST", f"/api/orders/{o['id']}/pay", {"card_number": SUCCESS}, b.auth())
        for o, b in zip(created, buyers)
    ])
    assert [r.status for r in replies] == [200] * 10
    body = ledger(local_api, shop.owner, shop.org_id).json()
    gross = sum(o["total_cents"] for o in created)
    assert body["summary"] == {"gross_cents": gross, "refunded_cents": 0, "net_cents": gross,
        "fees_cents": 0, "tax_cents": 0}
    assert len(body["items"]) == 10


def test_db_assisted_racing_pays_record_one_order_paid_event_without_codes(local_api, shop, db_sql):
    (tt,) = published(shop, 5)
    buyer = register(local_api)
    created = order(local_api, buyer, shop.event_id, [line(tt, 2)]).json()["order"]
    replies = send_many(local_api, [
        Request("POST", f"/api/orders/{created['id']}/pay", {"card_number": SUCCESS}, buyer.auth())
        for _ in range(5)
    ])
    assert sorted(r.status for r in replies) == [200, 409, 409, 409, 409]
    tickets = next(r for r in replies if r.status == 200).json()["tickets"]
    org, oid = checked(shop.org_id), checked(created["id"])
    where = f"org_id = '{org}' AND type = 'order.paid' AND body LIKE '%{oid}%'"
    assert db_sql(f"SELECT count(*) FROM webhook_events WHERE {where}") == "1"
    # The event body never carries ticket codes (checked inside SQL; codes are not printed).
    codes = " OR ".join(f"body LIKE '%' || '{t['code']}' || '%'" for t in tickets
                        if all(ch.isalnum() or ch in "-_" for ch in t["code"]))
    with_codes = db_sql(f"SELECT count(*) FROM webhook_events WHERE ({where}) AND ({codes})")
    assert with_codes == "0"  # only the count reaches a failure message
