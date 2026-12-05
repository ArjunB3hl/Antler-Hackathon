"""Addendum A (Teams) for webhooks: who may manage which webhook, and who receives what.

Owner-created webhooks receive everything, as before. A lead's webhook belongs to that lead:
the lead lists and deletes only their own, and it receives an event only if its creator leads
the ticketed event when the event fires. Recipients are chosen once, in the producing
transaction, so retries never widen the choice and nothing is backfilled.

Needs the Addendum A foundation (team routes, events.team_id). Run the stack under test with
WEBHOOK_ALLOWED_HOSTS=host.docker.internal WEBHOOK_RETRY_BASE_SECONDS=0.5 and set APP_BASE_URL
and GATEHOUSE_COMPOSE. Events are produced by the real record_event inside the api container,
with the ticketing_event_id a producer would pass.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass

import pytest

from tests.http_harness import Request
from tests.webhooks_support import (  # noqa: F401  (require_own_stack is an autouse fixture)
    ALLOWED_HOST, WEBHOOK_KEYS, Receiver, User, add_member, assert_error, checked_id, compose_prefix,
    create_org, create_webhook, psql, record_events, register, require_allow_listed_receiver,
    require_own_stack,
)

WAIT = 60.0
QUIET = 4.0  # how long "nothing arrives" is watched; deliveries here normally arrive in < 1 s


# --- fixtures through the public team and event routes --------------------------------------


def create_team(api, user: User, org_id: str, name: str, parent: str | None = None) -> str:
    body = {"name": name} if parent is None else {"name": name, "parent_team_id": parent}
    reply = api.send(Request("POST", f"/api/orgs/{org_id}/teams", body, user.auth))
    assert reply.status == 201
    return reply.json()["team"]["id"]


def add_to_team(api, user: User, org_id: str, team_id: str, member: User, role: str) -> None:
    reply = api.send(Request("POST", f"/api/orgs/{org_id}/teams/{team_id}/members",
                             {"user_id": member.id, "role": role}, user.auth))
    assert reply.status == 201


def remove_from_team(api, user: User, org_id: str, team_id: str, member: User) -> None:
    reply = api.send(Request("DELETE", f"/api/orgs/{org_id}/teams/{team_id}/members/{member.id}",
                             headers=user.auth))
    assert reply.status == 204


def create_event(api, user: User, org_id: str, team_id: str | None) -> str:
    body = {"title": "Team Night", "description": "", "timezone": "America/Toronto",
            "starts_at_local": "2027-06-01T19:00", "ends_at_local": "2027-06-01T23:00"}
    if team_id is not None:
        body["team_id"] = team_id
    reply = api.send(Request("POST", f"/api/orgs/{org_id}/events", body, user.auth))
    assert reply.status == 201
    event = reply.json()["event"]
    assert event["team_id"] == team_id
    return event["id"]


def staff(api, org_id: str) -> User:
    user = register(api)
    add_member(org_id, user.id, "staff")
    return user


@dataclass
class World:
    """Owner; leads of two sibling teams (T1 with a child team, T2); a plain member of T1;
    staff in no team; an outsider. Events on T1, T1's child, T2, and no team."""

    api: object
    org: str
    owner: User
    lead1: User
    lead2: User
    member1: User
    loose: User
    outsider: User
    t1: str
    t1_child: str
    t2: str
    ev_t1: str
    ev_t1_child: str
    ev_t2: str
    ev_none: str


@pytest.fixture
def world(local_api) -> World:
    api = local_api
    owner = register(api)
    org = create_org(api, owner)
    lead1, lead2, member1, loose = staff(api, org), staff(api, org), staff(api, org), staff(api, org)
    t1 = create_team(api, owner, org, "Toronto")
    t1_child = create_team(api, owner, org, "Toronto Music", parent=t1)
    t2 = create_team(api, owner, org, "Montreal")
    add_to_team(api, owner, org, t1, lead1, "lead")
    add_to_team(api, owner, org, t2, lead2, "lead")
    add_to_team(api, owner, org, t1, member1, "member")
    return World(api, org, owner, lead1, lead2, member1, loose, register(api), t1, t1_child, t2,
                 create_event(api, owner, org, t1), create_event(api, owner, org, t1_child),
                 create_event(api, owner, org, t2), create_event(api, owner, org, None))


@pytest.fixture
def receiver(local_api):
    compose_prefix()
    require_allow_listed_receiver(local_api)
    r = Receiver("127.0.0.1")
    yield r
    r.close()


def hook_url(receiver: Receiver | None, tag: str) -> str:
    """The receiver's URL, or (for tests that never fire an event) a public literal that
    passes the URL policy on any stack."""
    if receiver is None:
        return f"https://93.184.215.14/h/{tag}"
    return f"http://{ALLOWED_HOST}:{receiver.port}/h/{tag}"


def post_hook(w: World, user: User, url: str, events=("order.paid",)):
    return w.api.send(Request("POST", f"/api/orgs/{w.org}/webhooks", {"url": url, "events": list(events)}, user.auth))


def list_ids(w: World, user: User) -> list[str]:
    reply = w.api.send(Request("GET", f"/api/orgs/{w.org}/webhooks?limit=100", headers=user.auth))
    assert reply.status == 200
    items = reply.json()["items"]
    assert all(set(i) == WEBHOOK_KEYS and "secret" not in i for i in items)
    return [i["id"] for i in items]


def delete(w: World, user: User, hook_id: str):
    return w.api.send(Request("DELETE", f"/api/orgs/{w.org}/webhooks/{hook_id}", headers=user.auth))


def deliveries(w: World, user: User, hook_id: str):
    return w.api.send(Request("GET", f"/api/orgs/{w.org}/webhooks/{hook_id}/deliveries", headers=user.auth))


def order_ids(receiver: Receiver, tag: str) -> list[str]:
    return [json.loads(r.body)["data"]["order"]["id"] for r in receiver.for_path(f"/h/{tag}")]


def delivery_rows(hook_id: str) -> int:
    return int(psql(f"SELECT count(*) FROM webhook_deliveries WHERE webhook_id = '{checked_id(hook_id)}'"))


# --- management -------------------------------------------------------------------------------


def test_owner_and_two_leads_each_manage_only_what_is_theirs(world):
    w = world
    h_owner = create_webhook(w.api, w.owner, w.org, hook_url(None, "o"), ["order.paid"]).id
    h_l1 = create_webhook(w.api, w.lead1, w.org, hook_url(None, "l1"), ["order.paid"]).id
    h_l2 = create_webhook(w.api, w.lead2, w.org, hook_url(None, "l2"), ["order.paid"]).id

    assert list_ids(w, w.owner) == [h_owner, h_l1, h_l2]
    assert list_ids(w, w.lead1) == [h_l1]
    assert list_ids(w, w.lead2) == [h_l2]

    unknown = delete(w, w.lead1, str(uuid.uuid4()))
    assert_error(unknown, 404, "not_found")
    for other in (h_l2, h_owner):  # exists, not theirs: indistinguishable from unknown
        reply = delete(w, w.lead1, other)
        assert reply.status == 404 and reply.json() == unknown.json()
    assert delete(w, w.lead1, h_l1).status == 204
    assert list_ids(w, w.lead1) == []
    assert delete(w, w.owner, h_l2).status == 204  # the owner may delete any
    assert list_ids(w, w.owner) == [h_owner]
    assert list_ids(w, w.lead2) == []


def test_staff_who_lead_no_team_get_403_and_outsiders_404(world):
    w = world
    h_owner = create_webhook(w.api, w.owner, w.org, hook_url(None, "o"), ["order.paid"]).id
    for user in (w.member1, w.loose):  # a plain team member; staff in no team
        assert_error(post_hook(w, user, hook_url(None, "x")), 403, "forbidden")
        assert_error(w.api.send(Request("GET", f"/api/orgs/{w.org}/webhooks", headers=user.auth)), 403, "forbidden")
        assert_error(delete(w, user, h_owner), 403, "forbidden")
    assert_error(post_hook(w, w.outsider, hook_url(None, "x")), 404, "not_found")
    assert_error(w.api.send(Request("GET", f"/api/orgs/{w.org}/webhooks", headers=w.outsider.auth)), 404, "not_found")
    assert_error(delete(w, w.outsider, h_owner), 404, "not_found")
    assert list_ids(w, w.owner) == [h_owner]


def test_403_for_non_lead_staff_comes_before_body_validation(world):
    w = world
    reply = w.api.send(Request("POST", f"/api/orgs/{w.org}/webhooks", {"url": 5}, w.member1.auth))
    assert_error(reply, 403, "forbidden")
    reply = w.api.send(Request("POST", f"/api/orgs/{w.org}/webhooks", {"url": 5}, w.lead1.auth))
    assert_error(reply, 400, "validation_error")


def test_lead_create_keeps_url_policy_and_one_time_secret(world):
    w = world
    assert_error(post_hook(w, w.lead1, "http://127.0.0.1/x"), 400, "validation_error")
    assert_error(post_hook(w, w.lead1, hook_url(None, "x"), events=["order.created"]), 400, "validation_error")
    reply = post_hook(w, w.lead1, hook_url(None, "x"))
    assert reply.status == 201 and set(reply.json()) == {"webhook", "secret"}
    listed = json.dumps(w.api.send(Request("GET", f"/api/orgs/{w.org}/webhooks", headers=w.lead1.auth)).json())
    secret_listed = reply.json()["secret"] in listed
    assert not secret_listed, "the secret must not be listed"


def test_deliveries_history_stays_owner_only(world):
    w = world
    h_owner = create_webhook(w.api, w.owner, w.org, hook_url(None, "o"), ["order.paid"]).id
    h_l1 = create_webhook(w.api, w.lead1, w.org, hook_url(None, "l1"), ["order.paid"]).id
    h_l2 = create_webhook(w.api, w.lead2, w.org, hook_url(None, "l2"), ["order.paid"]).id
    assert_error(deliveries(w, w.lead1, h_l1), 403, "forbidden")  # their own
    assert_error(deliveries(w, w.lead1, h_l2), 404, "not_found")  # another lead's
    assert_error(deliveries(w, w.lead1, h_owner), 404, "not_found")
    assert_error(deliveries(w, w.member1, h_owner), 403, "forbidden")
    for hook in (h_owner, h_l1, h_l2):
        assert deliveries(w, w.owner, hook).status == 200


def test_a_lead_who_leaves_their_last_team_keeps_but_cannot_manage_their_webhooks(world):
    w = world
    h_l1 = create_webhook(w.api, w.lead1, w.org, hook_url(None, "l1"), ["order.paid"]).id
    remove_from_team(w.api, w.owner, w.org, w.t1, w.lead1)
    assert_error(w.api.send(Request("GET", f"/api/orgs/{w.org}/webhooks", headers=w.lead1.auth)), 403, "forbidden")
    assert_error(delete(w, w.lead1, h_l1), 403, "forbidden")
    assert h_l1 in list_ids(w, w.owner)  # kept
    add_to_team(w.api, w.owner, w.org, w.t2, w.lead1, "lead")  # leads again (another team)
    assert list_ids(w, w.lead1) == [h_l1]


# --- recipients -------------------------------------------------------------------------------


def test_a_leads_webhook_receives_only_events_they_lead(world, receiver):
    w = world
    create_webhook(w.api, w.owner, w.org, hook_url(receiver, "o"), ["order.paid"])
    create_webhook(w.api, w.lead1, w.org, hook_url(receiver, "l1"), ["order.paid"])
    cases = {"t1": w.ev_t1, "child": w.ev_t1_child, "sibling": w.ev_t2, "none": w.ev_none}
    record_events(w.org, [("order.paid", {"order": {"id": k}}, ev) for k, ev in cases.items()]
                  + [("order.paid", {"order": {"id": "no-event"}})])
    receiver.wait_for("/h/o", 5, WAIT)
    assert sorted(order_ids(receiver, "o")) == sorted([*cases, "no-event"])
    receiver.wait_for("/h/l1", 2, WAIT)
    receiver.wait_for("/h/never", 1, QUIET)
    assert sorted(order_ids(receiver, "l1")) == ["child", "t1"]  # own team and its subtree only


def test_removed_lead_gets_nothing_while_ineligible_and_no_backfill(world, receiver):
    """Arjun's sequence: payment 1 (both), remove the lead's last membership, payment 2
    (owner only), re-add, payment 3 (both); the lead's webhook never gets payment 2."""
    w = world
    create_webhook(w.api, w.owner, w.org, hook_url(receiver, "o"), ["order.paid"])
    h_l1 = create_webhook(w.api, w.lead1, w.org, hook_url(receiver, "l1"), ["order.paid"]).id

    record_events(w.org, [("order.paid", {"order": {"id": "pay-1"}}, w.ev_t1)])
    receiver.wait_for("/h/l1", 1, WAIT)
    remove_from_team(w.api, w.owner, w.org, w.t1, w.lead1)
    record_events(w.org, [("order.paid", {"order": {"id": "pay-2"}}, w.ev_t1)])
    receiver.wait_for("/h/o", 2, WAIT)
    assert delivery_rows(h_l1) == 1  # no row for payment 2: nothing to retry or backfill
    add_to_team(w.api, w.owner, w.org, w.t1, w.lead1, "lead")
    record_events(w.org, [("order.paid", {"order": {"id": "pay-3"}}, w.ev_t1)])
    receiver.wait_for("/h/o", 3, WAIT)
    receiver.wait_for("/h/l1", 2, WAIT)
    receiver.wait_for("/h/never", 1, QUIET)
    assert sorted(order_ids(receiver, "o")) == ["pay-1", "pay-2", "pay-3"]
    assert sorted(order_ids(receiver, "l1")) == ["pay-1", "pay-3"]
    assert delivery_rows(h_l1) == 2


def test_a_chosen_delivery_still_retries_after_the_lead_is_removed(world, receiver):
    w = world
    removed = threading.Event()
    # 500 until the lead has been removed, so at least one attempt provably happens after.
    receiver.plan = lambda path, n: (200, 0.0, {}) if removed.is_set() else (500, 0.0, {})
    create_webhook(w.api, w.lead1, w.org, hook_url(receiver, "l1"), ["order.paid"])
    record_events(w.org, [("order.paid", {"order": {"id": "pay-r"}}, w.ev_t1)])
    assert len(receiver.wait_for("/h/l1", 1, WAIT)) >= 1
    remove_from_team(w.api, w.owner, w.org, w.t1, w.lead1)
    removed_at = time.monotonic()
    removed.set()
    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline and not any(r.at > removed_at for r in receiver.for_path("/h/l1")):
        time.sleep(0.05)
    got = receiver.for_path("/h/l1")
    assert any(r.at > removed_at for r in got), "no attempt after the lead was removed"
    assert {json.loads(r.body)["data"]["order"]["id"] for r in got} == {"pay-r"}
    assert len({r.body for r in got}) == 1  # identical bytes on every attempt


def test_a_lead_promoted_to_owner_receives_teamed_events_but_not_unassigned_ones(world, receiver):
    w = world
    create_webhook(w.api, w.lead1, w.org, hook_url(receiver, "l1"), ["order.paid"])
    psql(f"UPDATE memberships SET role = 'owner' WHERE org_id = '{checked_id(w.org)}' "
         f"AND user_id = '{checked_id(w.lead1.id)}'")
    record_events(w.org, [("order.paid", {"order": {"id": "sib"}}, w.ev_t2),
                          ("order.paid", {"order": {"id": "none"}}, w.ev_none)])
    receiver.wait_for("/h/l1", 1, WAIT)
    receiver.wait_for("/h/never", 1, QUIET)
    assert order_ids(receiver, "l1") == ["sib"]


def test_owner_created_webhooks_and_null_event_ids_behave_as_before(world, receiver):
    w = world
    create_webhook(w.api, w.owner, w.org, hook_url(receiver, "o"), ["order.paid", "ticket.checked_in"])
    record_events(w.org, [("order.paid", {"order": {"id": "a"}}),
                          ("ticket.checked_in", {"ticket": {"id": "t"}}, w.ev_t2)])
    assert len(receiver.wait_for("/h/o", 2, WAIT)) == 2
