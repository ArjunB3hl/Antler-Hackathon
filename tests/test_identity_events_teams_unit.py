"""TeamScope semantics (contract T1/T3), no database."""

from __future__ import annotations

from app.teams import COVERS_SQL, LEADS_SQL, OWNER_SCOPE, TeamScope

NO_TEAM = TeamScope(is_owner=False, in_any_team=False, covered=frozenset(), led=frozenset())
MEMBER = TeamScope(is_owner=False, in_any_team=True, covered=frozenset({"m", "leaf"}), led=frozenset())
LEAD = TeamScope(is_owner=False, in_any_team=True, covered=frozenset({"t", "m", "s"}),
                 led=frozenset({"t", "m", "s"}))


def test_owner_covers_and_leads_everything():
    for team in (None, "x"):
        assert OWNER_SCOPE.covers(team) and OWNER_SCOPE.leads(team)
    assert OWNER_SCOPE.is_lead
    assert OWNER_SCOPE.cover_filter() == (True, []) and OWNER_SCOPE.lead_filter() == (True, [])


def test_staff_in_no_team_covers_everything_leads_nothing():
    assert NO_TEAM.covers("anything") and NO_TEAM.covers(None)
    assert not NO_TEAM.leads("anything") and not NO_TEAM.leads(None) and not NO_TEAM.is_lead
    assert NO_TEAM.cover_filter() == (True, []) and NO_TEAM.lead_filter() == (False, [])


def test_member_covers_subtree_and_unassigned_only():
    assert MEMBER.covers("m") and MEMBER.covers("leaf") and MEMBER.covers(None)
    assert not MEMBER.covers("t") and not MEMBER.covers("s")
    assert not MEMBER.leads("m") and not MEMBER.is_lead
    assert MEMBER.cover_filter() == (False, ["leaf", "m"])


def test_nobody_but_the_owner_leads_an_unassigned_event():
    assert LEAD.leads("m") and not LEAD.leads(None) and not LEAD.leads("v") and LEAD.is_lead
    assert LEAD.lead_filter() == (False, ["m", "s", "t"])


def test_sql_fragments_cast_the_array():
    assert COVERS_SQL.format(col="e.team_id") == "(%s OR e.team_id IS NULL OR e.team_id = ANY(%s::text[]))"
    assert LEADS_SQL.format(col="e.team_id") == "(%s OR e.team_id = ANY(%s::text[]))"
