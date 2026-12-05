"""Addendum A (teams), foundation: team routes, load_scope through the private event read and
list, and team_id on event create and on every event object.

Tree used by most tests (one org):

    Toronto            (root)            event e_T
    ├── Music                            event e_M
    │   └── Leaf                         event e_L
    └── Sports                           event e_S
    Vancouver          (root)            event e_V
    (no team)                            event e_none
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from tests.http_harness import Request
from tests.identity_events_support import (
    assert_error,
    create_org,
    db_sql,  # noqa: F401  (fixture)
    publish,
    add_ticket_type,
    register,
    walk,
)
from tests.team_fixtures import (
    add_team_member,
    create_event_in_team,
    create_team,
    remove_team_member,
)

MISSING = "00000000-0000-4000-8000-000000000000"


def join_org(api, owner, org_id: str, user, role: str = "staff") -> None:
    reply = api.send(Request("POST", f"/api/orgs/{org_id}/members", {"email": user.email, "role": role},
                             owner.auth))
    assert reply.status == 201


def staff(api, owner, org_id: str):
    user = register(api)
    join_org(api, owner, org_id, user)
    return user


def can_read(api, user, org_id: str, event_id: str) -> bool:
    reply = api.send(Request("GET", f"/api/orgs/{org_id}/events/{event_id}", headers=user.auth))
    assert reply.status in (200, 404)
    if reply.status == 404:
        assert reply.json()["error"]["code"] == "not_found"
    return reply.status == 200


def listed(api, user, org_id: str) -> list[str]:
    return [e["id"] for e in walk(api, f"/api/orgs/{org_id}/events", user.auth, limit=2)[0]]


@dataclass
class World:
    org: str
    owner: object
    teams: dict
    events: dict

    def visible(self, api, user) -> set[str]:
        return {name for name, eid in self.events.items() if can_read(api, user, self.org, eid)}


@pytest.fixture
def world(local_api) -> World:
    owner = register(local_api)
    org = create_org(local_api, owner)["id"]
    t = create_team(owner, org, "Toronto")
    m = create_team(owner, org, "Music", t["id"])
    leaf = create_team(owner, org, "Leaf", m["id"])
    s = create_team(owner, org, "Sports", t["id"])
    v = create_team(owner, org, "Vancouver")
    teams = {"T": t["id"], "M": m["id"], "L": leaf["id"], "S": s["id"], "V": v["id"]}
    events = {name: create_event_in_team(owner, org, tid)["id"] for name, tid in teams.items()}
    events["none"] = create_event_in_team(owner, org, None)["id"]
    return World(org, owner, teams, events)


ALL = {"T", "M", "L", "S", "V", "none"}


# --- load_scope matrix through the private event read and list -------------------------------


def test_owner_covers_everything_even_inside_a_team(local_api, world):
    assert world.visible(local_api, world.owner) == ALL
    add_team_member(world.owner, world.org, world.teams["L"], world.owner.id, "member")
    assert world.visible(local_api, world.owner) == ALL  # rule 2: teams change nothing for owners


def test_staff_in_no_team_covers_everything(local_api, world):
    user = staff(local_api, world.owner, world.org)
    assert world.visible(local_api, user) == ALL
    assert set(listed(local_api, user, world.org)) == set(world.events.values())


def test_member_covers_own_subtree_only_never_up_or_sideways(local_api, world):
    user = staff(local_api, world.owner, world.org)
    add_team_member(world.owner, world.org, world.teams["M"], user.id, "member")
    # Addendum rule 7: a member of Toronto > Music sees neither Toronto nor Toronto > Sports.
    assert world.visible(local_api, user) == {"M", "L", "none"}
    assert sorted(listed(local_api, user, world.org)) == sorted(
        world.events[n] for n in ("M", "L", "none"))


def test_lead_covers_own_subtree(local_api, world):
    user = staff(local_api, world.owner, world.org)
    add_team_member(world.owner, world.org, world.teams["T"], user.id, "lead")
    assert world.visible(local_api, user) == {"T", "M", "L", "S", "none"}


def test_sibling_team_is_404(local_api, world):
    user = staff(local_api, world.owner, world.org)
    add_team_member(world.owner, world.org, world.teams["S"], user.id, "member")
    assert world.visible(local_api, user) == {"S", "none"}


def test_parent_membership_covers_children_child_membership_not_parent(local_api, world):
    parent_only, child_only = staff(local_api, world.owner, world.org), staff(local_api, world.owner, world.org)
    add_team_member(world.owner, world.org, world.teams["T"], parent_only.id, "member")
    add_team_member(world.owner, world.org, world.teams["L"], child_only.id, "member")
    assert {"M", "L", "S"} <= world.visible(local_api, parent_only)
    assert world.visible(local_api, child_only) == {"L", "none"}


def test_overlapping_parent_and_child_memberships_list_each_event_once(local_api, world):
    user = staff(local_api, world.owner, world.org)
    add_team_member(world.owner, world.org, world.teams["T"], user.id, "member")
    add_team_member(world.owner, world.org, world.teams["M"], user.id, "lead")
    add_team_member(world.owner, world.org, world.teams["L"], user.id, "member")
    ids = listed(local_api, user, world.org)
    assert len(ids) == len(set(ids))
    assert set(ids) == {world.events[n] for n in ("T", "M", "L", "S", "none")}


def test_teams_are_per_org(local_api, world):
    """In a team of org A, in no team of org B: covers everything in B."""
    user = staff(local_api, world.owner, world.org)
    add_team_member(world.owner, world.org, world.teams["L"], user.id, "member")
    other_owner = register(local_api)
    other = create_org(local_api, other_owner)["id"]
    join_org(local_api, other_owner, other, user)
    b_team = create_team(other_owner, other, "B")
    b_event = create_event_in_team(other_owner, other, b_team["id"])["id"]
    assert can_read(local_api, user, other, b_event)
    assert world.visible(local_api, user) == {"L", "none"}


def test_same_staff_before_and_after_first_team_and_after_last(local_api, world):
    user = staff(local_api, world.owner, world.org)
    assert can_read(local_api, user, world.org, world.events["V"])
    add_team_member(world.owner, world.org, world.teams["M"], user.id, "member")
    assert not can_read(local_api, user, world.org, world.events["V"])
    assert can_read(local_api, user, world.org, world.events["M"])
    remove_team_member(world.owner, world.org, world.teams["M"], user.id)
    assert can_read(local_api, user, world.org, world.events["V"])  # rule 3 applies again


def test_removing_from_org_removes_team_memberships(local_api, world):
    user = staff(local_api, world.owner, world.org)
    add_team_member(world.owner, world.org, world.teams["M"], user.id, "member")
    assert local_api.send(Request("DELETE", f"/api/orgs/{world.org}/members/{user.id}",
                                  headers=world.owner.auth)).status == 204
    join_org(local_api, world.owner, world.org, user)
    assert world.visible(local_api, user) == ALL  # back with no team at all
    assert_error(remove_team_member(world.owner, world.org, world.teams["M"], user.id, expect=None),
                 404, "not_found")


# --- team_id on events ------------------------------------------------------------------------


def test_team_id_on_private_and_public_event_objects(local_api, world):
    eid = world.events["M"]
    detail = local_api.send(Request("GET", f"/api/orgs/{world.org}/events/{eid}", headers=world.owner.auth))
    assert detail.json()["event"]["team_id"] == world.teams["M"]
    add_ticket_type(local_api, world.owner, world.org, eid)
    published = publish(local_api, world.owner, world.org, eid)
    assert published.json()["event"]["team_id"] == world.teams["M"]
    public = local_api.send(Request("GET", f"/api/events/{eid}"))
    assert public.json()["event"]["team_id"] == world.teams["M"]
    none = local_api.send(Request("GET", f"/api/orgs/{world.org}/events/{world.events['none']}",
                                  headers=world.owner.auth))
    assert "team_id" in none.json()["event"] and none.json()["event"]["team_id"] is None


def test_create_event_team_rules(local_api, world):
    member = staff(local_api, world.owner, world.org)
    add_team_member(world.owner, world.org, world.teams["M"], member.id, "member")
    nobody = staff(local_api, world.owner, world.org)
    other_owner = register(local_api)
    other = create_org(local_api, other_owner)["id"]
    foreign = create_team(other_owner, other, "Foreign")["id"]

    assert create_event_in_team(member, world.org, world.teams["L"])["team_id"] == world.teams["L"]
    assert create_event_in_team(member, world.org, None)["team_id"] is None
    assert_error(create_event_in_team(member, world.org, world.teams["S"], expect=None), 403, "forbidden")
    assert_error(create_event_in_team(member, world.org, world.teams["T"], expect=None), 403, "forbidden")
    assert create_event_in_team(nobody, world.org, world.teams["V"])["team_id"] == world.teams["V"]
    for bad in (foreign, MISSING, "not-an-id"):
        assert_error(create_event_in_team(world.owner, world.org, bad, expect=None), 404, "not_found")
    from tests.team_fixtures import event_body
    reply = local_api.send(Request("POST", f"/api/orgs/{world.org}/events", event_body(team_id=5),
                                   world.owner.auth))
    assert_error(reply, 400, "validation_error")


# --- team routes ------------------------------------------------------------------------------


def test_create_team_permissions_and_validation(local_api, world):
    lead = staff(local_api, world.owner, world.org)
    add_team_member(world.owner, world.org, world.teams["T"], lead.id, "lead")
    member = staff(local_api, world.owner, world.org)
    add_team_member(world.owner, world.org, world.teams["M"], member.id, "member")
    nobody = staff(local_api, world.owner, world.org)
    stranger = register(local_api)

    root = create_team(world.owner, world.org, "Root")
    assert root["parent_team_id"] is None and root["org_id"] == world.org
    child = create_team(lead, world.org, "Under Music", world.teams["M"])  # lead of an ancestor
    assert child["parent_team_id"] == world.teams["M"]
    assert_error(create_team(lead, world.org, "Root2", expect=None), 403, "forbidden")
    assert_error(create_team(lead, world.org, "X", world.teams["V"], expect=None), 403, "forbidden")
    assert_error(create_team(member, world.org, "X", world.teams["M"], expect=None), 403, "forbidden")
    assert_error(create_team(nobody, world.org, "X", world.teams["M"], expect=None), 403, "forbidden")
    assert_error(create_team(stranger, world.org, "X", expect=None), 404, "not_found")
    assert_error(create_team(world.owner, MISSING, "X", expect=None), 404, "not_found")
    assert_error(create_team(world.owner, world.org, "X", MISSING, expect=None), 404, "not_found")
    other_owner = register(local_api)
    other = create_org(local_api, other_owner)["id"]
    foreign = create_team(other_owner, other, "Foreign")["id"]
    assert_error(create_team(world.owner, world.org, "X", foreign, expect=None), 404, "not_found")
    for body in ({}, {"name": ""}, {"name": "X", "extra": 1}, {"name": "X", "parent_team_id": 7}):
        reply = local_api.send(Request("POST", f"/api/orgs/{world.org}/teams", body, world.owner.auth))
        assert_error(reply, 400, "validation_error")
    reply = local_api.send(Request("POST", f"/api/orgs/{world.org}/teams", {"name": "X"}))
    assert reply.status == 401


def test_depth_five_is_valid_six_is_too_deep(local_api, world):
    parent = None
    for level in range(1, 6):
        parent = create_team(world.owner, world.org, f"L{level}", parent)["id"]
    assert_error(create_team(world.owner, world.org, "L6", parent, expect=None), 400, "team_too_deep")


def test_add_team_member_rules(local_api, world):
    owner, org, teams = world.owner, world.org, world.teams
    lead = staff(local_api, owner, org)
    add_team_member(owner, org, teams["T"], lead.id, "lead")
    inside = staff(local_api, owner, org)
    add_team_member(owner, org, teams["S"], inside.id, "member")
    no_team = staff(local_api, owner, org)
    outside = staff(local_api, owner, org)
    add_team_member(owner, org, teams["V"], outside.id, "member")
    stranger = register(local_api)

    added = add_team_member(lead, org, teams["M"], inside.id, "lead")
    assert added["team_id"] == teams["M"] and added["role"] == "lead"
    assert added["user"]["id"] == inside.id and set(added["user"]) >= {"id", "email", "name"}
    # A lead can neither give someone their first team nor pull someone in from outside.
    assert_error(add_team_member(lead, org, teams["M"], no_team.id, expect=None), 403, "forbidden")
    assert_error(add_team_member(lead, org, teams["M"], outside.id, expect=None), 403, "forbidden")
    # 409 whatever the role.
    assert_error(add_team_member(lead, org, teams["M"], inside.id, "member", expect=None),
                 409, "already_member")
    assert_error(add_team_member(owner, org, teams["S"], inside.id, "lead", expect=None),
                 409, "already_member")
    # Must be an org member (rule 1), else 404.
    assert_error(add_team_member(owner, org, teams["M"], stranger.id, expect=None), 404, "not_found")
    assert_error(add_team_member(owner, org, teams["M"], "nope", expect=None), 404, "not_found")
    # Who may manage.
    member = staff(local_api, owner, org)
    add_team_member(owner, org, teams["M"], member.id, "member")
    assert_error(add_team_member(member, org, teams["M"], inside.id, expect=None), 403, "forbidden")
    assert_error(add_team_member(no_team, org, teams["M"], inside.id, expect=None), 403, "forbidden")
    assert_error(add_team_member(lead, org, teams["V"], inside.id, expect=None), 403, "forbidden")
    assert_error(add_team_member(stranger, org, teams["M"], inside.id, expect=None), 404, "not_found")
    assert_error(add_team_member(owner, org, MISSING, inside.id, expect=None), 404, "not_found")
    other_owner = register(local_api)
    other = create_org(local_api, other_owner)["id"]
    foreign = create_team(other_owner, other, "Foreign")["id"]
    assert_error(add_team_member(owner, org, foreign, inside.id, expect=None), 404, "not_found")
    # The owner may add anyone's first team.
    add_team_member(owner, org, teams["M"], no_team.id, "member")
    for body in ({"user_id": inside.id}, {"user_id": inside.id, "role": "owner"},
                 {"user_id": inside.id, "role": "member", "x": 1}):
        reply = local_api.send(Request("POST", f"/api/orgs/{org}/teams/{teams['L']}/members", body, owner.auth))
        assert_error(reply, 400, "validation_error")


def test_remove_team_member_rules(local_api, world):
    owner, org, teams = world.owner, world.org, world.teams
    lead = staff(local_api, owner, org)
    add_team_member(owner, org, teams["T"], lead.id, "lead")
    two = staff(local_api, owner, org)
    add_team_member(owner, org, teams["M"], two.id, "member")
    add_team_member(owner, org, teams["S"], two.id, "member")
    one = staff(local_api, owner, org)
    add_team_member(owner, org, teams["L"], one.id, "member")
    member = staff(local_api, owner, org)
    add_team_member(owner, org, teams["M"], member.id, "member")

    remove_team_member(lead, org, teams["M"], two.id)  # not their last team
    assert_error(remove_team_member(lead, org, teams["S"], two.id, expect=None), 403, "forbidden")
    assert_error(remove_team_member(lead, org, teams["L"], one.id, expect=None), 403, "forbidden")
    assert_error(remove_team_member(lead, org, teams["T"], lead.id, expect=None), 403, "forbidden")
    assert_error(remove_team_member(member, org, teams["L"], one.id, expect=None), 403, "forbidden")
    assert_error(remove_team_member(lead, org, teams["M"], one.id, expect=None), 404, "not_found")
    assert_error(remove_team_member(lead, org, teams["M"], MISSING, expect=None), 404, "not_found")
    remove_team_member(owner, org, teams["S"], two.id)  # owner: even the last team
    remove_team_member(owner, org, teams["T"], lead.id)


def test_db_assisted_lead_user_ids_and_leads_sql_on_postgres(local_api, world, db_sql):
    """lead_user_ids' query and the LEADS_SQL / COVERS_SQL predicates, run on Postgres itself
    (other lanes call them; empty arrays are the common case)."""
    from app.teams import _LEADS_OF, COVERS_SQL, LEADS_SQL
    from tests.identity_events_support import checked_id

    toronto_lead, music_member, vancouver_lead = (staff(local_api, world.owner, world.org) for _ in range(3))
    add_team_member(world.owner, world.org, world.teams["T"], toronto_lead.id, "lead")
    add_team_member(world.owner, world.org, world.teams["M"], music_member.id, "member")
    add_team_member(world.owner, world.org, world.teams["V"], vancouver_lead.id, "lead")

    def leads_of(team_id: str) -> set[str]:
        sql = _LEADS_OF.replace("%(team_id)s", f"'{checked_id(team_id)}'").replace("%(max_depth)s", "5")
        return set(filter(None, db_sql(sql).splitlines()))

    assert leads_of(world.teams["L"]) == {toronto_lead.id}
    assert leads_of(world.teams["V"]) == {vancouver_lead.id}
    assert leads_of(world.teams["M"]) == {toronto_lead.id}

    org = checked_id(world.org)

    def count(fragment: str, flag: str, array: str) -> int:
        pred = fragment.format(col="team_id").replace("%s", flag, 1).replace("%s", array, 1)
        return int(db_sql(f"SELECT count(*) FROM events WHERE org_id = '{org}' AND {pred}"))

    assert count(LEADS_SQL, "false", "'{}'") == 0
    assert count(LEADS_SQL, "true", "'{}'") == 6
    assert count(COVERS_SQL, "false", "'{}'") == 1  # only the event with no team
    music = checked_id(world.teams["M"])
    assert count(LEADS_SQL, "false", f"ARRAY['{music}']") == 1


# --- security audit of 5 December 2026, finding 4 ---------------------------------------------


def test_a_lead_of_two_unrelated_subtrees_cannot_carry_a_user_from_one_into_the_other(local_api, world):
    """Addendum A: "a lead can only add users who are already in a team of THAT subtree" -- the
    subtree of the team being added to, not every subtree the lead leads."""
    lead = staff(local_api, world.owner, world.org)
    add_team_member(world.owner, world.org, world.teams["M"], lead.id, "lead")   # Music (+ Leaf)
    add_team_member(world.owner, world.org, world.teams["V"], lead.id, "lead")   # Vancouver
    in_v = staff(local_api, world.owner, world.org)
    add_team_member(world.owner, world.org, world.teams["V"], in_v.id, "member")
    in_leaf = staff(local_api, world.owner, world.org)
    add_team_member(world.owner, world.org, world.teams["L"], in_leaf.id, "member")

    # Vancouver's member is not in Music's subtree: the lead may not add them to Music or Leaf,
    # as member or as lead.
    for team, role in (("M", "member"), ("M", "lead"), ("L", "member")):
        reply = add_team_member(lead, world.org, world.teams[team], in_v.id, role, expect=None)
        assert reply.status == 403, (team, role, reply.status)
        assert reply.json()["error"]["code"] == "forbidden"
    # And the other way round.
    reply = add_team_member(lead, world.org, world.teams["V"], in_leaf.id, "member", expect=None)
    assert reply.status == 403
    # Inside one subtree the lead still can: Leaf's member into Music.
    add_team_member(lead, world.org, world.teams["M"], in_leaf.id, "member")
    # Nothing was added by the refusals: the owner can still add Vancouver's member to Music.
    add_team_member(world.owner, world.org, world.teams["M"], in_v.id, "member")
