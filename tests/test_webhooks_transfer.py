"""Addendum B: the `ticket.transferred` webhook, end to end through door's transfer route.

Real transfers over HTTP (`POST /api/tickets/{id}/transfer`). Each success fires exactly one
`ticket.transferred` event in the transfer's own transaction. Its data holds the ticket
without its code, plus `from_email` and `to_email`. Recipients follow Addendum A at the
instant of the transfer: owner-created webhooks always; a lead-created one only if its creator
leads the event's team then, or is an org owner then. A failed transfer fires nothing.

Run like tests/test_webhooks_teams.py (allow-listed receiver host, WEBHOOK_RETRY_BASE_SECONDS=0.5,
APP_BASE_URL and GATEHOUSE_COMPOSE set).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from dataclasses import dataclass

from tests.http_harness import Request
from tests.test_webhooks_teams import (  # noqa: F401  (receiver and world are fixtures)
    QUIET, WAIT, World, add_to_team, hook_url, receiver, remove_from_team, world,
)
from tests.webhooks_support import (  # noqa: F401  (require_own_stack is an autouse fixture)
    PASSWORD, User, checked_id, create_webhook, psql, register, require_own_stack, run_in_api,
)

TRANSFERRED = "ticket.transferred"


# --- fixtures: a bought ticket and its holders --------------------------------------------


def register_as(api, email: str) -> User:
    reply = api.send(Request("POST", "/api/auth/register", {"email": email, "password": PASSWORD, "name": "Holder"}))
    assert reply.status == 201
    data = reply.json()
    return User(data["user"]["id"], email, data["token"])


@dataclass
class Bought:
    ticket_id: str
    holder: User
    code: str  # the code at purchase; never printed


def open_sales(w: World, event_id: str) -> str:
    """A free ticket type on the event, then publish it. Returns the ticket type id."""
    reply = w.api.send(Request("POST", f"/api/orgs/{w.org}/events/{event_id}/ticket-types",
                               {"name": "GA", "price_cents": 0, "quantity": 20}, w.owner.auth))
    assert reply.status == 201
    tt = reply.json()["ticket_type"]["id"]
    assert w.api.send(Request("POST", f"/api/orgs/{w.org}/events/{event_id}/publish", headers=w.owner.auth)).status == 200
    return tt


def buy(w: World, event_id: str, tt: str) -> Bought:
    buyer = register(w.api)
    reply = w.api.send(Request("POST", f"/api/events/{event_id}/orders",
                               {"items": [{"ticket_type_id": tt, "quantity": 1}]},
                               {**buyer.auth, "Idempotency-Key": uuid.uuid4().hex}))
    assert reply.status == 201
    ticket = reply.json()["tickets"][0]
    return Bought(ticket["id"], buyer, ticket["code"])


def transfer(w: World, ticket_id: str, holder: User, to_email: str):
    return w.api.send(Request("POST", f"/api/tickets/{ticket_id}/transfer", {"to_email": to_email}, holder.auth))


def current_code(w: World, ticket_id: str, holder: User) -> str:
    reply = w.api.send(Request("GET", f"/api/tickets/{ticket_id}", headers=holder.auth))
    assert reply.status == 200
    return reply.json()["ticket"]["code"]


# --- reading what happened ------------------------------------------------------------------


def transfer_events(org_id: str) -> list[tuple[str, str]]:
    rows = psql(f"SELECT id, coalesce(ticketing_event_id, '') FROM webhook_events "
                f"WHERE org_id = '{checked_id(org_id)}' AND type = '{TRANSFERRED}' ORDER BY seq")
    return [tuple(line.split("|")) for line in rows.splitlines() if line]


def deliveries_of(event_id: str) -> set[str]:
    return set(psql(f"SELECT webhook_id FROM webhook_deliveries WHERE event_id = '{checked_id(event_id)}'").split())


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


def tickets_received(receiver, tag: str) -> list[str]:
    return [json.loads(r.body)["data"]["ticket"]["id"] for r in receiver.for_path(f"/h/{tag}")]


# --- tests ----------------------------------------------------------------------------------


def test_subscription_accepts_ticket_transferred(world):
    w = world
    reply = w.api.send(Request("POST", f"/api/orgs/{w.org}/webhooks",
                               {"url": hook_url(None, "t"), "events": [TRANSFERRED, "order.paid"]}, w.owner.auth))
    assert reply.status == 201
    assert reply.json()["webhook"]["events"] == [TRANSFERRED, "order.paid"]
    reply = w.api.send(Request("POST", f"/api/orgs/{w.org}/webhooks",
                               {"url": hook_url(None, "l"), "events": [TRANSFERRED]}, w.lead1.auth))
    assert reply.status == 201


def test_a_real_transfer_fires_one_signed_code_free_event_to_the_eligible_webhooks(world, receiver):
    w = world
    owner_hook = create_webhook(w.api, w.owner, w.org, hook_url(receiver, "owner"), [TRANSFERRED])
    lead_hook = create_webhook(w.api, w.lead1, w.org, hook_url(receiver, "lead1"), [TRANSFERRED])
    sibling = create_webhook(w.api, w.lead2, w.org, hook_url(receiver, "lead2"), [TRANSFERRED])
    paid_only = create_webhook(w.api, w.owner, w.org, hook_url(receiver, "paid-only"), ["order.paid"])
    bought = buy(w, w.ev_t1, open_sales(w, w.ev_t1))
    to_email = f"new.{uuid.uuid4().hex}@example.test"

    reply = transfer(w, bought.ticket_id, bought.holder, to_email)
    assert reply.status == 200
    new_holder = register_as(w.api, to_email)
    new_code = current_code(w, bought.ticket_id, new_holder)
    rotated = new_code != bought.code
    assert rotated, "the transfer must issue a new code"

    events = transfer_events(w.org)
    assert len(events) == 1 and events[0][1] == w.ev_t1  # one event, with the ticketed event's id
    event_id = events[0][0]
    assert deliveries_of(event_id) == {owner_hook.id, lead_hook.id}  # chosen at firing time

    for tag, hook in (("owner", owner_hook), ("lead1", lead_hook)):
        got = receiver.wait_for(f"/h/{tag}", 1, WAIT)
        assert len(got) == 1, tag
        signature_ok = _signed(hook.secret, got[0])
        assert signature_ok, "signature does not verify"
        body = json.loads(got[0].body)
        assert (body["id"], body["type"]) == (event_id, TRANSFERRED)
        assert body["data"]["from_email"] == bought.holder.email
        assert body["data"]["to_email"] == to_email
        ticket = body["data"]["ticket"]
        assert ticket["id"] == bought.ticket_id and ticket["event_id"] == w.ev_t1
        assert ticket["holder_email"] == to_email and ticket["transfer_count"] == 1
        code_sent = (_has_code_key(body) or bought.code.encode() in got[0].body
                     or new_code.encode() in got[0].body)
        assert not code_sent, "a ticket code (old or new) reached a receiver"
    stored = psql(f"SELECT body FROM webhook_events WHERE id = '{checked_id(event_id)}'")
    code_stored = bought.code in stored or new_code in stored or '"code"' in stored
    assert not code_stored, "a ticket code was stored in the event body"
    receiver.wait_for("/h/lead2", 1, QUIET)
    assert receiver.for_path("/h/lead2") == [] and receiver.for_path("/h/paid-only") == []
    assert sibling.id not in deliveries_of(event_id) and paid_only.id not in deliveries_of(event_id)


def test_lead_recipients_are_decided_at_the_instant_of_each_transfer(world, receiver):
    """lead1 leads T1: receives. lead1 removed from T1: the next transfer does not reach
    them. lead2 (a sibling team's lead) made an org owner: reaches them. Unassigned event:
    reaches only owner-created webhooks."""
    w = world
    create_webhook(w.api, w.owner, w.org, hook_url(receiver, "owner"), [TRANSFERRED])
    create_webhook(w.api, w.lead1, w.org, hook_url(receiver, "lead1"), [TRANSFERRED])
    create_webhook(w.api, w.lead2, w.org, hook_url(receiver, "lead2"), [TRANSFERRED])
    tt1 = open_sales(w, w.ev_t1)
    tt_none = open_sales(w, w.ev_none)
    led, after_removal, after_promotion = buy(w, w.ev_t1, tt1), buy(w, w.ev_t1, tt1), buy(w, w.ev_t1, tt1)
    unassigned = buy(w, w.ev_none, tt_none)

    def go(b: Bought) -> None:
        assert transfer(w, b.ticket_id, b.holder, f"to.{uuid.uuid4().hex}@example.test").status == 200

    go(led)
    remove_from_team(w.api, w.owner, w.org, w.t1, w.lead1)
    go(after_removal)
    psql(f"UPDATE memberships SET role = 'owner' WHERE org_id = '{checked_id(w.org)}' "
         f"AND user_id = '{checked_id(w.lead2.id)}'")
    go(after_promotion)
    go(unassigned)

    receiver.wait_for("/h/owner", 4, WAIT)
    receiver.wait_for("/h/lead2", 1, WAIT)
    receiver.wait_for("/h/never", 1, QUIET)
    assert sorted(tickets_received(receiver, "owner")) == sorted(
        [led.ticket_id, after_removal.ticket_id, after_promotion.ticket_id, unassigned.ticket_id])
    assert tickets_received(receiver, "lead1") == [led.ticket_id]
    assert tickets_received(receiver, "lead2") == [after_promotion.ticket_id]
    assert len(transfer_events(w.org)) == 4


def test_failed_transfers_fire_nothing(world, receiver):
    w = world
    create_webhook(w.api, w.owner, w.org, hook_url(receiver, "owner"), [TRANSFERRED])
    tt = open_sales(w, w.ev_t1)
    b = buy(w, w.ev_t1, tt)
    stranger = register(w.api)
    assert transfer(w, b.ticket_id, stranger, "x@example.test").status == 404           # not the holder
    assert transfer(w, b.ticket_id, b.holder, b.holder.email).status == 400            # to themselves
    assert transfer(w, b.ticket_id, b.holder, "not-an-email").status == 400
    checked = buy(w, w.ev_t1, tt)
    reply = w.api.send(Request("POST", f"/api/orgs/{w.org}/events/{w.ev_t1}/check-in",
                               {"code": checked.code}, w.owner.auth))
    assert reply.status == 200
    assert transfer(w, checked.ticket_id, checked.holder, "y@example.test").status == 409  # checked in
    # The fourth transfer of one ticket: three succeed, the fourth is 409, and only three fire.
    holder = b.holder
    for n in range(3):
        email = f"chain{n}.{uuid.uuid4().hex}@example.test"
        assert transfer(w, b.ticket_id, holder, email).status == 200
        holder = register_as(w.api, email)
    reply = transfer(w, b.ticket_id, holder, "fourth@example.test")
    assert reply.status == 409 and reply.json()["error"]["code"] == "transfer_limit_reached"

    assert len(transfer_events(w.org)) == 3
    receiver.wait_for("/h/owner", 3, WAIT)
    receiver.wait_for("/h/never", 1, QUIET)
    assert tickets_received(receiver, "owner") == [b.ticket_id] * 3


def test_a_retried_transfer_delivery_keeps_its_id_and_bytes(world, receiver):
    w = world
    receiver.plan = lambda path, n: (500, 0.0, {}) if n < 3 else (200, 0.0, {})
    create_webhook(w.api, w.lead1, w.org, hook_url(receiver, "lead1"), [TRANSFERRED])
    b = buy(w, w.ev_t1, open_sales(w, w.ev_t1))
    assert transfer(w, b.ticket_id, b.holder, f"r.{uuid.uuid4().hex}@example.test").status == 200
    got = receiver.wait_for("/h/lead1", 3, WAIT)
    assert len(got) == 3
    assert len({r.body for r in got}) == 1  # identical bytes, so the same event id
    events = transfer_events(w.org)
    assert len(events) == 1 and len(deliveries_of(events[0][0])) == 1


# Door's route cannot be made to fail after its event row is written, so this one case calls
# record_event in a transaction that then rolls back, as the route's transaction would.
_ROLLED_BACK = '''
async def main():
    async with await psycopg.AsyncConnection.connect(CONNINFO) as conn:
        try:
            async with conn.transaction():
                await record_event(conn, org_id=PARAMS["org_id"], event_type="ticket.transferred",
                                   data={"ticket": {"id": "t"}, "from_email": "a@x.test", "to_email": "b@x.test"},
                                   ticketing_event_id=PARAMS["event_id"])
                raise RuntimeError("transfer rolled back")
        except RuntimeError:
            pass
    print(json.dumps({"ok": True}))
asyncio.run(main())
'''


def test_a_transfer_rolled_back_after_its_event_was_written_leaves_nothing(world, receiver):
    w = world
    create_webhook(w.api, w.owner, w.org, hook_url(receiver, "owner"), [TRANSFERRED])
    assert run_in_api(_ROLLED_BACK, {"org_id": w.org, "event_id": w.ev_t1}) == {"ok": True}
    assert transfer_events(w.org) == []
    receiver.wait_for("/h/owner", 1, QUIET)
    assert receiver.for_path("/h/owner") == []
