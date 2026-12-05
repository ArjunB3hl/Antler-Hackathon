"""Waitlist routes (authenticated; no request body, anything sent is ignored):

    POST   /api/events/{eventId}/ticket-types/{ttId}/waitlist      -> 201 {"position": n}
    DELETE /api/events/{eventId}/ticket-types/{ttId}/waitlist      -> 204
    GET    /api/events/{eventId}/ticket-types/{ttId}/waitlist/me   -> 200 {"position": n}

An event that is not published (draft, cancelled, unknown) or a ticket type that is not one
of its types is 404 on all three. Join, in one transaction: event FOR SHARE (so a join
cannot slip in after an event cancel cleared the list), ticket type FOR NO KEY UPDATE (so
"remaining is 0" and the insert cannot race a release and its promotion), then 409
`sales_closed` (event started, clock read after the locks), 409 `not_sold_out`, 409
`already_on_waitlist`. Overdue holds on the type are expired first, so an expired hold never
makes a type look sold out. Leave runs under the same two locks.
"""

from __future__ import annotations

import inspect
import uuid

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.auth import authenticate
from app.errors import ApiError
from app.orgs import not_found
from app.routes.orders import expire_overdue_holds
from app.txretry import with_deadlock_retry
from app.validation import is_well_formed_id
from app.waitlist import JOIN, LEAVE, position_of

_PUBLISHED_TYPE = """
SELECT 1 FROM ticket_types t JOIN events e ON e.id = t.event_id
WHERE t.id = %s AND e.id = %s AND e.status = 'published'
"""
_LOCK_EVENT = "SELECT starts_at FROM events WHERE id = %s AND status = 'published' FOR SHARE"
_LOCK_TYPE = """
SELECT quantity - sold - held FROM ticket_types
WHERE id = %s AND event_id = %s
FOR NO KEY UPDATE
"""


def _ids(request: Request) -> tuple[str, str]:
    event_id = request.path_params["event_id"]
    tt_id = request.path_params["tt_id"]
    if not (is_well_formed_id(event_id) and is_well_formed_id(tt_id)):
        raise not_found()
    return event_id, tt_id


async def _require_published_type(pool, event_id: str, tt_id: str) -> None:
    async with pool.connection() as conn:
        cur = await conn.execute(_PUBLISHED_TYPE, (tt_id, event_id))
        if await cur.fetchone() is None:
            raise not_found()


async def _lock_event_and_type(conn, event_id: str, tt_id: str):
    cur = await conn.execute(_LOCK_EVENT, (event_id,))
    event = await cur.fetchone()
    if event is None:
        raise not_found()
    cur = await conn.execute(_LOCK_TYPE, (tt_id, event_id))
    tt = await cur.fetchone()
    if tt is None:
        raise not_found()
    return event[0], tt[0]


# The orders area is changing this helper to (pool, event_id, ticket_type_ids) (one event per
# expiry transaction). Call it by keyword with whichever parameters the merged version has,
# so the merge of either side keeps joins working.
_EXPIRY_TAKES_EVENT = "event_id" in inspect.signature(expire_overdue_holds).parameters


async def _expire_overdue(pool, event_id: str, tt_id: str) -> None:
    if _EXPIRY_TAKES_EVENT:
        await expire_overdue_holds(pool, event_id=event_id, ticket_type_ids=[tt_id])
    else:
        await expire_overdue_holds(pool, ticket_type_ids=[tt_id])


async def join_waitlist(request: Request) -> JSONResponse:
    user = await authenticate(request)
    event_id, tt_id = _ids(request)
    pool = request.app.state.pool
    await _require_published_type(pool, event_id, tt_id)
    await _expire_overdue(pool, event_id, tt_id)

    async def work(conn) -> int:
        async with conn.transaction():
            starts_at, remaining = await _lock_event_and_type(conn, event_id, tt_id)
            cur = await conn.execute("SELECT clock_timestamp()")
            (now,) = await cur.fetchone()
            if now >= starts_at:
                raise ApiError(409, "sales_closed", "The event has started")
            if remaining > 0:
                raise ApiError(409, "not_sold_out", "This ticket type is not sold out")
            cur = await conn.execute(JOIN, (str(uuid.uuid4()), tt_id, user["id"]))
            if await cur.fetchone() is None:
                raise ApiError(409, "already_on_waitlist", "You are already on this waitlist")
            return await position_of(conn, tt_id, user["id"])

    position = await with_deadlock_retry(pool, work)
    return JSONResponse({"position": position}, status_code=201)


async def leave_waitlist(request: Request) -> Response:
    user = await authenticate(request)
    event_id, tt_id = _ids(request)
    pool = request.app.state.pool
    await _require_published_type(pool, event_id, tt_id)

    async def work(conn) -> None:
        async with conn.transaction():
            await _lock_event_and_type(conn, event_id, tt_id)
            cur = await conn.execute(LEAVE, (tt_id, user["id"]))
            if await cur.fetchone() is None:
                raise not_found()

    await with_deadlock_retry(pool, work)
    return Response(status_code=204)


async def my_position(request: Request) -> JSONResponse:
    user = await authenticate(request)
    event_id, tt_id = _ids(request)
    pool = request.app.state.pool
    await _require_published_type(pool, event_id, tt_id)
    async with pool.connection() as conn:
        position = await position_of(conn, tt_id, user["id"])
    if position == 0:
        raise not_found()
    return JSONResponse({"position": position})
