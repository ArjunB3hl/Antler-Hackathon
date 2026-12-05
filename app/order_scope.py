"""Addendum A (teams) for the order routes: the ONE place each order handler decides scope.

Words (addendum): a user covers an event if it has no team or its team is in the subtree of
any team they belong to; a user leads an event if its team is in the subtree of a team they
lead. Owners cover and lead everything; staff in no team of the org cover everything and lead
nothing. `app.teams` (identity-events) owns the tree; nothing here walks it.

- `member_covering`: a NON-buyer looking at one order (GET order, pay, cancel). Not an org
  member -> 404; does not cover the order's event -> 404, the same body as an unknown id.
  Returns the org role so the caller can apply its own 403 (pay and cancel are buyer-only).
- `ORG_ORDERS_COVERED`: SQL filter on `e.team_id` for the org order list; always staff
  visibility, even for orders the caller bought.
- `ledger_scope`: owner -> everything; staff with `is_lead` -> only entries of events they
  lead (`LEDGER_LED`); any other staff -> 403. Not a member -> 404.

Every function runs on the caller's connection, inside the snapshot or transaction that also
reads the rows it guards, so membership, team scope and data come from one instant.
"""

from __future__ import annotations

from typing import Any

from psycopg import AsyncConnection

from app.orgs import ANY_ROLE, OWNER, forbidden, not_found, require_member
from app.teams import COVERS_SQL, LEADS_SQL, TeamScope, load_scope

# `e` is the order's event; params: *scope.cover_filter() / *scope.lead_filter().
ORG_ORDERS_COVERED = COVERS_SQL.format(col="e.team_id")
LEDGER_LED = LEADS_SQL.format(col="e.team_id")


async def member_covering(
    conn: AsyncConnection, org_id: str, user: dict[str, Any], event_team_id: str | None
) -> str:
    """For a caller who is NOT the buyer: 404 unless an org member covering the event."""
    role = await require_member(conn, org_id, user, ANY_ROLE)
    scope = await load_scope(conn, org_id, user["id"], role)
    if not scope.covers(event_team_id):
        raise not_found()
    return role


async def org_list_scope(conn: AsyncConnection, org_id: str, user: dict[str, Any]) -> TeamScope:
    """Org order list: any member (else 404); the returned scope filters the rows."""
    role = await require_member(conn, org_id, user, ANY_ROLE)
    return await load_scope(conn, org_id, user["id"], role)


async def ledger_scope(conn: AsyncConnection, org_id: str, user: dict[str, Any]) -> TeamScope:
    """Ledger: 404 for a non-member, 403 for staff who lead nothing; else the scope."""
    role = await require_member(conn, org_id, user, ANY_ROLE)
    scope = await load_scope(conn, org_id, user["id"], role)
    if role != OWNER and not scope.is_lead:
        raise forbidden()
    return scope
