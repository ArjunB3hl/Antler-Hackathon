"""Addendum B: the `ticket.transferred` webhook, database-assisted.

The producer (door's transfer route) calls the real record_event inside its transaction with
data = {"ticket": <ticket>, "from_email": ..., "to_email": ...} and the ticketed event's id.
Here that call is made directly, the way door makes it, so these tests do not depend on the
transfer route. Recipients follow Addendum A at the instant of the transfer.

Run like tests/test_webhooks_teams.py (allow-listed receiver host, WEBHOOK_RETRY_BASE_SECONDS=0.5).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid

from tests.http_harness import Request
from tests.test_webhooks_teams import QUIET, WAIT, hook_url, receiver, world  # noqa: F401  (fixtures)
from tests.webhooks_support import (  # noqa: F401  (require_own_stack is an autouse fixture)
    checked_id, create_webhook, psql, require_own_stack, run_in_api,
)

TRANSFERRED = "ticket.transferred"


def transfer_data(tag: str) -> dict:
    """What door sends: the ticket (here with a code, as a producer mistake would include
    it), the previous and the new holder's email."""
    return {
        "ticket": {"id": f"ticket-{tag}", "event_id": "set-by-test", "seat": "B-7", "transfer_count": 1,
                   "holder_email": f"new-{tag}@example.test", "code": f"rotated-{uuid.uuid4().hex}",
                   "price_paid_cents": 1800, "fee_cents": 150, "tax_cents": 234, "refunded_cents": 0},
        "from_email": f"old-{tag}@example.test",
        "to_email": f"new-{tag}@example.test",
    }


_TRANSFER = '''
async def main():
    async with await psycopg.AsyncConnection.connect(CONNINFO) as conn:
        try:
            async with conn.transaction():
                await record_event(conn, org_id=PARAMS["org_id"], event_type="ticket.transferred",
                                   data=PARAMS["data"], ticketing_event_id=PARAMS["event_id"])
                if PARAMS["fail"]:
                    raise RuntimeError("transfer rolled back")
        except RuntimeError:
            pass
    print(json.dumps({"ok": True}))
asyncio.run(main())
'''


def fire_transfer(org_id: str, event_id: str, data: dict, *, fail: bool = False) -> None:
    out = run_in_api(_TRANSFER, {"org_id": org_id, "event_id": event_id, "data": data, "fail": fail})
    assert out == {"ok": True}


def transfer_events(org_id: str) -> list[tuple[str, str]]:
    rows = psql(f"SELECT id, coalesce(ticketing_event_id, '') FROM webhook_events "
                f"WHERE org_id = '{checked_id(org_id)}' AND type = '{TRANSFERRED}' ORDER BY seq")
    return [tuple(line.split("|")) for line in rows.splitlines() if line]


def deliveries_of(event_id: str) -> set[str]:
    rows = psql(f"SELECT webhook_id FROM webhook_deliveries WHERE event_id = '{checked_id(event_id)}'")
    return set(rows.split())


def _has_code_key(value) -> bool:
    if isinstance(value, dict):
        return "code" in value or any(_has_code_key(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_code_key(v) for v in value)
    return False


def _signed(secret: str, req) -> bool:
    ts = req.headers["X-Gatehouse-Timestamp"]
    expected = "sha256=" + hmac.new(secret.encode(), ts.encode() + b"." + req.body, hashlib.sha256).hexdigest()
    return ts.isdigit() and hmac.compare_digest(req.headers["X-Gatehouse-Signature"], expected)


def test_subscription_accepts_ticket_transferred(world):
    w = world
    reply = w.api.send(Request("POST", f"/api/orgs/{w.org}/webhooks",
                               {"url": hook_url(None, "t"), "events": [TRANSFERRED, "order.paid"]}, w.owner.auth))
    assert reply.status == 201
    assert reply.json()["webhook"]["events"] == [TRANSFERRED, "order.paid"]
    reply = w.api.send(Request("POST", f"/api/orgs/{w.org}/webhooks",
                               {"url": hook_url(None, "l"), "events": [TRANSFERRED]}, w.lead1.auth))
    assert reply.status == 201


def test_one_transfer_is_one_event_delivered_to_each_eligible_webhook(world, receiver):
    w = world
    owner_hook = create_webhook(w.api, w.owner, w.org, hook_url(receiver, "owner"), [TRANSFERRED])
    lead_hook = create_webhook(w.api, w.lead1, w.org, hook_url(receiver, "lead1"), [TRANSFERRED])
    other_lead = create_webhook(w.api, w.lead2, w.org, hook_url(receiver, "lead2"), [TRANSFERRED])
    not_subscribed = create_webhook(w.api, w.owner, w.org, hook_url(receiver, "paid-only"), ["order.paid"])
    data = transfer_data("one")

    fire_transfer(w.org, w.ev_t1, data)

    events = transfer_events(w.org)
    assert len(events) == 1 and events[0][1] == w.ev_t1
    event_id = events[0][0]
    chosen = deliveries_of(event_id)
    assert chosen == {owner_hook.id, lead_hook.id}  # lead2 leads a sibling team: not chosen
    assert other_lead.id not in chosen and not_subscribed.id not in chosen

    for tag, hook in (("owner", owner_hook), ("lead1", lead_hook)):
        got = receiver.wait_for(f"/h/{tag}", 1, WAIT)
        assert len(got) == 1, tag
        signature_ok = _signed(hook.secret, got[0])
        assert signature_ok, "signature does not verify"
        body = json.loads(got[0].body)
        assert (body["id"], body["type"]) == (event_id, TRANSFERRED)
        assert body["data"]["from_email"] == data["from_email"]
        assert body["data"]["to_email"] == data["to_email"]
        expected_ticket = {k: v for k, v in data["ticket"].items() if k != "code"}
        assert body["data"]["ticket"] == expected_ticket
        code_sent = _has_code_key(body) or data["ticket"]["code"].encode() in got[0].body
        assert not code_sent, "the rotated ticket code reached a receiver"
    receiver.wait_for("/h/lead2", 1, QUIET)
    assert receiver.for_path("/h/lead2") == [] and receiver.for_path("/h/paid-only") == []
    stored = psql(f"SELECT body FROM webhook_events WHERE id = '{checked_id(event_id)}'")
    code_stored = data["ticket"]["code"] in stored or '"code"' in stored
    assert not code_stored, "the rotated ticket code was stored"


def test_a_lead_who_does_not_lead_the_event_at_transfer_time_gets_nothing(world, receiver):
    w = world
    create_webhook(w.api, w.owner, w.org, hook_url(receiver, "owner"), [TRANSFERRED])
    create_webhook(w.api, w.lead1, w.org, hook_url(receiver, "lead1"), [TRANSFERRED])
    fire_transfer(w.org, w.ev_t2, transfer_data("sibling"))   # lead1 does not lead T2
    fire_transfer(w.org, w.ev_none, transfer_data("none"))    # nobody leads an unassigned event
    assert len(receiver.wait_for("/h/owner", 2, WAIT)) == 2
    receiver.wait_for("/h/lead1", 1, QUIET)
    assert receiver.for_path("/h/lead1") == []


def test_a_retried_transfer_delivery_keeps_its_id_and_bytes(world, receiver):
    w = world
    receiver.plan = lambda path, n: (500, 0.0, {}) if n < 3 else (200, 0.0, {})
    create_webhook(w.api, w.lead1, w.org, hook_url(receiver, "lead1"), [TRANSFERRED])
    fire_transfer(w.org, w.ev_t1, transfer_data("retry"))
    got = receiver.wait_for("/h/lead1", 3, WAIT)
    assert len(got) == 3
    assert len({r.body for r in got}) == 1  # identical bytes on every attempt
    assert len(transfer_events(w.org)) == 1
    assert len(deliveries_of(transfer_events(w.org)[0][0])) == 1


def test_a_rolled_back_transfer_leaves_no_event(world, receiver):
    w = world
    create_webhook(w.api, w.owner, w.org, hook_url(receiver, "owner"), [TRANSFERRED])
    fire_transfer(w.org, w.ev_t1, transfer_data("rolled-back"), fail=True)
    assert transfer_events(w.org) == []
    receiver.wait_for("/h/owner", 1, QUIET)
    assert receiver.for_path("/h/owner") == []
