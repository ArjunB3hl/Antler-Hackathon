"""GET /api/orgs (roles), member list, add, change role, remove; the last-owner rule under races.

Run against a running stack (never defaults to :8080):
    APP_BASE_URL=http://127.0.0.1:18085 .venv/bin/python -m pytest -q tests/test_identity_events_members.py
"""

from __future__ import annotations

import uuid

import pytest

from tests.http_harness import Request
from tests.identity_events_support import (
    assert_error,
    create_event,
    create_org,
    db_sql,  # noqa: F401  (fixture)
    register,
    walk,
)

MISSING = "00000000-0000-4000-8000-000000000000"
MEMBER_KEYS = {"user", "role"}
USER_KEYS = {"id", "email", "name", "created_at"}


def members_path(org_id: str) -> str:
    return f"/api/orgs/{org_id}/members"


def add(api, owner, org_id: str, email: str, role: str):
    return api.send(Request("POST", members_path(org_id), {"email": email, "role": role}, owner.auth))


def set_role(api, actor, org_id: str, user_id: str, role):
    return api.send(Request("PATCH", f"{members_path(org_id)}/{user_id}", {"role": role}, actor.auth))


def remove(api, actor, org_id: str, user_id: str):
    return api.send(Request("DELETE", f"{members_path(org_id)}/{user_id}", headers=actor.auth))


def roles(api, actor, org_id: str) -> dict[str, str]:
    items, _ = walk(api, members_path(org_id), actor.auth)
    return {m["user"]["id"]: m["role"] for m in items}


@pytest.fixture
def team(local_api):
    """An org with an owner and a staff member."""
    owner, staff = register(local_api), register(local_api)
    org = create_org(local_api, owner)
    assert add(local_api, owner, org["id"], staff.email, "staff").status == 201
    return owner, staff, org


# --- add ---------------------------------------------------------------------------------------


def test_add_member_returns_user_and_role(local_api):
    owner, newcomer = register(local_api), register(local_api, name="New")
    org = create_org(local_api, owner)
    reply = add(local_api, owner, org["id"], newcomer.email.upper(), "staff")  # case-insensitive
    assert reply.status == 201
    body = reply.json()
    assert set(body) == MEMBER_KEYS and set(body["user"]) == USER_KEYS
    assert body["user"]["id"] == newcomer.id and body["user"]["email"] == newcomer.email
    assert body["role"] == "staff"
    assert "password" not in reply.body.decode() and "token" not in reply.body.decode()
    # The newcomer now sees the org with their role.
    orgs = local_api.send(Request("GET", "/api/orgs", headers=newcomer.auth)).json()["items"]
    assert [(o["id"], o["role"]) for o in orgs] == [(org["id"], "staff")]


def test_add_unknown_email_is_404(local_api, team):
    owner, _, org = team
    for email in (f"nobody.{uuid.uuid4().hex}@example.test", "not-an-email", "a" * 300, "a\u0000b@x.test"):
        assert_error(add(local_api, owner, org["id"], email, "staff"), 404, "not_found")


def test_add_existing_member_is_409_whatever_the_role(local_api, team):
    owner, staff, org = team
    for role in ("staff", "owner"):
        assert_error(add(local_api, owner, org["id"], staff.email, role), 409, "already_member")
    assert_error(add(local_api, owner, org["id"], owner.email, "owner"), 409, "already_member")
    assert roles(local_api, owner, org["id"])[staff.id] == "staff"


@pytest.mark.parametrize("body", [
    {"email": "a@example.test", "role": "admin"}, {"email": "a@example.test"}, {"role": "staff"},
    {"email": "a@example.test", "role": None}, {"email": 1, "role": "staff"},
    {"email": "a@example.test", "role": "staff", "extra": True}, {"email": "a@example.test", "role": "OWNER"},
])
def test_add_bad_body_is_400(local_api, team, body):
    owner, _, org = team
    assert_error(local_api.send(Request("POST", members_path(org["id"]), body, owner.auth)), 400, "validation_error")


def test_add_permissions_and_precedence(local_api, team):
    owner, staff, org = team
    stranger = register(local_api)
    body = {"email": stranger.email, "role": "staff"}
    assert_error(local_api.send(Request("POST", members_path(org["id"]), body)), 401, "unauthenticated")
    assert_error(local_api.send(Request("POST", members_path(org["id"]), body, stranger.auth)), 404, "not_found")
    assert_error(local_api.send(Request("POST", members_path(org["id"]), {"role": "x"}, stranger.auth)),
                 404, "not_found")  # 404 before 400
    assert_error(local_api.send(Request("POST", members_path(org["id"]), body, staff.auth)), 403, "forbidden")
    assert_error(local_api.send(Request("POST", members_path(org["id"]), {"role": "x"}, staff.auth)),
                 403, "forbidden")  # 403 before 400
    assert_error(local_api.send(Request("POST", members_path(MISSING), body, owner.auth)), 404, "not_found")


# --- list ----------------------------------------------------------------------------------------


def test_list_members_oldest_first_paginated(local_api, team):
    owner, staff, org = team
    extra = [register(local_api) for _ in range(3)]
    for u in extra:
        assert add(local_api, owner, org["id"], u.email, "owner").status == 201
    items, pages = walk(local_api, members_path(org["id"]), staff.auth, limit=2)
    assert [m["user"]["id"] for m in items] == [owner.id, staff.id] + [u.id for u in extra]
    assert [m["role"] for m in items] == ["owner", "staff", "owner", "owner", "owner"]
    assert pages == 3
    assert all(set(m) == MEMBER_KEYS and set(m["user"]) == USER_KEYS for m in items)


def test_list_tenant_isolation(local_api, team):
    owner, _, org = team
    other_owner = register(local_api)
    other = create_org(local_api, other_owner)
    assert_error(local_api.send(Request("GET", members_path(other["id"]), headers=owner.auth)), 404, "not_found")
    assert_error(local_api.send(Request("GET", members_path(org["id"]), headers=other_owner.auth)), 404, "not_found")
    assert_error(local_api.send(Request("GET", members_path(org["id"]))), 401, "unauthenticated")
    assert_error(local_api.send(Request("GET", members_path(org["id"]) + "?limit=0", headers=other_owner.auth)),
                 404, "not_found")
    assert_error(local_api.send(Request("GET", members_path(org["id"]) + "?limit=0", headers=owner.auth)),
                 400, "validation_error")
    # Members of org A cannot act on org B's members either.
    assert_error(set_role(local_api, owner, other["id"], other_owner.id, "staff"), 404, "not_found")
    assert_error(remove(local_api, owner, other["id"], other_owner.id), 404, "not_found")
    # And the other org's user is not a member of A.
    assert_error(set_role(local_api, owner, org["id"], other_owner.id, "staff"), 404, "not_found")


# --- change role --------------------------------------------------------------------------------


def test_promote_and_demote(local_api, team):
    owner, staff, org = team
    reply = set_role(local_api, owner, org["id"], staff.id, "owner")
    assert reply.status == 200
    assert reply.json()["role"] == "owner" and reply.json()["user"]["id"] == staff.id
    reply = set_role(local_api, staff, org["id"], owner.id, "staff")  # the new owner demotes the first
    assert reply.status == 200 and reply.json()["role"] == "staff"
    assert roles(local_api, staff, org["id"]) == {owner.id: "staff", staff.id: "owner"}
    # The demoted user now gets 403 on owner-only routes and still sees the org.
    assert_error(set_role(local_api, owner, org["id"], staff.id, "staff"), 403, "forbidden")
    assert local_api.send(Request("GET", f"/api/orgs/{org['id']}", headers=owner.auth)).json()["org"]["role"] == "staff"


def test_same_role_is_200_no_change(local_api, team):
    owner, staff, org = team
    reply = set_role(local_api, owner, org["id"], staff.id, "staff")
    assert reply.status == 200 and reply.json()["role"] == "staff"


def test_demoting_the_last_owner_is_409(local_api, team):
    owner, _, org = team
    assert_error(set_role(local_api, owner, org["id"], owner.id, "staff"), 409, "last_owner")
    assert roles(local_api, owner, org["id"])[owner.id] == "owner"


def test_owner_may_demote_self_when_another_owner_remains(local_api, team):
    owner, staff, org = team
    assert set_role(local_api, owner, org["id"], staff.id, "owner").status == 200
    assert set_role(local_api, owner, org["id"], owner.id, "staff").status == 200


def test_change_role_errors_and_precedence(local_api, team):
    owner, staff, org = team
    stranger = register(local_api)
    path = f"{members_path(org['id'])}/{staff.id}"
    assert_error(local_api.send(Request("PATCH", path, {"role": "owner"})), 401, "unauthenticated")
    assert_error(local_api.send(Request("PATCH", path, {"role": "owner"}, stranger.auth)), 404, "not_found")
    assert_error(set_role(local_api, owner, org["id"], stranger.id, "staff"), 404, "not_found")  # not a member
    assert_error(set_role(local_api, owner, org["id"], MISSING, "staff"), 404, "not_found")
    assert_error(set_role(local_api, owner, org["id"], "garbage", "staff"), 404, "not_found")
    assert_error(set_role(local_api, owner, org["id"], stranger.id, "admin"), 404, "not_found")  # 404 before 400
    assert_error(set_role(local_api, staff, org["id"], owner.id, "staff"), 403, "forbidden")
    assert_error(set_role(local_api, staff, org["id"], MISSING, "staff"), 404, "not_found")  # 404 before 403
    assert_error(set_role(local_api, staff, org["id"], owner.id, "admin"), 403, "forbidden")  # 403 before 400
    for bad in ("admin", None, 1):
        assert_error(set_role(local_api, owner, org["id"], staff.id, bad), 400, "validation_error")
    assert_error(local_api.send(Request("PATCH", path, {"role": "owner", "x": 1}, owner.auth)),
                 400, "validation_error")


# --- remove --------------------------------------------------------------------------------------


def test_remove_member(local_api, team):
    owner, staff, org = team
    event = create_event(local_api, owner, org["id"])
    reply = remove(local_api, owner, org["id"], staff.id)
    assert reply.status == 204 and reply.body == b""
    assert staff.id not in roles(local_api, owner, org["id"])
    # The removed user now sees nothing of the org.
    for path in (f"/api/orgs/{org['id']}", f"/api/orgs/{org['id']}/events",
                 f"/api/orgs/{org['id']}/events/{event['id']}", members_path(org["id"])):
        assert_error(local_api.send(Request("GET", path, headers=staff.auth)), 404, "not_found")
    assert local_api.send(Request("GET", "/api/orgs", headers=staff.auth)).json()["items"] == []
    # A second removal is 404; re-adding works.
    assert_error(remove(local_api, owner, org["id"], staff.id), 404, "not_found")
    assert add(local_api, owner, org["id"], staff.email, "staff").status == 201


def test_removing_the_last_owner_is_409(local_api, team):
    owner, _, org = team
    assert_error(remove(local_api, owner, org["id"], owner.id), 409, "last_owner")


def test_owner_may_leave_when_another_owner_remains(local_api, team):
    owner, staff, org = team
    assert set_role(local_api, owner, org["id"], staff.id, "owner").status == 200
    assert remove(local_api, owner, org["id"], owner.id).status == 204
    assert_error(local_api.send(Request("GET", f"/api/orgs/{org['id']}", headers=owner.auth)), 404, "not_found")


def test_demoted_owner_acting_on_a_non_owner_is_403(local_api, team):
    owner, staff, org = team
    second = register(local_api)
    assert add(local_api, owner, org["id"], second.email, "owner").status == 201
    assert set_role(local_api, second, org["id"], owner.id, "staff").status == 200
    # The demoted owner is staff now: owner-only actions are 403 (no last-owner case involved).
    assert_error(set_role(local_api, owner, org["id"], staff.id, "owner"), 403, "forbidden")
    assert_error(remove(local_api, owner, org["id"], staff.id), 403, "forbidden")


def test_remove_errors_and_precedence(local_api, team):
    owner, staff, org = team
    stranger = register(local_api)
    assert_error(local_api.send(Request("DELETE", f"{members_path(org['id'])}/{staff.id}")), 401, "unauthenticated")
    assert_error(remove(local_api, stranger, org["id"], staff.id), 404, "not_found")
    assert_error(remove(local_api, owner, org["id"], stranger.id), 404, "not_found")
    assert_error(remove(local_api, owner, org["id"], "garbage"), 404, "not_found")
    assert_error(remove(local_api, staff, org["id"], owner.id), 403, "forbidden")
    assert_error(remove(local_api, staff, org["id"], staff.id), 403, "forbidden")  # staff cannot leave via owner route
    assert_error(remove(local_api, staff, org["id"], MISSING), 404, "not_found")


# --- races: the org never loses its last owner ----------------------------------------------


@pytest.fixture
def pair(local_api):
    return register(local_api), register(local_api)


def two_owner_org(api, a, b) -> str:
    org = create_org(api, a)
    assert add(api, a, org["id"], b.email, "owner").status == 201
    return org["id"]


def assert_one_owner_left(api, a, b, org_id: str) -> None:
    for actor in (a, b):
        reply = api.send(Request("GET", members_path(org_id), headers=actor.auth))
        if reply.status == 200:
            owners = [m for m in reply.json()["items"] if m["role"] == "owner"]
            assert len(owners) == 1
            return
    raise AssertionError("neither user can read the org")


DEMOTED = (403, "forbidden")  # the caller was demoted to staff before its request arrived
REMOVED = (404, "not_found")  # the caller was removed before its request arrived


def assert_race(replies, outcomes) -> None:
    """replies[i] answered request i; outcomes[i] = (success status, late-arrival error).

    Exactly one request succeeds and nothing is a 5xx. When the two overlap, the loser gets
    409 last_owner. When the winner had already committed before the loser arrived, the
    loser's caller is by then staff or not a member, and the 404 -> 403 -> 409 order gives
    its late-arrival error, as in the sequential case (decided by Fable, option A). The
    strict 409 claim lives in the forced-overlap tests below.
    """
    assert all(r.status is not None and r.status < 500 for r in replies)
    winners = [i for i, (r, (ok, _)) in enumerate(zip(replies, outcomes)) if r.status == ok]
    assert len(winners) == 1
    loser = replies[1 - winners[0]]
    assert (loser.status, loser.json()["error"]["code"]) in {(409, "last_owner"),
                                                             outcomes[1 - winners[0]][1]}


def test_mutual_demotion_race_30_rounds(local_api, send_together, pair):
    a, b = pair
    for _ in range(30):
        org_id = two_owner_org(local_api, a, b)
        r1, r2 = send_together(
            Request("PATCH", f"{members_path(org_id)}/{b.id}", {"role": "staff"}, a.auth),
            Request("PATCH", f"{members_path(org_id)}/{a.id}", {"role": "staff"}, b.auth),
        )
        assert_race([r1, r2], [(200, DEMOTED), (200, DEMOTED)])
        assert_one_owner_left(local_api, a, b, org_id)


def test_mutual_removal_race(local_api, send_together, pair):
    a, b = pair
    for _ in range(10):
        org_id = two_owner_org(local_api, a, b)
        r1, r2 = send_together(
            Request("DELETE", f"{members_path(org_id)}/{b.id}", headers=a.auth),
            Request("DELETE", f"{members_path(org_id)}/{a.id}", headers=b.auth),
        )
        assert_race([r1, r2], [(204, REMOVED), (204, REMOVED)])
        assert_one_owner_left(local_api, a, b, org_id)


def test_both_owners_leave_at_once(local_api, send_together, pair):
    """Strict: whichever leaves second is still an owner and the last one, so always 409."""
    a, b = pair
    for _ in range(10):
        org_id = two_owner_org(local_api, a, b)
        r1, r2 = send_together(
            Request("DELETE", f"{members_path(org_id)}/{a.id}", headers=a.auth),
            Request("DELETE", f"{members_path(org_id)}/{b.id}", headers=b.auth),
        )
        assert sorted([r1.status, r2.status]) == [204, 409]
        assert (r1 if r1.status == 409 else r2).json()["error"]["code"] == "last_owner"
        assert_one_owner_left(local_api, a, b, org_id)


def test_demote_racing_remove(local_api, send_together, pair):
    a, b = pair
    for _ in range(10):
        org_id = two_owner_org(local_api, a, b)
        r1, r2 = send_together(
            Request("PATCH", f"{members_path(org_id)}/{b.id}", {"role": "staff"}, a.auth),
            Request("DELETE", f"{members_path(org_id)}/{a.id}", headers=b.auth),
        )
        # A's PATCH can only arrive late after B removed A (404); B's DELETE only after A
        # demoted B (403).
        assert_race([r1, r2], [(200, REMOVED), (204, DEMOTED)])
        assert_one_owner_left(local_api, a, b, org_id)


def test_add_racing_remove_of_the_adder(local_api, send_together, pair):
    """Owner A adds C as owner while owner B removes A: never a 5xx, an owner always remains."""
    a, b = pair
    for _ in range(5):
        c = register(local_api)
        org_id = two_owner_org(local_api, a, b)
        r_add, r_remove = send_together(
            Request("POST", members_path(org_id), {"email": c.email, "role": "owner"}, a.auth),
            Request("DELETE", f"{members_path(org_id)}/{a.id}", headers=b.auth),
        )
        assert r_remove.status == 204
        assert r_add.status in (201, 404)  # 404: A was removed before its add ran
        final = roles(local_api, b, org_id)
        assert a.id not in final and final[b.id] == "owner"
        assert (c.id in final) == (r_add.status == 201)


def test_add_racing_remove_of_the_same_user(local_api, send_together, pair):
    a, _ = pair
    for _ in range(5):
        x = register(local_api)
        org = create_org(local_api, a)
        r_add, r_remove = send_together(
            Request("POST", members_path(org["id"]), {"email": x.email, "role": "staff"}, a.auth),
            Request("DELETE", f"{members_path(org['id'])}/{x.id}", headers=a.auth),
        )
        assert r_add.status == 201
        assert r_remove.status in (204, 404)  # 404: not yet a member when the removal looked
        assert (x.id in roles(local_api, a, org["id"])) == (r_remove.status == 404)


@pytest.mark.parametrize("action", ["demote", "remove"])
def test_db_assisted_mutual_forced_overlap(pair, db_sql, action):
    """Overlap by construction: psql holds the org row, both requests are seen blocked behind
    it, then the holder is cancelled. Exactly one success and one 409 last_owner, whatever
    the host speed (no fixed sleep; the requests use a client with a long timeout)."""
    import os
    import shlex
    import subprocess
    import time
    from concurrent.futures import ThreadPoolExecutor

    from tests.http_harness import LocalAPI
    from tests.identity_events_support import REPO_ROOT, checked_id

    patient = LocalAPI(os.environ["APP_BASE_URL"], timeout=60.0)
    a, b = pair
    if action == "demote":
        ok = 200
        requests = (
            lambda org: Request("PATCH", f"{members_path(org)}/{b.id}", {"role": "staff"}, a.auth),
            lambda org: Request("PATCH", f"{members_path(org)}/{a.id}", {"role": "staff"}, b.auth),
        )
    else:
        ok = 204
        requests = (
            lambda org: Request("DELETE", f"{members_path(org)}/{b.id}", headers=a.auth),
            lambda org: Request("DELETE", f"{members_path(org)}/{a.id}", headers=b.auth),
        )

    def wait_for(sql: str, want, what: str) -> str:
        deadline = time.monotonic() + 30
        while True:
            value = db_sql(sql)
            if want(value):
                return value
            assert time.monotonic() < deadline, what
            time.sleep(0.2)

    for _ in range(3):
        org_id = checked_id(two_owner_org(patient, a, b))
        tag = uuid.uuid4().hex
        holder = subprocess.Popen(
            [*shlex.split(os.environ["GATEHOUSE_PSQL"]), "-qAt", "-c",
             f"BEGIN; SELECT 1 FROM organizations WHERE id = '{org_id}' FOR NO KEY UPDATE; "
             f"SELECT pg_sleep(60) /* holder {tag} */; COMMIT;"],
            cwd=REPO_ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            holder_pid = wait_for(
                f"SELECT pid FROM pg_stat_activity WHERE query LIKE '%holder {tag}%' "
                "AND state = 'active' AND pid <> pg_backend_pid()",
                lambda v: v.isdigit(), "lock holder never started")
            with ThreadPoolExecutor(1) as pool:
                pending = pool.submit(patient.send_together, requests[0](org_id),
                                      requests[1](org_id))
                # Only the first waiter is blocked by the holder itself; the second queues
                # behind the first waiter's tuple lock. Count every blocked backend.
                wait_for(
                    f"SELECT count(*) FROM pg_stat_activity WHERE pid <> {int(holder_pid)} "
                    "AND cardinality(pg_blocking_pids(pid)) > 0",
                    lambda v: v == "2", "both requests never queued on the org row")
                db_sql(f"SELECT pg_cancel_backend({int(holder_pid)})")
                r1, r2 = pending.result(timeout=90)
        finally:
            if holder.poll() is None:
                db_sql(f"SELECT pg_cancel_backend(pid) FROM pg_stat_activity "
                       f"WHERE query LIKE '%holder {tag}%' AND pid <> pg_backend_pid()")
            holder.wait(timeout=60)
        assert sorted([r1.status or 0, r2.status or 0]) == [ok, 409]
        assert (r1 if r1.status == 409 else r2).json()["error"]["code"] == "last_owner"
        assert_one_owner_left(patient, a, b, org_id)
