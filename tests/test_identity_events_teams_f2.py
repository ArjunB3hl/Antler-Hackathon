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


# --- (c) PATCH / DELETE team ------------------------------------------------------------------


def patch_team(api, actor, org: str, team: str, body: dict):
    return api.send(Request("PATCH", f"/api/orgs/{org}/teams/{team}", body, actor.auth))


def delete_team(api, actor, org: str, team: str):
    return api.send(Request("DELETE", f"/api/orgs/{org}/teams/{team}", headers=actor.auth))


def test_patch_team_rename_reparent_and_permissions(local_api, world):
    owner, org, teams = world.owner, world.org, world.teams
    lead = staff(local_api, owner, org)
    add_team_member(owner, org, teams["T"], lead.id, "lead")
    reply = patch_team(local_api, owner, org, teams["M"], {"name": "Music & Arts"})
    assert reply.status == 200
    assert reply.json()["team"]["name"] == "Music & Arts"
    assert reply.json()["team"]["parent_team_id"] == teams["T"]
    # Move Music (with Leaf) under Vancouver; then make it a root.
    reply = patch_team(local_api, owner, org, teams["M"], {"parent_team_id": teams["V"]})
    assert reply.status == 200 and reply.json()["team"]["parent_team_id"] == teams["V"]
    reply = patch_team(local_api, owner, org, teams["M"], {"parent_team_id": None})
    assert reply.status == 200 and reply.json()["team"]["parent_team_id"] is None
    assert patch_team(local_api, owner, org, teams["M"], {}).status == 200  # no change
    # Org owner only: a lead of an ancestor or staff get 403; outsiders and foreign teams 404.
    assert_error(patch_team(local_api, lead, org, teams["S"], {"name": "x"}), 403, "forbidden")
    assert_error(patch_team(local_api, lead, org, MISSING, {"name": "x"}), 404, "not_found")
    stranger = register(local_api)
    assert_error(patch_team(local_api, stranger, org, teams["S"], {"name": "x"}), 404, "not_found")
    other_owner = register(local_api)
    other = create_org(local_api, other_owner)["id"]
    foreign = create_team(other_owner, other, "Foreign")["id"]
    assert_error(patch_team(local_api, owner, org, foreign, {"name": "x"}), 404, "not_found")
    assert_error(patch_team(local_api, owner, org, teams["S"], {"parent_team_id": foreign}), 404, "not_found")
    assert_error(patch_team(local_api, owner, org, teams["S"], {"parent_team_id": MISSING}), 404, "not_found")
    for body in ({"name": ""}, {"name": None}, {"x": 1}, {"parent_team_id": 3}):
        assert_error(patch_team(local_api, owner, org, teams["S"], body), 400, "validation_error")


def test_patch_team_cycle(local_api, world):
    owner, org, teams = world.owner, world.org, world.teams
    assert_error(patch_team(local_api, owner, org, teams["T"], {"parent_team_id": teams["T"]}), 400, "team_cycle")
    assert_error(patch_team(local_api, owner, org, teams["T"], {"parent_team_id": teams["L"]}), 400, "team_cycle")
    assert_error(patch_team(local_api, owner, org, teams["M"], {"parent_team_id": teams["L"]}), 400, "team_cycle")


def test_patch_team_depth_checks_the_deepest_descendant(local_api, world):
    owner, org = world.owner, world.org
    # A(1) > B(2) > C(3)   and   D(1) > E(2) > F(3)
    a = create_team(owner, org, "A")["id"]
    b = create_team(owner, org, "B", a)["id"]
    create_team(owner, org, "C", b)
    d = create_team(owner, org, "D")["id"]
    e = create_team(owner, org, "E", d)["id"]
    f = create_team(owner, org, "F", e)["id"]
    # Under F, C would be at level 6.
    assert_error(patch_team(local_api, owner, org, a, {"parent_team_id": f}), 400, "team_too_deep")
    # Under E, C lands exactly at level 5: valid.
    assert patch_team(local_api, owner, org, a, {"parent_team_id": e}).status == 200
    # Nothing more can go under C (now level 5).
    teams, _ = walk(local_api, f"/api/orgs/{org}/teams", owner.auth)
    c = next(t["id"] for t in teams if t["name"] == "C")
    assert_error(create_team(owner, org, "H", c, expect=None), 400, "team_too_deep")
    # G is level 4 under F; B (with C below it, height 2) under G would put C at level 6.
    g = create_team(owner, org, "G", f)["id"]
    assert_error(patch_team(local_api, owner, org, b, {"parent_team_id": g}), 400, "team_too_deep")
    assert patch_team(local_api, owner, org, b, {"parent_team_id": f}).status == 200  # C at 5


def test_delete_team_rules(local_api, world):
    owner, org, teams = world.owner, world.org, world.teams
    lead = staff(local_api, owner, org)
    add_team_member(owner, org, teams["T"], lead.id, "lead")
    assert_error(delete_team(local_api, owner, org, teams["T"]), 409, "team_not_empty")  # children
    assert_error(delete_team(local_api, owner, org, teams["L"]), 409, "team_not_empty")  # an event
    assert_error(delete_team(local_api, lead, org, teams["L"]), 403, "forbidden")
    assert_error(delete_team(local_api, owner, org, MISSING), 404, "not_found")
    # Memberships alone do not block, and go with the team.
    empty = create_team(owner, org, "Empty", teams["V"])["id"]
    member = staff(local_api, owner, org)
    add_team_member(owner, org, empty, member.id, "member")
    assert world.visible(local_api, member) == {"none"}
    assert delete_team(local_api, owner, org, empty).status == 204
    assert world.visible(local_api, member) == ALL  # no team left: rule 3 again
    assert_error(delete_team(local_api, owner, org, empty), 404, "not_found")
    reply = local_api.send(Request("GET", f"/api/orgs/{org}/teams/{empty}/members", headers=owner.auth))
    assert_error(reply, 404, "not_found")


# --- (d) moving an event between teams --------------------------------------------------------


def move(api, actor, world, name: str, team_id):
    return api.send(Request("PATCH", event_path(world, name), {"team_id": team_id}, actor.auth))


def test_event_team_moves(local_api, world):
    owner, org, teams = world.owner, world.org, world.teams
    lead_t = staff(local_api, owner, org)
    add_team_member(owner, org, teams["T"], lead_t.id, "lead")
    lead_m = staff(local_api, owner, org)
    add_team_member(owner, org, teams["M"], lead_m.id, "lead")
    member_m = staff(local_api, owner, org)
    add_team_member(owner, org, teams["M"], member_m.id, "member")
    no_team = staff(local_api, owner, org)

    # A lead of both the current and the new team (here through Toronto) may move it.
    reply = move(local_api, lead_t, world, "M", teams["S"])
    assert reply.status == 200 and reply.json()["event"]["team_id"] == teams["S"]
    # Leads cannot move an event to or from "no team".
    assert_error(move(local_api, lead_t, world, "S", None), 403, "forbidden")
    assert_error(move(local_api, lead_t, world, "none", teams["S"]), 403, "forbidden")
    # Leading only the current team is not enough; neither is merely covering both.
    assert_error(move(local_api, lead_m, world, "L", teams["V"]), 403, "forbidden")
    assert_error(move(local_api, member_m, world, "L", teams["M"]), 403, "forbidden")
    # Staff in no team see everything but may not move anything.
    assert_error(move(local_api, no_team, world, "V", teams["T"]), 403, "forbidden")
    # Not covered at all: 404 (not 403).
    assert_error(move(local_api, member_m, world, "V", teams["M"]), 404, "not_found")
    # The owner may do anything, including to and from no team.
    assert move(local_api, owner, world, "S", None).json()["event"]["team_id"] is None
    assert move(local_api, owner, world, "none", teams["L"]).json()["event"]["team_id"] == teams["L"]
    # A team of another org, or unknown: 404.
    other_owner = register(local_api)
    other = create_org(local_api, other_owner)["id"]
    foreign = create_team(other_owner, other, "Foreign")["id"]
    for bad in (foreign, MISSING, "x"):
        assert_error(move(local_api, owner, world, "T", bad), 404, "not_found")


def test_event_patch_without_team_id_keeps_it_and_same_team_is_no_move(local_api, world):
    owner, org, teams = world.owner, world.org, world.teams
    member_m = staff(local_api, owner, org)
    add_team_member(owner, org, teams["M"], member_m.id, "member")
    reply = local_api.send(Request("PATCH", event_path(world, "L"), {"title": "Kept"}, member_m.auth))
    assert reply.status == 200 and reply.json()["event"]["team_id"] == teams["L"]
    # Naming the team the event already has is not a move: allowed to anyone who may edit it.
    reply = local_api.send(Request("PATCH", event_path(world, "L"),
                                   {"team_id": teams["L"], "title": "Same"}, member_m.auth))
    assert reply.status == 200 and reply.json()["event"]["team_id"] == teams["L"]
    assert local_api.send(Request("PATCH", event_path(world, "none"), {"team_id": None},
                                  member_m.auth)).status == 200
