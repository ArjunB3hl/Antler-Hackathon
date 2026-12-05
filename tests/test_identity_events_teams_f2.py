"""Addendum A, foundation 2: event write routes are scoped (404 for an event the caller does not
cover), team lists, team admin (PATCH / DELETE), event team moves, cursors after a membership
change, and the last-membership race. Tree and helpers: tests/test_identity_events_teams.py."""

from __future__ import annotations

import pytest

from tests.http_harness import Request
from tests.identity_events_support import (
    add_ticket_type,
    assert_error,
    create_org,
    db_sql,  # noqa: F401  (fixture)
    register,
    walk,
)
from tests.team_fixtures import add_team_member, create_event_in_team, create_team, remove_team_member
from tests.test_identity_events_teams import (  # noqa: F401  (world is a fixture)
    ALL,
    MISSING,
    can_read,
    join_org,
    listed,
    staff,
    world,
)


def event_path(world, name: str) -> str:
    return f"/api/orgs/{world.org}/events/{world.events[name]}"


def write_statuses(api, world, user, name: str, tt_id: str) -> dict[str, int]:
    """Status of every private event write route for event `name` (fresh ticket type tt_id)."""
    base = event_path(world, name)
    out = {}
    out["patch"] = api.send(Request("PATCH", base, {"title": "Renamed"}, user.auth)).status
    out["tt_create"] = api.send(Request("POST", f"{base}/ticket-types",
                                        {"name": "GA", "price_cents": 100, "quantity": 5}, user.auth)).status
    out["tt_patch"] = api.send(Request("PATCH", f"{base}/ticket-types/{tt_id}", {"name": "GA2"},
                                       user.auth)).status
    out["publish"] = api.send(Request("POST", f"{base}/publish", headers=user.auth)).status
    return out


# --- (a) every private event write route is scoped ----------------------------------------------


def test_member_cannot_write_to_events_they_do_not_cover(local_api, world):
    member = staff(local_api, world.owner, world.org)
    add_team_member(world.owner, world.org, world.teams["M"], member.id, "member")
    for name in ("T", "S", "V"):  # parent, sibling, other root
        tt = add_ticket_type(local_api, world.owner, world.org, world.events[name])["id"]
        assert write_statuses(local_api, world, member, name, tt) == dict.fromkeys(
            ("patch", "tt_create", "tt_patch", "publish"), 404)
        # Indistinguishable from an event that does not exist.
        reply = local_api.send(Request("PATCH", event_path(world, name), {"title": "x"}, member.auth))
        missing = local_api.send(Request("PATCH", f"/api/orgs/{world.org}/events/{MISSING}", {"title": "x"},
                                         member.auth))
        assert reply.json() == missing.json()
    for name in ("M", "L", "none"):
        tt = add_ticket_type(local_api, world.owner, world.org, world.events[name])["id"]
        got = write_statuses(local_api, world, member, name, tt)
        assert got == {"patch": 200, "tt_create": 201, "tt_patch": 200, "publish": 200}


def test_staff_in_no_team_still_writes_everywhere(local_api, world):
    user = staff(local_api, world.owner, world.org)
    tt = add_ticket_type(local_api, world.owner, world.org, world.events["S"])["id"]
    assert write_statuses(local_api, world, user, "S", tt) == {
        "patch": 200, "tt_create": 201, "tt_patch": 200, "publish": 200}


def test_out_of_scope_404_wins_over_a_bad_body(local_api, world):
    member = staff(local_api, world.owner, world.org)
    add_team_member(world.owner, world.org, world.teams["M"], member.id, "member")
    reply = local_api.send(Request("PATCH", event_path(world, "S"), {"title": ""}, member.auth))
    assert_error(reply, 404, "not_found")


# --- (b) team lists -------------------------------------------------------------------------------


def test_list_teams_any_member_paginated(local_api, world):
    member = staff(local_api, world.owner, world.org)
    add_team_member(world.owner, world.org, world.teams["L"], member.id, "member")
    no_team = staff(local_api, world.owner, world.org)
    for user in (world.owner, member, no_team):
        items, pages = walk(local_api, f"/api/orgs/{world.org}/teams", user.auth, limit=2)
        assert pages == 3
        assert [t["id"] for t in items] == [world.teams[n] for n in ("T", "M", "L", "S", "V")]
        assert all({"id", "name", "parent_team_id"} <= set(t) for t in items)
    by_id = {t["id"]: t for t in items}
    assert by_id[world.teams["M"]]["parent_team_id"] == world.teams["T"]
    assert by_id[world.teams["T"]]["parent_team_id"] is None
    stranger = register(local_api)
    assert_error(local_api.send(Request("GET", f"/api/orgs/{world.org}/teams", headers=stranger.auth)),
                 404, "not_found")
    assert local_api.send(Request("GET", f"/api/orgs/{world.org}/teams")).status == 401
    assert_error(local_api.send(Request("GET", f"/api/orgs/{world.org}/teams?cursor=abc",
                                        headers=member.auth)), 400, "validation_error")


def test_list_team_members_any_member_paginated(local_api, world):
    users = [staff(local_api, world.owner, world.org) for _ in range(3)]
    roles = ["lead", "member", "member"]
    for user, role in zip(users, roles):
        add_team_member(world.owner, world.org, world.teams["M"], user.id, role)
    outsider = staff(local_api, world.owner, world.org)  # in no team: may still list
    items, pages = walk(local_api, f"/api/orgs/{world.org}/teams/{world.teams['M']}/members",
                        outsider.auth, limit=2)
    assert pages == 2
    assert [(i["user"]["id"], i["role"]) for i in items] == [(u.id, r) for u, r in zip(users, roles)]
    assert all(set(i) == {"user", "role"} and "password_hash" not in i["user"] for i in items)
    other_owner = register(local_api)
    other = create_org(local_api, other_owner)["id"]
    foreign = create_team(other_owner, other, "Foreign")["id"]
    for team in (foreign, MISSING, "x"):
        reply = local_api.send(Request("GET", f"/api/orgs/{world.org}/teams/{team}/members",
                                       headers=outsider.auth))
        assert_error(reply, 404, "not_found")
    # 404 for the team wins over 400 for the cursor.
    reply = local_api.send(Request("GET", f"/api/orgs/{world.org}/teams/{MISSING}/members?cursor=x",
                                   headers=outsider.auth))
    assert_error(reply, 404, "not_found")
