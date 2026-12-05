"""Who may touch an event on the staff-side door routes: the ONE place this is decided.

Check-in, the attendee list and search, the CSV export, the CSV import and the cover upload
all call `require_event_access`, before they look at anything else about the request.
Order (Addendum A, contract T4): org membership (404) -> the event exists in this org (404)
-> the caller covers the event (404, the same body as an unknown event). Owners and staff in
no team of the org cover every event; staff in at least one team cover only events with no
team or whose team is in the subtree of a team they belong to (`app.teams.load_scope`).

Every door role check is ANY_ROLE (owner or staff), so nothing here answers 403.

Reads call it inside their REPEATABLE READ snapshot, so membership, the team tree and the
rows come from one snapshot. Writes call it inside their transaction with `lock`: the
membership row is held FOR SHARE and the event row with the requested lock, `team_id` is
read under that lock and `load_scope` runs in the same transaction, so a pre-transaction
check and the in-transaction re-check judge the same rule.
"""

from __future__ import annotations

from typing import Any, Literal

from app.orgs import ANY_ROLE, not_found, require_member
from app.teams import load_scope
from app.validation import is_well_formed_id

EventLock = Literal["share", "update"]

_EVENT = "SELECT status, team_id FROM events WHERE id = %s AND org_id = %s"
_LOCKS: dict[str | None, str] = {
    None: "",
    "share": " FOR SHARE",
    "update": " FOR NO KEY UPDATE",
}


async def require_event_access(
    conn, org_id: str, event_id: str, user: dict[str, Any], *, lock: EventLock | None = None
) -> str:
    """Return the event's status, or raise 404 (not a member, unknown event, or not covered).

    With `lock` (inside a transaction): membership FOR SHARE, then the event row FOR SHARE
    ("share") or FOR NO KEY UPDATE ("update"), following the global lock order.
    """
    role = await require_member(conn, org_id, user, ANY_ROLE, lock=lock is not None)
    if not is_well_formed_id(event_id):
        raise not_found()
    cur = await conn.execute(_EVENT + _LOCKS[lock], (event_id, org_id))
    row = await cur.fetchone()
    if row is None:
        raise not_found()
    status, team_id = row
    scope = await load_scope(conn, org_id, user["id"], role)
    if not scope.covers(team_id):
        raise not_found()  # indistinguishable from an event that does not exist
    return status
