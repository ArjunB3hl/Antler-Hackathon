"""End-to-end webhook delivery (piece 2), database-assisted.

Run the stack under test with
    WEBHOOK_ALLOWED_HOSTS=host.docker.internal WEBHOOK_RETRY_BASE_SECONDS=0.5
and set APP_BASE_URL and GATEHOUSE_COMPOSE; WEBHOOK_TEST_RETRY_BASE must match the stack's
base (default 0.5). Tests skip when the stack does not allow-list the receiver host. The
restart test also needs WEBHOOK_TEST_ALLOW_RESTART=1, because it restarts the api container. A receiver runs in this process on 127.0.0.1; the api container reaches it
as host.docker.internal (Docker Desktop; on Linux add host-gateway, see docs/as-built/webhooks.md).
Events are produced by the real record_event inside the api container.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import urllib.request
import uuid

import pytest

from tests.http_harness import Request
from tests.webhooks_support import (  # noqa: F401  (require_own_stack is an autouse fixture)
    ALLOWED_HOST, Receiver, api_logs, checked_id, compose, compose_prefix, create_org, create_webhook,
    psql, record_events, register, require_allow_listed_receiver, require_own_stack,
)

BASE = float(os.environ.get("WEBHOOK_TEST_RETRY_BASE", "0.5"))
# Timing assertions are lower bounds and ordering only (the host may be slow): an attempt may
# start late, never early. WAIT bounds how long a test waits for something to happen at all.
WAIT = 60.0


@pytest.fixture
def receiver(local_api):
    compose_prefix()  # skip early without GATEHOUSE_COMPOSE
    require_allow_listed_receiver(local_api)
    r = Receiver("127.0.0.1")
    yield r
    r.close()


@pytest.fixture
def org_setup(local_api):
    owner = register(local_api)
    return local_api, owner, create_org(local_api, owner)


def _hook(api, owner, org, receiver, events, tag=None):
    path = f"/hook/{tag or uuid.uuid4().hex}"
    hook = create_webhook(api, owner, org, f"http://{ALLOWED_HOST}:{receiver.port}{path}", events)
    return hook, path


def _attempts(api, owner, org, hook_id):
    reply = api.send(Request("GET", f"/api/orgs/{org}/webhooks/{hook_id}/deliveries?limit=100", headers=owner.auth))
    assert reply.status == 200
    return reply.json()["items"]


def _delivery_states(hook_id):
    out = psql(f"SELECT event_id, status, attempts FROM webhook_deliveries WHERE webhook_id = '{checked_id(hook_id)}' ORDER BY seq")
    return [tuple(line.split("|")) for line in out.splitlines() if line]


def _wait_until(predicate, timeout, interval=0.1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return predicate()


def _verify_signature(secret, req):
    ts = req.headers["X-Gatehouse-Timestamp"]
    expected = "sha256=" + hmac.new(secret.encode(), ts.encode() + b"." + req.body, hashlib.sha256).hexdigest()
    return ts.isdigit() and hmac.compare_digest(req.headers["X-Gatehouse-Signature"], expected)


def test_db_assisted_delivers_signed_event_once(org_setup, receiver):
    api, owner, org = org_setup
    hook, path = _hook(api, owner, org, receiver, ["order.paid"])
    order = {"id": "o-1", "status": "paid", "total_cents": 2500,
             "tickets": [{"id": "t-1", "code": "never-sent", "holder_email": "x@y.test"}]}
    record_events(org, [("order.paid", {"order": order})])
    [req] = receiver.wait_for(path, 1, timeout=WAIT)
    assert req.headers["Content-Type"] == "application/json"
    signature_ok = _verify_signature(hook.secret, req)
    assert signature_ok, "signature does not verify"
    assert abs(int(req.headers["X-Gatehouse-Timestamp"]) - time.time()) < 30
    body = json.loads(req.body)
    assert list(body) == ["id", "type", "created_at", "data"]
    assert body["type"] == "order.paid"
    assert body["data"] == {"order": {"id": "o-1", "status": "paid", "total_cents": 2500,
                                      "tickets": [{"id": "t-1", "holder_email": "x@y.test"}]}}
    code_sent = b"never-sent" in req.body or b'"code"' in req.body
    assert not code_sent, "a ticket code reached the receiver"
    stored = psql(f"SELECT body FROM webhook_events WHERE id = '{checked_id(body['id'])}'")
    assert stored.encode() == req.body, "the sent bytes are the stored body"
    assert _wait_until(lambda: _delivery_states(hook.id) == [(body["id"], "delivered", "1")], WAIT)
    [attempt] = _attempts(api, owner, org, hook.id)
    assert (attempt["attempt"], attempt["status_code"], attempt["event_id"], attempt["event_type"]) == (
        1, 200, body["id"], "order.paid")
    time.sleep(1.0)
    assert len(receiver.for_path(path)) == 1


def test_db_assisted_retries_on_the_exact_schedule_then_stops(org_setup, receiver):
    api, owner, org = org_setup
    hook, path = _hook(api, owner, org, receiver, ["order.refunded"])
    receiver.plan = lambda p, n: (500, 0, {})
    record_events(org, [("order.refunded", {"order": {"id": "o"}})])
    total = BASE * (1 + 2 + 4 + 8)
    reqs = receiver.wait_for(path, 5, timeout=total + WAIT)
    assert len(reqs) == 5
    gaps = [b.at - a.at for a, b in zip(reqs, reqs[1:])]
    for n, gap in enumerate(gaps, start=1):
        expected = BASE * 2 ** (n - 1)
        assert gap >= expected - 0.05, f"attempt {n + 1} came {gap:.2f}s after attempt {n}, before the {expected}s wait"
    assert len({r.body for r in reqs}) == 1, "every retry sends identical bytes"
    assert len({json.loads(r.body)["id"] for r in reqs}) == 1
    signatures_ok = all(_verify_signature(hook.secret, r) for r in reqs)
    assert signatures_ok, "a signature does not verify"
    time.sleep(BASE * 16 + 1)
    assert len(receiver.for_path(path)) == 5, "no sixth attempt"
    attempts = _attempts(api, owner, org, hook.id)
    assert [(a["attempt"], a["status_code"]) for a in attempts] == [(n, 500) for n in range(1, 6)]
    assert [s[1:] for s in _delivery_states(hook.id)] == [("failed", "5")]


def test_db_assisted_redirect_is_a_failure_and_not_followed(org_setup, receiver):
    api, owner, org = org_setup
    hook, path = _hook(api, owner, org, receiver, ["ticket.checked_in"])
    elsewhere = f"/elsewhere/{uuid.uuid4().hex}"
    receiver.plan = lambda p, n: (
        (302, 0, {"Location": f"http://{ALLOWED_HOST}:{receiver.port}{elsewhere}"}) if (p == path and n == 1) else (200, 0, {}))
    record_events(org, [("ticket.checked_in", {"ticket": {"id": "t"}})])
    reqs = receiver.wait_for(path, 2, timeout=BASE + WAIT)
    assert len(reqs) == 2
    assert receiver.for_path(elsewhere) == []
    assert _wait_until(lambda: [a["status_code"] for a in _attempts(api, owner, org, hook.id)] == [302, 200], WAIT)
    assert [s[1:] for s in _delivery_states(hook.id)] == [("delivered", "2")]


def test_db_assisted_no_response_within_five_seconds_is_a_null_status_failure(org_setup, receiver):
    api, owner, org = org_setup
    hook, path = _hook(api, owner, org, receiver, ["waitlist.promoted"])
    receiver.plan = lambda p, n: (200, 7.0, {}) if n == 1 else (200, 0, {})
    record_events(org, [("waitlist.promoted", {"order": {"id": "o"}})])
    reqs = receiver.wait_for(path, 2, timeout=5 + BASE + WAIT)
    assert len(reqs) == 2
    gap = reqs[1].at - reqs[0].at
    # The first attempt is abandoned at 5 s (not when the receiver answers at 7 s), then the
    # retry waits BASE. Under host load it can only be later, never earlier.
    assert gap >= 5 + BASE - 0.3, f"second attempt after {gap:.2f}s"
    assert _wait_until(lambda: [a["status_code"] for a in _attempts(api, owner, org, hook.id)] == [None, 200], WAIT)


def test_db_assisted_only_subscribed_webhooks_of_the_org_receive(org_setup, receiver):
    api, owner, org = org_setup
    _, paid_path = _hook(api, owner, org, receiver, ["order.paid"])
    _, other_type_path = _hook(api, owner, org, receiver, ["event.cancelled"])
    stranger = register(api)
    other_org = create_org(api, stranger)
    _, other_org_path = _hook(api, stranger, other_org, receiver, ["order.paid"])
    record_events(org, [("order.paid", {"order": {"id": "o"}})])
    assert len(receiver.wait_for(paid_path, 1, timeout=WAIT)) == 1
    time.sleep(1.5)
    assert receiver.for_path(other_type_path) == []
    assert receiver.for_path(other_org_path) == []


def test_db_assisted_delete_stops_pending_deliveries(org_setup, receiver):
    api, owner, org = org_setup
    hook, path = _hook(api, owner, org, receiver, ["order.paid"])
    receiver.plan = lambda p, n: (500, 0, {})
    record_events(org, [("order.paid", {"order": {"id": "o"}})])
    assert len(receiver.wait_for(path, 1, timeout=WAIT)) >= 1
    reply = api.send(Request("DELETE", f"/api/orgs/{org}/webhooks/{hook.id}", headers=owner.auth))
    assert reply.status == 204
    after_delete = len(receiver.for_path(path))
    time.sleep(BASE * (1 + 2 + 4) + 2)
    assert len(receiver.for_path(path)) <= after_delete + 1, "at most one send already in flight"
    assert all(s[1] in ("failed", "delivered") for s in _delivery_states(hook.id))


def test_db_assisted_fifty_concurrent_events_are_each_delivered_exactly_once(org_setup, receiver):
    api, owner, org = org_setup
    _, path_a = _hook(api, owner, org, receiver, ["ticket.checked_in"])
    _, path_b = _hook(api, owner, org, receiver, ["ticket.checked_in"])
    script = '''
async def one(i, start):
    async with await psycopg.AsyncConnection.connect(CONNINFO) as conn:
        await start.wait()
        async with conn.transaction():
            await record_event(conn, org_id=PARAMS["org_id"], event_type="ticket.checked_in",
                               data={"ticket": {"id": f"t-{i}"}})
async def main():
    start = asyncio.Event()
    tasks = [asyncio.create_task(one(i, start)) for i in range(50)]
    await asyncio.sleep(1.0)
    start.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    print(json.dumps({"failures": sum(1 for r in results if isinstance(r, BaseException))}))
asyncio.run(main())
'''
    from tests.webhooks_support import run_in_api
    assert run_in_api(script, {"org_id": org}) == {"failures": 0}
    for path in (path_a, path_b):
        reqs = receiver.wait_for(path, 50, timeout=WAIT)
        assert len(reqs) == 50
    time.sleep(1.5)
    for path in (path_a, path_b):
        ids = [json.loads(r.body)["id"] for r in receiver.for_path(path)]
        assert len(ids) == 50 and len(set(ids)) == 50, "each event exactly once per webhook"
    events = {json.loads(r.body)["id"] for r in receiver.for_path(path_a)}
    assert events == {json.loads(r.body)["id"] for r in receiver.for_path(path_b)}


def test_db_assisted_blocked_address_at_delivery_sends_nothing(org_setup):
    api, owner, org = org_setup
    # Inserted directly, bypassing registration, to prove delivery applies the policy again:
    # the api's own loopback port and the database host must never be contacted.
    hook_ids = []
    for url in ("http://127.0.0.1:8080/api/health", "http://db:5432/"):
        hook_id = str(uuid.uuid4())
        psql("INSERT INTO webhooks (id, org_id, url, event_types, secret) VALUES "
             f"('{hook_id}', '{checked_id(org)}', '{url}', ARRAY['order.paid'], gen_random_uuid()::text)")
        hook_ids.append(hook_id)
    record_events(org, [("order.paid", {"order": {"id": "o"}})])
    for hook_id in hook_ids:
        first = _wait_until(lambda: _attempts(api, owner, org, hook_id), WAIT)
        assert first and first[0]["status_code"] is None, "a blocked address has no response"


def test_db_assisted_restart_mid_delivery_keeps_one_logical_delivery(org_setup, receiver, local_api):
    # Restarts the api of the stack GATEHOUSE_COMPOSE names: opt in explicitly.
    if os.environ.get("WEBHOOK_TEST_ALLOW_RESTART") != "1":
        pytest.skip("set WEBHOOK_TEST_ALLOW_RESTART=1 to let this test restart the api container")
    api, owner, org = org_setup
    hook, path = _hook(api, owner, org, receiver, ["event.cancelled"])
    receiver.plan = lambda p, n: (200, 4.0, {}) if n == 1 else (200, 0, {})
    record_events(org, [("event.cancelled", {"event": {"id": "e"}})])
    assert len(receiver.wait_for(path, 1, timeout=WAIT)) == 1
    compose("restart", "api", timeout=120)
    health = _wait_until(lambda: local_api.send(Request("GET", "/api/health")).status == 200, 60, interval=0.5)
    assert health
    assert _wait_until(lambda: [s[1] for s in _delivery_states(hook.id)] == ["delivered"], 15 + WAIT, interval=0.5)
    reqs = receiver.for_path(path)
    assert 1 <= len(reqs) <= 2
    assert len({r.body for r in reqs}) == 1, "a resend after a restart is the same event, same bytes"
    assert len(_delivery_states(hook.id)) == 1


def test_db_assisted_delivery_logs_hold_no_url_secret_or_body(org_setup, receiver):
    api, owner, org = org_setup
    tag = uuid.uuid4().hex
    hook, path = _hook(api, owner, org, receiver, ["order.paid"], tag=tag)
    receiver.plan = lambda p, n: (500, 0, {}) if n == 1 else (200, 0, {})
    marker = f"marker-{uuid.uuid4().hex}"
    record_events(org, [("order.paid", {"order": {"id": marker}})])
    assert len(receiver.wait_for(path, 2, timeout=BASE + WAIT)) == 2
    logs = api_logs()
    secret_logged = hook.secret in logs
    assert not secret_logged, "webhook secret in logs"
    assert tag not in logs, "webhook URL in logs"
    assert marker not in logs, "event body in logs"
