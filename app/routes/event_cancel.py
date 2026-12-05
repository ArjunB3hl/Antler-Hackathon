"""POST /api/orgs/{orgId}/events/{eventId}/cancel (owner only) -> 200 {"event": ...}.

Handler order (Addendum A, T4): authenticate (401) -> membership (404) -> the event belongs to
this org (404) -> the caller covers the event (else the same 404) -> owner (403; staff who
cover it) -> ONE transaction (rerun if Postgres picks it as a deadlock victim):
membership FOR SHARE, event row FOR NO KEY UPDATE with team_id read under it and the
scope re-checked (`load_scope` in this transaction), (blocks new orders, pays,
refunds and waitlist changes, which take it FOR SHARE), already cancelled -> 409
`event_cancelled`, then the cascade in app.event_cancel. Drafts and events that have already
started can be cancelled; cancelling is permanent. No request body is read.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse

from app.auth import authenticate
from app.errors import ApiError
from app.event_cancel import cancel_event_cascade
from app.orgs import ANY_ROLE, OWNER, forbidden, not_found, require_member
from app.routes.events import EVENT_COLUMNS
from app.teams import TeamScope, load_scope
from app.txretry import with_deadlock_retry
from app.validation import is_well_formed_id

_TEAM_OF_EVENT = "SELECT team_id FROM events WHERE id = %s AND org_id = %s"
_LOCK_EVENT = (
    f"SELECT {EVENT_COLUMNS}, team_id FROM events WHERE id = %s AND org_id = %s FOR NO KEY UPDATE"
)


def cancel_denial(scope: TeamScope, role: str, team_id: str | None) -> ApiError | None:
    """The ONE place event-cancel scope is decided: owner only; staff who cover the event get
    403, staff who do not get the same 404 as an unknown event (Addendum A, T5)."""
    if not scope.covers(team_id):
        return not_found()
    if role != OWNER:
        return forbidden()
    return None
_STATUS = EVENT_COLUMNS.replace(" ", "").split(",").index("status")


async def cancel_event(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    event_id = request.path_params["event_id"]
    pool = request.app.state.pool
    async with pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            role = await require_member(conn, org_id, user, ANY_ROLE)
            if not is_well_formed_id(event_id):
                raise not_found()
            cur = await conn.execute(_TEAM_OF_EVENT, (event_id, org_id))
            row = await cur.fetchone()
            if row is None:
                raise not_found()
            denial = cancel_denial(await load_scope(conn, org_id, user["id"], role), role, row[0])
    if denial is not None:
        raise denial

    async def work(conn):
        async with conn.transaction():
            role = await require_member(conn, org_id, user, ANY_ROLE, lock=True)
            cur = await conn.execute(_LOCK_EVENT, (event_id, org_id))
            locked = await cur.fetchone()
            if locked is None:
                raise not_found()
            row, team_id = locked[:-1], locked[-1]
            denial = cancel_denial(await load_scope(conn, org_id, user["id"], role), role, team_id)
            if denial is not None:
                raise denial
            if row[_STATUS] == "cancelled":
                raise ApiError(409, "event_cancelled", "The event is already cancelled")
            return await cancel_event_cascade(conn, row)

    event = await with_deadlock_retry(pool, work)
    return JSONResponse({"event": event})
