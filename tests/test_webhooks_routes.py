"""Webhook subscription routes over HTTP (piece 1).

Needs APP_BASE_URL. Tests that create a staff membership, insert attempt rows or read the
api logs are database-assisted (GATEHOUSE_COMPOSE) and skip without it. The allow-listed host
test expects the stack to run with WEBHOOK_ALLOWED_HOSTS containing WEBHOOK_TEST_ALLOWED_HOST
(default host.docker.internal).
"""

from __future__ import annotations

import re
import uuid

import pytest

from tests.http_harness import Request
from tests.webhooks_support import (  # noqa: F401  (require_own_stack is an autouse fixture)
    ALLOWED_HOST, ATTEMPT_KEYS, WEBHOOK_KEYS, add_member, api_logs, assert_error, checked_id,
    create_org, create_webhook, psql, register, require_allow_listed_receiver, require_own_stack,
)

PUBLIC_URL = "https://93.184.215.14/hooks/gatehouse"   # a global IPv4 literal: no DNS needed
TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


def _post(api, user, org_id, body):
    return api.send(Request("POST", f"/api/orgs/{org_id}/webhooks", body, user.auth))


@pytest.fixture
def owner_org(local_api):
    owner = register(local_api)
    return owner, create_org(local_api, owner)


def test_create_returns_webhook_and_secret_once(local_api, owner_org):
    owner, org = owner_org
    reply = _post(local_api, owner, org, {"url": PUBLIC_URL, "events": ["order.paid", "order.refunded", "order.paid"]})
    assert reply.status == 201
    data = reply.json()
    assert set(data) == {"webhook", "secret"}
    hook = data["webhook"]
    assert set(hook) == WEBHOOK_KEYS
    assert hook["org_id"] == org and hook["url"] == PUBLIC_URL
    assert hook["events"] == ["order.paid", "order.refunded"]
    assert TIMESTAMP_RE.fullmatch(hook["created_at"])
    secret_shape_ok = isinstance(data["secret"], str) and len(data["secret"]) >= 40
    assert secret_shape_ok, "secret must be a string of at least 40 characters"
    secret = data["secret"]

    listed = local_api.send(Request("GET", f"/api/orgs/{org}/webhooks", headers=owner.auth))
    assert listed.status == 200
    page = listed.json()
    assert set(page) == {"items", "next_cursor"} and page["next_cursor"] is None
    assert [set(i) for i in page["items"]] == [WEBHOOK_KEYS]
    assert page["items"][0] == hook
    secret_listed = secret.encode() in listed.body
    assert not secret_listed, "the secret must not be listed"


def test_allow_listed_host_is_exempt_case_insensitively(local_api, owner_org):
    require_allow_listed_receiver(local_api)
    owner, org = owner_org
    for host in (ALLOWED_HOST, ALLOWED_HOST.upper()):
        reply = _post(local_api, owner, org, {"url": f"http://{host}:9/hook", "events": ["order.paid"]})
        assert reply.status == 201, "start the stack with WEBHOOK_ALLOWED_HOSTS including " + ALLOWED_HOST


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/hook", "http://localhost/hook", "http://LOCALHOST:8080/hook", "http://[::1]/hook",
    "http://10.1.2.3/hook", "http://172.16.5.4/hook", "http://192.168.0.10/hook",
    "http://169.254.169.254/latest/meta-data/", "http://100.64.0.1/hook", "http://0.0.0.0:8080/hook",
    "http://[::ffff:127.0.0.1]/hook", "http://[::ffff:a9fe:a9fe]/hook", "http://[fe80::1]/hook",
    "http://[fd00:ec2::254]/hook", "http://224.0.0.1/hook", "http://2130706433/hook",
    "http://0x7f000001/hook", "http://0177.0.0.1/hook", "http://127.1/hook", "http://0/hook",
    "http://db/hook", "http://api:8080/hook",
    "ftp://example.com/hook", "file:///etc/passwd", "http://user:pass@example.com/hook",
    "http:///hook", "https://example.com/" + "a" * 2040, "not a url",
])
def test_blocked_or_malformed_urls_are_400(local_api, owner_org, url):
    owner, org = owner_org
    assert_error(_post(local_api, owner, org, {"url": url, "events": ["order.paid"]}), 400, "validation_error")


def test_unresolvable_host_is_accepted_but_approves_nothing(local_api, owner_org):
    # UNVERIFIED (NXDOMAIN or timeout) is accepted at registration (open decision, see
    # docs/decisions/webhooks.md); delivery re-resolves and fails closed every time.
    owner, org = owner_org
    reply = _post(local_api, owner, org, {"url": "https://nowhere.invalid/hook", "events": ["order.paid"]})
    assert reply.status == 201
    assert reply.json()["webhook"]["url"] == "https://nowhere.invalid/hook"


@pytest.mark.parametrize("body", [
    {"events": ["order.paid"]},
    {"url": PUBLIC_URL},
    {"url": PUBLIC_URL, "events": []},
    {"url": PUBLIC_URL, "events": ["order.created"]},
    {"url": PUBLIC_URL, "events": "order.paid"},
    {"url": PUBLIC_URL, "events": [1]},
    {"url": PUBLIC_URL, "events": ["order.paid"], "secret": "mine"},
    {"url": 5, "events": ["order.paid"]},
])
def test_invalid_bodies_are_400(local_api, owner_org, body):
    owner, org = owner_org
    assert_error(_post(local_api, owner, org, body), 400, "validation_error")


def test_unauthenticated_is_401_on_every_route(local_api, owner_org):
    owner, org = owner_org
    hook = create_webhook(local_api, owner, org, PUBLIC_URL, ["order.paid"])
    for method, path in [("POST", f"/api/orgs/{org}/webhooks"), ("GET", f"/api/orgs/{org}/webhooks"),
                         ("DELETE", f"/api/orgs/{org}/webhooks/{hook.id}"),
                         ("GET", f"/api/orgs/{org}/webhooks/{hook.id}/deliveries")]:
        assert_error(local_api.send(Request(method, path)), 401, "unauthenticated")


def test_non_members_and_other_tenants_get_404(local_api, owner_org):
    owner, org = owner_org
    hook = create_webhook(local_api, owner, org, PUBLIC_URL, ["order.paid"])
    stranger = register(local_api)
    other_org = create_org(local_api, stranger)
    body = {"url": PUBLIC_URL, "events": ["order.paid"]}
    for user, org_id in [(stranger, org), (stranger, other_org)]:
        paths = [("DELETE", f"/api/orgs/{org_id}/webhooks/{hook.id}", None),
                 ("GET", f"/api/orgs/{org_id}/webhooks/{hook.id}/deliveries", None)]
        if org_id == org:  # not a member of org at all
            paths += [("POST", f"/api/orgs/{org_id}/webhooks", body), ("GET", f"/api/orgs/{org_id}/webhooks", None)]
        for method, path, payload in paths:
            req = Request(method, path, payload, user.auth) if payload else Request(method, path, headers=user.auth)
            assert_error(local_api.send(req), 404, "not_found")
    # The other tenant's own list does not show org's webhook.
    listed = local_api.send(Request("GET", f"/api/orgs/{other_org}/webhooks", headers=stranger.auth))
    assert listed.status == 200 and listed.json()["items"] == []
    for bad in ("not-a-uuid", str(uuid.uuid4())):
        assert_error(local_api.send(Request("DELETE", f"/api/orgs/{org}/webhooks/{bad}", headers=owner.auth)), 404, "not_found")
        assert_error(local_api.send(Request("GET", f"/api/orgs/{bad}/webhooks", headers=owner.auth)), 404, "not_found")


def test_db_assisted_staff_get_403_but_404_for_an_unknown_webhook(local_api, owner_org):
    owner, org = owner_org
    hook = create_webhook(local_api, owner, org, PUBLIC_URL, ["order.paid"])
    staff = register(local_api)
    add_member(org, staff.id, "staff")
    assert_error(_post(local_api, staff, org, {"url": PUBLIC_URL, "events": ["order.paid"]}), 403, "forbidden")
    # 403 wins over 400: the body is not parsed for a forbidden caller.
    assert_error(_post(local_api, staff, org, {"bogus": True}), 403, "forbidden")
    assert_error(local_api.send(Request("GET", f"/api/orgs/{org}/webhooks", headers=staff.auth)), 403, "forbidden")
    assert_error(local_api.send(Request("DELETE", f"/api/orgs/{org}/webhooks/{hook.id}", headers=staff.auth)), 403, "forbidden")
    assert_error(local_api.send(Request("GET", f"/api/orgs/{org}/webhooks/{hook.id}/deliveries", headers=staff.auth)), 403, "forbidden")
    unknown = str(uuid.uuid4())
    assert_error(local_api.send(Request("DELETE", f"/api/orgs/{org}/webhooks/{unknown}", headers=staff.auth)), 404, "not_found")
    # Still there for the owner.
    listed = local_api.send(Request("GET", f"/api/orgs/{org}/webhooks", headers=owner.auth))
    assert [i["id"] for i in listed.json()["items"]] == [hook.id]


def test_delete_removes_the_webhook_from_every_route(local_api, owner_org):
    owner, org = owner_org
    keep = create_webhook(local_api, owner, org, PUBLIC_URL, ["order.paid"])
    gone = create_webhook(local_api, owner, org, PUBLIC_URL, ["ticket.checked_in"])
    reply = local_api.send(Request("DELETE", f"/api/orgs/{org}/webhooks/{gone.id}", headers=owner.auth))
    assert reply.status == 204 and reply.body == b""
    assert_error(local_api.send(Request("DELETE", f"/api/orgs/{org}/webhooks/{gone.id}", headers=owner.auth)), 404, "not_found")
    assert_error(local_api.send(Request("GET", f"/api/orgs/{org}/webhooks/{gone.id}/deliveries", headers=owner.auth)), 404, "not_found")
    listed = local_api.send(Request("GET", f"/api/orgs/{org}/webhooks", headers=owner.auth))
    assert [i["id"] for i in listed.json()["items"]] == [keep.id]


def test_list_is_paginated_oldest_first_with_scoped_cursors(local_api, owner_org):
    owner, org = owner_org
    ids = [create_webhook(local_api, owner, org, PUBLIC_URL, ["order.paid"]).id for _ in range(3)]
    first = local_api.send(Request("GET", f"/api/orgs/{org}/webhooks?limit=2", headers=owner.auth)).json()
    assert [i["id"] for i in first["items"]] == ids[:2] and first["next_cursor"]
    second = local_api.send(Request("GET", f"/api/orgs/{org}/webhooks?limit=2&cursor={first['next_cursor']}", headers=owner.auth)).json()
    assert [i["id"] for i in second["items"]] == ids[2:] and second["next_cursor"] is None
    for query in ("limit=0", "limit=-1", "limit=abc", "cursor=bogus", f"cursor={first['next_cursor']}x"):
        assert_error(local_api.send(Request("GET", f"/api/orgs/{org}/webhooks?{query}", headers=owner.auth)), 400, "validation_error")
    big = local_api.send(Request("GET", f"/api/orgs/{org}/webhooks?limit=1000", headers=owner.auth))
    assert big.status == 200 and len(big.json()["items"]) == 3
    # A cursor from another org's list is not valid here.
    other_org = create_org(local_api, owner)
    for _ in range(2):
        create_webhook(local_api, owner, other_org, PUBLIC_URL, ["order.paid"])
    foreign = local_api.send(Request("GET", f"/api/orgs/{other_org}/webhooks?limit=1", headers=owner.auth)).json()["next_cursor"]
    assert_error(local_api.send(Request("GET", f"/api/orgs/{org}/webhooks?cursor={foreign}", headers=owner.auth)), 400, "validation_error")


def test_db_assisted_attempts_list_shape_and_order(local_api, owner_org):
    owner, org = owner_org
    hook = create_webhook(local_api, owner, org, PUBLIC_URL, ["order.paid"])
    event_id, delivery_id = str(uuid.uuid4()), str(uuid.uuid4())
    # The delivery is inserted as already failed so the delivery worker leaves it alone.
    psql(
        f"INSERT INTO webhook_events (id, org_id, type, body) VALUES ('{event_id}', '{checked_id(org)}', 'order.paid', '{{}}');"
        f"INSERT INTO webhook_deliveries (id, webhook_id, event_id, status, attempts) VALUES "
        f"('{delivery_id}', '{checked_id(hook.id)}', '{event_id}', 'failed', 2);"
        f"INSERT INTO webhook_attempts (id, webhook_id, delivery_id, attempt, status_code) VALUES "
        f"(gen_random_uuid()::text, '{hook.id}', '{delivery_id}', 1, NULL),"
        f"(gen_random_uuid()::text, '{hook.id}', '{delivery_id}', 2, 503);"
    )
    reply = local_api.send(Request("GET", f"/api/orgs/{org}/webhooks/{hook.id}/deliveries", headers=owner.auth))
    assert reply.status == 200
    page = reply.json()
    assert page["next_cursor"] is None
    assert [set(i) for i in page["items"]] == [ATTEMPT_KEYS, ATTEMPT_KEYS]
    assert [(i["attempt"], i["status_code"], i["event_id"], i["event_type"]) for i in page["items"]] == [
        (1, None, event_id, "order.paid"), (2, 503, event_id, "order.paid")]
    assert all(TIMESTAMP_RE.fullmatch(i["created_at"]) for i in page["items"])
    limited = local_api.send(Request("GET", f"/api/orgs/{org}/webhooks/{hook.id}/deliveries?limit=1", headers=owner.auth)).json()
    assert len(limited["items"]) == 1 and limited["next_cursor"]


def test_db_assisted_secret_never_reaches_the_logs(local_api, owner_org):
    owner, org = owner_org
    hook = create_webhook(local_api, owner, org, PUBLIC_URL + "?token=abc", ["order.paid"])
    local_api.send(Request("GET", f"/api/orgs/{org}/webhooks", headers=owner.auth))
    logs = api_logs()
    secret_logged = hook.secret in logs
    assert not secret_logged, "a webhook secret appeared in the api logs"
    assert "token=abc" not in logs
