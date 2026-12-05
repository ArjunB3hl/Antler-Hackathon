"""POST /api/orgs/{orgId}/events/{eventId}/cancel (owner only) -> 200 {"event": ...}.

Handler order: authenticate (401) -> membership (404) -> the event belongs to this org (404)
-> owner (403) -> ONE transaction (rerun if Postgres picks it as a deadlock victim):
membership re-checked FOR SHARE, event row FOR NO KEY UPDATE (blocks new orders, pays,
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
from app.orgs import ANY_ROLE, OWNER, OWNER_ONLY, forbidden, not_found, require_member
from app.routes.events import EVENT_COLUMNS
from app.txretry import with_deadlock_retry
from app.validation import is_well_formed_id

_EVENT_IN_ORG = "SELECT 1 FROM events WHERE id = %s AND org_id = %s"
_LOCK_EVENT = f"SELECT {EVENT_COLUMNS} FROM events WHERE id = %s AND org_id = %s FOR NO KEY UPDATE"
_STATUS = EVENT_COLUMNS.replace(" ", "").split(",").index("status")


async def cancel_event(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    event_id = request.path_params["event_id"]
    pool = request.app.state.pool
    async with pool.connection() as conn:
        role = await require_member(conn, org_id, user, ANY_ROLE)
        if not is_well_formed_id(event_id):
            raise not_found()
        cur = await conn.execute(_EVENT_IN_ORG, (event_id, org_id))
        if await cur.fetchone() is None:
            raise not_found()
    if role != OWNER:
        raise forbidden()

    async def work(conn):
        async with conn.transaction():
            await require_member(conn, org_id, user, OWNER_ONLY, lock=True)
            cur = await conn.execute(_LOCK_EVENT, (event_id, org_id))
            row = await cur.fetchone()
            if row is None:
                raise not_found()
            if row[_STATUS] == "cancelled":
                raise ApiError(409, "event_cancelled", "The event is already cancelled")
            return await cancel_event_cascade(conn, row)

    event = await with_deadlock_retry(pool, work)
    return JSONResponse({"event": event})
