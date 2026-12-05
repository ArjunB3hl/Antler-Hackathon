"""Database-assisted tests for record_event, the producer API (shared contract 2).

They run the real function inside the api container on a real transaction (see
tests/webhooks_support.run_in_api). Skipped unless GATEHOUSE_COMPOSE is set.
Fresh orgs per test, so no reset is needed.
"""

from __future__ import annotations

import json
import re

from tests.webhooks_support import (  # noqa: F401  (require_own_stack is an autouse fixture)
    checked_id, create_org, insert_webhook, psql, register, require_own_stack, run_in_api,
)

TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")

_RECORD_ONCE = '''
async def main():
    data = PARAMS["data"]
    before = copy.deepcopy(data)
    outcome = "committed"
    async with await psycopg.AsyncConnection.connect(CONNINFO) as conn:
        try:
            async with conn.transaction():
                await record_event(conn, org_id=PARAMS["org_id"], event_type=PARAMS["type"], data=data)
                if PARAMS.get("rollback"):
                    raise LookupError("producer failed after recording")
        except LookupError:
            outcome = "rolled_back"
        except ValueError:
            outcome = "value_error"
    print(json.dumps({"outcome": outcome, "unchanged": data == before}))
asyncio.run(main())
'''


def _record(org_id, event_type="order.paid", data=None, rollback=False):
    return run_in_api(_RECORD_ONCE, {"org_id": org_id, "type": event_type,
                                     "data": data if data is not None else {}, "rollback": rollback})


def _events(org_id):
    out = psql(f"SELECT id, type, body FROM webhook_events WHERE org_id = '{checked_id(org_id)}' ORDER BY seq")
    return [line.split("|", 2) for line in out.splitlines() if line]


def _deliveries(org_id):
    out = psql(
        "SELECT d.webhook_id, d.event_id FROM webhook_deliveries d JOIN webhook_events e ON e.id = d.event_id "
        f"WHERE e.org_id = '{checked_id(org_id)}' ORDER BY d.seq"
    )
    return [tuple(line.split("|")) for line in out.splitlines() if line]


def test_db_assisted_fan_out_reaches_only_live_subscribed_webhooks_of_the_org(local_api):
    owner = register(local_api)
    org = create_org(local_api, owner)
    other_org = create_org(local_api, owner)
    subscribed = insert_webhook(org, ["order.paid", "order.refunded"])
    insert_webhook(org, ["ticket.checked_in"])                 # not subscribed to the type
    insert_webhook(org, ["order.paid"], deleted=True)          # deleted
    insert_webhook(other_org, ["order.paid"])                  # another tenant

    data = {"order": {"id": "o-1", "total_cents": 5000, "status": "paid",
                      "tickets": [{"id": "t-1", "code": "never-sent", "holder_email": "a@b.test"}]}}
    result = _record(org, "order.paid", data)
    assert result == {"outcome": "committed", "unchanged": True}

    events = _events(org)
    assert len(events) == 1
    event_id, event_type, body = events[0]
    assert event_type == "order.paid"
    parsed = json.loads(body)
    assert list(parsed) == ["id", "type", "created_at", "data"]
    assert parsed["id"] == event_id
    assert parsed["type"] == "order.paid"
    assert TIMESTAMP_RE.fullmatch(parsed["created_at"])
    assert parsed["data"] == {"order": {"id": "o-1", "total_cents": 5000, "status": "paid",
                                        "tickets": [{"id": "t-1", "holder_email": "a@b.test"}]}}
    code_stored = '"code"' in body
    assert not code_stored, "a code key was stored"

    assert _deliveries(org) == [(subscribed, event_id)]
    assert _events(other_org) == []


def test_db_assisted_rollback_leaves_no_event_and_no_delivery(local_api):
    owner = register(local_api)
    org = create_org(local_api, owner)
    insert_webhook(org, ["order.refunded"])
    result = _record(org, "order.refunded", {"order": {"id": "o"}}, rollback=True)
    assert result["outcome"] == "rolled_back"
    assert _events(org) == []
    assert _deliveries(org) == []


def test_db_assisted_unknown_type_writes_nothing(local_api):
    owner = register(local_api)
    org = create_org(local_api, owner)
    insert_webhook(org, ["order.paid"])
    assert _record(org, "order.created", {})["outcome"] == "value_error"
    assert _events(org) == []


def test_db_assisted_no_subscriber_still_records_the_event_without_deliveries(local_api):
    owner = register(local_api)
    org = create_org(local_api, owner)
    assert _record(org, "event.cancelled", {"event": {"id": "e"}})["outcome"] == "committed"
    assert len(_events(org)) == 1
    assert _deliveries(org) == []


def test_db_assisted_outside_a_transaction_is_refused(local_api):
    owner = register(local_api)
    org = create_org(local_api, owner)
    insert_webhook(org, ["order.paid"])
    script = '''
async def main():
    async with await psycopg.AsyncConnection.connect(CONNINFO, autocommit=True) as conn:
        try:
            await record_event(conn, org_id=PARAMS["org_id"], event_type="order.paid", data={})
            print(json.dumps({"refused": False}))
        except RuntimeError:
            print(json.dumps({"refused": True}))
asyncio.run(main())
'''
    assert run_in_api(script, {"org_id": org}) == {"refused": True}
    assert _events(org) == []


def test_db_assisted_fifty_concurrent_producers_give_one_delivery_per_webhook_per_event(local_api):
    owner = register(local_api)
    org = create_org(local_api, owner)
    first = insert_webhook(org, ["ticket.checked_in"])
    second = insert_webhook(org, ["ticket.checked_in", "order.paid"])
    # 50 producers race through 20 direct connections: the stack's own pools already hold
    # most of Postgres's max_connections (100), so 50 extra connections would be refused.
    script = '''
CONNECTIONS = 20

async def main():
    conns = [await psycopg.AsyncConnection.connect(CONNINFO) for _ in range(CONNECTIONS)]
    free = asyncio.Queue()
    for c in conns:
        free.put_nowait(c)
    start = asyncio.Event()

    async def one(i):
        await start.wait()
        conn = await free.get()
        try:
            async with conn.transaction():
                await record_event(conn, org_id=PARAMS["org_id"], event_type="ticket.checked_in",
                                   data={"ticket": {"id": f"t-{i}", "code": "never-sent"}})
        finally:
            free.put_nowait(conn)

    try:
        tasks = [asyncio.create_task(one(i)) for i in range(50)]
        await asyncio.sleep(0.5)
        start.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        for c in conns:
            await c.close()
    print(json.dumps({"failures": sum(1 for r in results if isinstance(r, BaseException))}))
asyncio.run(main())
'''
    assert run_in_api(script, {"org_id": org}) == {"failures": 0}
    events = _events(org)
    assert len(events) == 50
    assert len({e[0] for e in events}) == 50
    code_stored = any('"code"' in e[2] for e in events)
    assert not code_stored, "a code key was stored"
    deliveries = _deliveries(org)
    assert len(deliveries) == 100
    assert len(set(deliveries)) == 100
    assert {d[0] for d in deliveries} == {first, second}
    per_event = {}
    for webhook_id, event_id in deliveries:
        per_event.setdefault(event_id, set()).add(webhook_id)
    assert all(v == {first, second} for v in per_event.values())
