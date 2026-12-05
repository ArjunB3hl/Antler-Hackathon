"""Team scope (Addendum A): which events a user covers and leads inside one organization.

Every area asks this module and nothing else; nobody writes their own tree-walking SQL.

    role = await require_member(conn, org_id, user, ANY_ROLE)     # "owner" / "staff"
    scope = await load_scope(conn, org_id, user["id"], role)
    if not scope.covers(event_team_id): raise not_found()          # rule 8: 404, never 403
    ... f"WHERE e.org_id = %s AND {COVERS_SQL.format(col='e.team_id')}", (org_id, *scope.cover_filter())

Words (addendum "Words used below"):
  * covers(event): the event has no team, or its team is in the subtree of ANY team the user
    belongs to (lead or member). An org owner covers everything (rule 2); org staff in no team of
    this org cover everything (rule 3).
  * leads(event): the event's team is in the subtree of a team where the user is `lead`.
    Nobody leads an event with no team, except that an org owner leads everything.

`load_scope` runs on the CALLER's connection, so it sees the same snapshot as a read (inside
`member_snapshot`) or the same transaction as a write. For an owner it runs no query; otherwise
ONE recursive query, bounded by the maximum depth. A team reached from two of the user's teams
(say a parent and its child) appears once: the result is a set, and list filters use
`= ANY(...)` against it, never a join on memberships, so no row or amount is duplicated.
"""

from __future__ import annotations

from dataclasses import dataclass

from psycopg import AsyncConnection

from app.orgs import OWNER, not_found
from app.validation import is_well_formed_id

MAX_DEPTH = 5  # a root team is level 1; teams nest up to 5 levels deep

# The array is cast explicitly: the empty list (every owner and zero-team staff request) must
# not hit a typing error.
COVERS_SQL = "(%s OR {col} IS NULL OR {col} = ANY(%s::text[]))"
LEADS_SQL = "(%s OR {col} = ANY(%s::text[]))"


@dataclass(frozen=True, slots=True)
class TeamScope:
    is_owner: bool
    in_any_team: bool  # belongs to at least one team of THIS org
    covered: frozenset[str]  # team ids in the subtree of any team the user belongs to
    led: frozenset[str]  # team ids in the subtree of any team where the user is lead

    def covers(self, team_id: str | None) -> bool:
        return self.is_owner or not self.in_any_team or team_id is None or team_id in self.covered

    def leads(self, team_id: str | None) -> bool:
        return self.is_owner or (team_id is not None and team_id in self.led)

    @property
    def is_lead(self) -> bool:
        """May use the lead routes at all (ledger, webhooks)."""
        return self.is_owner or bool(self.led)

    def cover_filter(self) -> tuple[bool, list[str]]:
        return (self.is_owner or not self.in_any_team, sorted(self.covered))

    def lead_filter(self) -> tuple[bool, list[str]]:
        return (self.is_owner, sorted(self.led))


OWNER_SCOPE = TeamScope(is_owner=True, in_any_team=False, covered=frozenset(), led=frozenset())

# Every team in the subtree of each of the user's teams, with whether it is reached from a team
# the user leads. Depth is bounded: from a level-1 team, a descendant is at most 4 levels below.
_SCOPE = """
WITH RECURSIVE sub (id, led, depth) AS (
    SELECT t.id, m.role = 'lead', 1
    FROM team_memberships m
    JOIN teams t ON t.id = m.team_id
    WHERE m.org_id = %(org_id)s AND m.user_id = %(user_id)s
  UNION ALL
    SELECT c.id, s.led, s.depth + 1
    FROM sub s
    JOIN teams c ON c.parent_team_id = s.id
    WHERE s.depth < %(max_depth)s AND c.org_id = %(org_id)s
)
SELECT id, bool_or(led) FROM sub GROUP BY id
"""

# Users who are `lead` of this team or of any of its ancestors.
_LEADS_OF = """
WITH RECURSIVE anc (id, parent_team_id, depth) AS (
    SELECT id, parent_team_id, 1 FROM teams WHERE id = %(team_id)s
  UNION ALL
    SELECT t.id, t.parent_team_id, a.depth + 1
    FROM anc a
    JOIN teams t ON t.id = a.parent_team_id
    WHERE a.depth < %(max_depth)s
)
SELECT DISTINCT m.user_id
FROM team_memberships m
WHERE m.role = 'lead' AND m.team_id IN (SELECT id FROM anc)
"""


async def load_scope(conn: AsyncConnection, org_id: str, user_id: str, role: str) -> TeamScope:
    """`role` is the org role require_member returned ("owner" / "staff")."""
    if role == OWNER:
        return OWNER_SCOPE
    cur = await conn.execute(_SCOPE, {"org_id": org_id, "user_id": user_id, "max_depth": MAX_DEPTH})
    rows = await cur.fetchall()
    return TeamScope(
        is_owner=False,
        # Every membership reaches at least its own team, so any row means "in a team".
        in_any_team=bool(rows),
        covered=frozenset(r[0] for r in rows),
        led=frozenset(r[0] for r in rows if r[1]),
    )


# The subtree a lead manages `team_id` through: every team under the HIGHEST ancestor of
# `team_id` (or `team_id` itself) where the user is `lead`. Empty when the user leads none.
_LED_SUBTREE_OF = """
WITH RECURSIVE anc (id, parent_team_id, depth) AS (
    SELECT id, parent_team_id, 1 FROM teams WHERE id = %(team_id)s AND org_id = %(org_id)s
  UNION ALL
    SELECT t.id, t.parent_team_id, a.depth + 1
    FROM anc a
    JOIN teams t ON t.id = a.parent_team_id
    WHERE a.depth < %(max_depth)s
),
root AS (
    SELECT a.id
    FROM anc a
    JOIN team_memberships m ON m.team_id = a.id AND m.user_id = %(user_id)s AND m.role = 'lead'
    ORDER BY a.depth DESC
    LIMIT 1
),
sub (id, depth) AS (
    SELECT id, 1 FROM root
  UNION ALL
    SELECT c.id, s.depth + 1
    FROM sub s
    JOIN teams c ON c.parent_team_id = s.id
    WHERE s.depth < %(max_depth)s AND c.org_id = %(org_id)s
)
SELECT id FROM sub
"""


async def led_subtree_of(conn: AsyncConnection, org_id: str, user_id: str,
                         team_id: str) -> frozenset[str]:
    """The team ids of the one subtree through which `user_id` leads `team_id` (Addendum A:
    "a lead can only add users who are already in a team of that subtree"). A lead of two
    unrelated subtrees gets only the one that contains `team_id`."""
    cur = await conn.execute(_LED_SUBTREE_OF, {
        "team_id": team_id, "org_id": org_id, "user_id": user_id, "max_depth": MAX_DEPTH})
    return frozenset(r[0] for r in await cur.fetchall())


async def lead_user_ids(conn: AsyncConnection, team_id: str | None) -> frozenset[str]:
    """Users who lead this team or any ancestor (empty for None). For webhook recipients."""
    if team_id is None:
        return frozenset()
    cur = await conn.execute(_LEADS_OF, {"team_id": team_id, "max_depth": MAX_DEPTH})
    return frozenset(r[0] for r in await cur.fetchall())


_TEAM_IN_ORG = "SELECT parent_team_id FROM teams WHERE id = %s AND org_id = %s"


async def require_team_in_org(conn: AsyncConnection, team_id: str, org_id: str, *,
                              lock: bool = False) -> str | None:
    """Return the team's parent_team_id, or raise 404 (malformed, unknown, or another org's).

    lock=True (inside a transaction that is about to WRITE this team id, e.g. an event's
    team_id, without holding the organization lock): hold the team row FOR KEY SHARE until
    commit. DELETE team takes the row FOR UPDATE before checking that the team is empty, so a
    racing writer either commits first (the delete answers 409 team_not_empty) or finds the
    team gone (404) -- never a foreign-key error.
    """
    if not is_well_formed_id(team_id):
        raise not_found()
    cur = await conn.execute(_TEAM_IN_ORG + (" FOR KEY SHARE" if lock else ""), (team_id, org_id))
    row = await cur.fetchone()
    if row is None:
        raise not_found()
    return row[0]
