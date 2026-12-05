"""One real end-to-end check per webhook producer, through the public routes (Addendum A era).

For each producer, the owner's webhook and a team lead's webhook (both subscribed to all five
types) receive the event fired on an event the lead leads. Every delivery is checked for the
event type, a valid signature with that webhook's secret, and no `code` key anywhere in the
body. The stored `webhook_events.ticketing_event_id` must equal the Gatehouse event's id. A
webhook of another org subscribed to everything receives nothing (org scoping).

Needs the integrated build (orders, refunds-waitlist, door, teams) and a stack started with
WEBHOOK_ALLOWED_HOSTS=host.docker.internal WEBHOOK_RETRY_BASE_SECONDS=0.5; set APP_BASE_URL
and GATEHOUSE_COMPOSE.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from dataclasses import dataclass

import pytest

from tests.http_harness import Request
from tests.test_webhooks_teams import add_to_team, create_team
from tests.webhooks_support import (  # noqa: F401  (require_own_stack is an autouse fixture)
    ALLOWED_HOST, Hook, Receiver, User, add_member, checked_id, compose_prefix, create_org,
    create_webhook, psql, register, require_allow_listed_receiver, require_own_stack,
)

WAIT = 60.0
QUIET = 3.0
ALL_TYPES = ["order.paid", "order.refunded", "ticket.checked_in", "waitlist.promoted", "event.cancelled"]
GOOD_CARD = "4242424242424242"


@dataclass
class Setup:
    api: object
    receiver: Receiver
    org: str
    owner: User
    lead: User
    event_id: str
    hooks: dict[str, Hook]  # "owner", "lead", "other" -> hook (path /p/<key>)

    def send(self, method: str, path: str, body=None, user: User | None = None, key: bool = False):
        headers = dict(user.auth) if user else {}
        if key:
            headers["Idempotency-Key"] = uuid.uuid4().hex
        return self.api.send(Request(method, path, body, headers))

    def ticket_type(self, price: int, quantity: int) -> str:
        reply = self.send("POST", f"/api/orgs/{self.org}/events/{self.event_id}/ticket-types",
                          {"name": f"TT {uuid.uuid4().hex[:6]}", "price_cents": price, "quantity": quantity},
                          self.owner)
        assert reply.status == 201
        return reply.json()["ticket_type"]["id"]

    def publish(self) -> None:
        assert self.send("POST", f"/api/orgs/{self.org}/events/{self.event_id}/publish", user=self.owner).status == 200

    def buy(self, buyer: User, tt: str) -> dict:
        reply = self.send("POST", f"/api/events/{self.event_id}/orders",
                          {"items": [{"ticket_type_id": tt, "quantity": 1}]}, buyer, key=True)
        assert reply.status == 201
        data = reply.json()
        if data["order"]["status"] != "paid":
            reply = self.send("POST", f"/api/orders/{data['order']['id']}/pay", {"card_number": GOOD_CARD}, buyer)
            assert reply.status == 200
            data = reply.json()
        assert data["order"]["status"] == "paid"
        return data


@pytest.fixture
def setup(local_api) -> Setup:
    compose_prefix()
    require_allow_listed_receiver(local_api)
    api = local_api
    receiver = Receiver("127.0.0.1")
    owner = register(api)
    org = create_org(api, owner)
    lead = register(api)
    add_member(org, lead.id, "staff")
    team = create_team(api, owner, org, "Leads team")
    add_to_team(api, owner, org, team, lead, "lead")
    body = {"title": "Producer Night", "description": "", "timezone": "UTC",
            "starts_at_local": "2030-06-01T19:00", "ends_at_local": "2030-06-01T23:00", "team_id": team}
    reply = api.send(Request("POST", f"/api/orgs/{org}/events", body, owner.auth))
    assert reply.status == 201
    event_id = reply.json()["event"]["id"]
    other_owner = register(api)
    other_org = create_org(api, other_owner)
    url = f"http://{ALLOWED_HOST}:{receiver.port}/p/"
    hooks = {
        "owner": create_webhook(api, owner, org, url + "owner", ALL_TYPES),
        "lead": create_webhook(api, lead, org, url + "lead", ALL_TYPES),
        "other": create_webhook(api, other_owner, other_org, url + "other", ALL_TYPES),
    }
    yield Setup(api, receiver, org, owner, lead, event_id, hooks)
    receiver.close()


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


def expect(s: Setup, event_type: str, count: int = 1) -> list[dict]:
    """Both of the org's webhooks receive `count` events of this type, correctly signed and
    code-free, stored with this event's id; the other org's webhook receives nothing."""
    bodies = {}
    for key in ("owner", "lead"):
        path = f"/p/{key}"
        deadline_hits = s.receiver.wait_for(path, 1, WAIT)
        assert deadline_hits, f"{key} webhook received nothing"
        got = []
        for _ in range(int(WAIT * 20)):
            got = [r for r in s.receiver.for_path(path) if json.loads(r.body)["type"] == event_type]
            if len(got) >= count:
                break
            s.receiver.wait_for(path, len(s.receiver.for_path(path)) + 1, 0.05)
        assert len({json.loads(r.body)["id"] for r in got}) == count, f"{key}: {event_type}"
        for req in got:
            signature_ok = _signed(s.hooks[key].secret, req)
            assert signature_ok, "signature does not verify"
            body = json.loads(req.body)
            assert set(body) == {"id", "type", "created_at", "data"}
            assert not _has_code_key(body["data"])
        bodies[key] = sorted((json.loads(r.body) for r in got), key=lambda b: b["id"])
    assert [b["id"] for b in bodies["owner"]] == [b["id"] for b in bodies["lead"]]  # same events
    stored = psql(
        "SELECT DISTINCT coalesce(ticketing_event_id, '<null>') FROM webhook_events "
        f"WHERE org_id = '{checked_id(s.org)}' AND type = '{event_type}'"
    ).split()
    assert stored == [s.event_id], f"{event_type}: ticketing_event_id not passed by the producer"
    s.receiver.wait_for("/p/other", 1, QUIET)
    assert s.receiver.for_path("/p/other") == []
    return bodies["owner"]


def test_order_paid_by_payment(setup):
    s = setup
    tt = s.ticket_type(1500, 10)
    s.publish()
    card = s.buy(register(s.api), tt)
    bodies = expect(s, "order.paid")
    assert bodies[0]["data"]["order"]["id"] == card["order"]["id"]


def test_zero_total_order_fires_no_order_paid_as_built(setup):
    """As built (app/routes/orders.py, the open `if free:` placeholder after order_with_tickets):
    an order created `paid` at a zero total fires nothing. A card order afterwards is the
    sentinel: once its event has arrived, the free order's would have too."""
    s = setup
    free_tt, card_tt = s.ticket_type(0, 10), s.ticket_type(1500, 10)
    s.publish()
    buyer = register(s.api)
    free = s.buy(buyer, free_tt)
    card = s.buy(buyer, card_tt)
    bodies = expect(s, "order.paid")  # exactly one: the card order's
    assert [b["data"]["order"]["id"] for b in bodies] == [card["order"]["id"]]
    assert free["order"]["status"] == "paid"


def test_order_refunded_and_waitlist_promoted_by_a_refund(setup):
    s = setup
    tt = s.ticket_type(1500, 1)
    s.publish()
    first, second = register(s.api), register(s.api)
    data = s.buy(first, tt)
    reply = s.send("POST", f"/api/events/{s.event_id}/ticket-types/{tt}/waitlist", user=second)
    assert reply.status == 201
    reply = s.send("POST", f"/api/orgs/{s.org}/orders/{data['order']['id']}/refunds",
                   {"ticket_ids": [t["id"] for t in data["tickets"]]}, s.owner, key=True)
    assert reply.status == 201
    refunded = expect(s, "order.refunded")
    assert refunded[0]["data"]["order"]["id"] == data["order"]["id"]
    expect(s, "waitlist.promoted")


def test_ticket_checked_in(setup):
    s = setup
    tt = s.ticket_type(0, 5)
    s.publish()
    data = s.buy(register(s.api), tt)
    code = data["tickets"][0]["code"]
    reply = s.send("POST", f"/api/orgs/{s.org}/events/{s.event_id}/check-in", {"code": code}, s.owner)
    assert reply.status == 200
    bodies = expect(s, "ticket.checked_in")
    code_sent = code in json.dumps(bodies)
    assert not code_sent, "the ticket code reached a receiver"


def test_event_cancelled_with_its_refunds(setup):
    s = setup
    tt = s.ticket_type(1500, 5)
    s.publish()
    data = s.buy(register(s.api), tt)
    reply = s.send("POST", f"/api/orgs/{s.org}/events/{s.event_id}/cancel", user=s.owner)
    assert reply.status == 200
    refunded = expect(s, "order.refunded")
    assert refunded[0]["data"]["order"]["id"] == data["order"]["id"]
    # Arjun, 15:45 ET: the cancel path sends the same {refund, order} as a direct refund.
    assert set(refunded[0]["data"]) == {"refund", "order"}
    refund = refunded[0]["data"]["refund"]
    assert refund["order_id"] == data["order"]["id"]
    assert refund["amount_cents"] == data["order"]["total_cents"]
    assert sorted(refund["ticket_ids"]) == sorted(t["id"] for t in data["tickets"])
    assert refunded[0]["data"]["order"]["status"] == "refunded"
    cancelled = expect(s, "event.cancelled")
    assert cancelled[0]["data"]["event"]["id"] == s.event_id


# --- spec gap audit: "data holds the objects the API returns for that resource" -----------------


def test_order_paid_data_is_the_order_the_pay_route_returned(setup):
    s = setup
    tt = s.ticket_type(1500, 10)
    s.publish()
    paid = s.buy(register(s.api), tt)  # the pay route's 200 body
    body = expect(s, "order.paid")[0]
    assert body["data"] == {"order": paid["order"]}  # field for field, Addendum B fields included


def test_order_refunded_data_is_the_refund_routes_body(setup):
    s = setup
    tt = s.ticket_type(1500, 5)
    s.publish()
    paid = s.buy(register(s.api), tt)
    reply = s.send("POST", f"/api/orgs/{s.org}/orders/{paid['order']['id']}/refunds",
                   {"ticket_ids": [paid["tickets"][0]["id"]]}, s.owner, key=True)
    assert reply.status == 201
    body = expect(s, "order.refunded")[0]
    assert body["data"] == reply.json()  # {"refund": ..., "order": ...}


def test_ticket_checked_in_data_is_the_check_in_ticket_without_its_code(setup):
    s = setup
    tt = s.ticket_type(0, 5)
    s.publish()
    bought = s.buy(register(s.api), tt)
    reply = s.send("POST", f"/api/orgs/{s.org}/events/{s.event_id}/check-in",
                   {"code": bought["tickets"][0]["code"]}, s.owner)
    assert reply.status == 200
    returned = {k: v for k, v in reply.json()["ticket"].items() if k != "code"}
    body = expect(s, "ticket.checked_in")[0]
    assert body["data"] == {"ticket": returned}


def test_waitlist_promoted_data_is_the_promoted_pending_order(setup):
    s = setup
    tt = s.ticket_type(1500, 1)
    s.publish()
    first, second = register(s.api), register(s.api)
    paid = s.buy(first, tt)
    assert s.send("POST", f"/api/events/{s.event_id}/ticket-types/{tt}/waitlist", user=second).status == 201
    reply = s.send("POST", f"/api/orgs/{s.org}/orders/{paid['order']['id']}/refunds",
                   {"ticket_ids": [paid["tickets"][0]["id"]]}, s.owner, key=True)
    assert reply.status == 201
    body = expect(s, "waitlist.promoted")[0]
    assert set(body["data"]) == {"order", "ticket_type_id"}
    assert body["data"]["ticket_type_id"] == tt
    order = body["data"]["order"]
    assert order["status"] == "pending" and order["event_id"] == s.event_id
    # The same order the promoted user now sees.
    mine = s.send("GET", f"/api/orders/{order['id']}", user=second)
    assert mine.status == 200 and mine.json()["order"]["id"] == order["id"]


# --- spec gap audit: "Delivery ... must never slow down or fail the API request" -------------------


def test_a_stalled_receiver_never_slows_or_fails_the_triggering_requests(setup):
    """Every receiver stalls 7 s (beyond the 5 s delivery timeout). Pay, refund and check-in
    must still answer at once: if a request waited for delivery it would take >= 5 s."""
    s = setup
    s.receiver.plan = lambda path, n: (200, 7.0, {})
    paid_tt, free_tt = s.ticket_type(1500, 5), s.ticket_type(0, 5)
    s.publish()
    buyer = register(s.api)
    reply = s.send("POST", f"/api/events/{s.event_id}/orders",
                   {"items": [{"ticket_type_id": paid_tt, "quantity": 1}]}, buyer, key=True)
    assert reply.status == 201
    order_id = reply.json()["order"]["id"]
    timed = []
    pay = s.send("POST", f"/api/orders/{order_id}/pay", {"card_number": GOOD_CARD}, buyer)
    timed.append(("pay", pay, 200))
    refund = s.send("POST", f"/api/orgs/{s.org}/orders/{order_id}/refunds",
                    {"ticket_ids": [pay.json()["tickets"][0]["id"]]}, s.owner, key=True)
    timed.append(("refund", refund, 201))
    free = s.buy(buyer, free_tt)
    check_in = s.send("POST", f"/api/orgs/{s.org}/events/{s.event_id}/check-in",
                      {"code": free["tickets"][0]["code"]}, s.owner)
    timed.append(("check-in", check_in, 200))
    for name, reply, status in timed:
        assert reply.status == status, name
        assert reply.elapsed_ms < 4000, f"{name} took {reply.elapsed_ms:.0f} ms while the receiver stalled"
    # And the deliveries still happen (asynchronously).
    assert s.receiver.wait_for("/p/owner", 3, WAIT)


# --- gap item 7, decided by Arjun (15:45 ET): event cancel's order.refunded = {"refund", "order"} ---


def _delivered(s: Setup, path: str, hook: Hook, event_type: str, order_id: str | None = None) -> list:
    """Requests of one type received on `path`, one per event id, each signature checked."""
    out = {}
    for req in s.receiver.for_path(path):
        body = json.loads(req.body)
        if body["type"] != event_type:
            continue
        if order_id is not None and body["data"].get("order", {}).get("id") != order_id:
            continue
        signature_ok = _signed(hook.secret, req)
        assert signature_ok, "signature does not verify"
        out.setdefault(body["id"], req)
    return list(out.values())


def _ledger(s: Setup) -> dict:
    reply = s.send("GET", f"/api/orgs/{s.org}/ledger?limit=100", user=s.owner)
    assert reply.status == 200
    return reply.json()


def test_event_cancel_order_refunded_carries_a_real_refund_with_fees(setup):
    s = setup
    path = "/p/cancel"
    hook = create_webhook(s.api, s.owner, s.org, f"http://{ALLOWED_HOST}:{s.receiver.port}{path}",
                          ["order.refunded", "event.cancelled"])

    # Second event of the same org: a real direct refund supplies the reference refund shape.
    body = {"title": "Direct Refund Night", "description": "", "timezone": "UTC",
            "starts_at_local": "2030-07-01T19:00", "ends_at_local": "2030-07-01T23:00"}
    reply = s.send("POST", f"/api/orgs/{s.org}/events", body, s.owner)
    assert reply.status == 201
    other = Setup(s.api, s.receiver, s.org, s.owner, s.lead, reply.json()["event"]["id"], s.hooks)
    other_tt = other.ticket_type(1500, 5)
    other.publish()
    direct_paid = other.buy(register(s.api), other_tt)
    reply = s.send("POST", f"/api/orgs/{s.org}/orders/{direct_paid['order']['id']}/refunds",
                   {"ticket_ids": [direct_paid["tickets"][0]["id"]]}, s.owner, key=True)
    assert reply.status == 201
    direct_refund_keys = set(reply.json()["refund"])

    # The cancelled event: price 500, fee 4, tax 1032 bp -> 52, one ticket costs 556.
    reply = s.send("PATCH", f"/api/orgs/{s.org}/events/{s.event_id}", {"tax_rate_bps": 1032}, s.owner)
    assert reply.status == 200
    reply = s.send("POST", f"/api/orgs/{s.org}/events/{s.event_id}/ticket-types",
                   {"name": "Fee TT", "price_cents": 500, "fee_cents": 4, "quantity": 5}, s.owner)
    assert reply.status == 201
    tt = reply.json()["ticket_type"]["id"]
    s.publish()
    paid = s.buy(register(s.api), tt)
    order_id = paid["order"]["id"]
    assert paid["order"]["total_cents"] == 556

    reply = s.send("POST", f"/api/orgs/{s.org}/events/{s.event_id}/cancel", user=s.owner)
    assert reply.status == 200
    # event.cancelled is recorded last, so once it arrives every order.refunded has been recorded.
    for _ in range(int(WAIT * 20)):
        if _delivered(s, path, hook, "event.cancelled"):
            break
        s.receiver.wait_for(path, len(s.receiver.for_path(path)) + 1, 0.05)
    assert len(_delivered(s, path, hook, "event.cancelled")) == 1
    s.receiver.wait_for(path, len(s.receiver.for_path(path)) + 1, QUIET)

    got = _delivered(s, path, hook, "order.refunded", order_id)
    assert len(got) == 1, f"{len(got)} order.refunded deliveries for the order"
    raw = got[0].body
    assert b'"code"' not in raw
    data = json.loads(raw)["data"]
    assert set(data) == {"refund", "order"}
    refund, order = data["refund"], data["order"]
    assert set(refund) == direct_refund_keys
    assert refund["order_id"] == order["id"] == order_id
    assert refund["amount_cents"] == 556 == paid["order"]["total_cents"]
    assert sorted(refund["ticket_ids"]) == sorted(t["id"] for t in paid["tickets"])
    assert order["status"] == "refunded"
    reply = s.send("GET", f"/api/orders/{order_id}", user=s.owner)
    assert reply.status == 200
    current = reply.json()["order"]
    money = {k for k in current if k.endswith("_cents")}
    assert money and {k: order.get(k) for k in money} == {k: current[k] for k in money}
    assert current["status"] == "refunded"

    ledger = _ledger(s)
    entries = [e for e in ledger["items"] if e["order_id"] == order_id and e["type"] == "refund"]
    assert [e["amount_cents"] for e in entries] == [556]

    # A repeat cancel: the app's answer today, and nothing new anywhere.
    reply = s.send("POST", f"/api/orgs/{s.org}/events/{s.event_id}/cancel", user=s.owner)
    assert reply.status == 409 and reply.json()["error"]["code"] == "event_cancelled"
    s.receiver.wait_for(path, len(s.receiver.for_path(path)) + 1, QUIET)
    assert len(_delivered(s, path, hook, "order.refunded", order_id)) == 1
    stored = psql(
        "SELECT count(*) FROM webhook_events "
        f"WHERE org_id = '{checked_id(s.org)}' AND type = 'order.refunded' "
        f"AND body::jsonb #>> '{{data,order,id}}' = '{checked_id(order_id)}'"
    )
    assert stored == "1"
    rows = psql(
        "SELECT count(*) FROM webhook_deliveries d JOIN webhook_events e ON e.id = d.event_id "
        f"WHERE d.webhook_id = '{checked_id(hook.id)}' AND e.type = 'order.refunded' "
        f"AND e.body::jsonb #>> '{{data,order,id}}' = '{checked_id(order_id)}'"
    )
    assert rows == "1"
    after = _ledger(s)
    assert [e for e in after["items"] if e["type"] == "refund"] == \
        [e for e in ledger["items"] if e["type"] == "refund"]
    assert after["summary"]["refunded_cents"] == ledger["summary"]["refunded_cents"]
