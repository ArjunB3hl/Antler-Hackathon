"""Ticket holder routes (Addendum B, section 4).

GET  /api/tickets/{ticketId}            current holder only -> 200 {ticket} (with its code)
POST /api/tickets/{ticketId}/transfer   current holder only; body `to_email` -> 200 {ticket}
                                         (without code: the caller is no longer the holder)

The current holder is the authenticated user whose email key (app.identity.email_key, the
same case-insensitive key every ticket stores in `holder_email_key`) equals the ticket's.
Anyone else gets 404 on both routes, the buyer once the ticket is passed on and org
owners and staff included; a malformed id is 404 too. A recipient with no account becomes
the holder the moment they register with that email.

Transfer order: 401 -> holder (404, before the body is examined) -> body shape (400) ->
one transaction, contract B6: event row FOR SHARE -> ticket row FOR NO KEY UPDATE -> holder
re-read under the lock (404) -> `to_email` invalid or the holder's own (by email key) (400)
-> void 409 ticket_void / checked in 409 ticket_checked_in -> event not published or started
409 transfer_closed -> transfer_count already 3 409 transfer_limit_reached -> one UPDATE:
holder email and key, a new code, transfer_count + 1, holder_name '' (the new holder's name
is unknown); id, order, seat and money columns untouched. The `ticket.transferred` webhook
is recorded in the same transaction. Check-in and refund lock the same ticket row after the
same event row, so of any two racing actions exactly one wins and the other sees its result
(the old code is unknown to check-in at once; a void ticket is ticket_void here; a second
transfer finds its caller no longer the holder -> 404). Codes are never logged.
"""

from __future__ import annotations

import secrets

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.auth import authenticate
from app.errors import ApiError
from app.http import StrictBody, read_json_object
from app.identity import email_key
from app.orders import TICKET_COLUMNS, ticket_json
from app.orgs import not_found
from app.routes.auth import _check_email
from app.txretry import with_deadlock_retry
from app.validation import is_well_formed_id
from app.webhooks.events import TICKET_TRANSFERRED, record_event

MAX_TRANSFERS = 3


class TransferBody(StrictBody):
    to_email: str


_HOLDER_TICKET = f"SELECT {TICKET_COLUMNS} FROM tickets WHERE id = %s AND holder_email_key = %s"
_TICKET_EVENT = "SELECT event_id FROM tickets WHERE id = %s AND holder_email_key = %s"
_EVENT_FOR_SHARE = (
    "SELECT org_id, status, starts_at <= clock_timestamp() FROM events WHERE id = %s FOR SHARE"
)
_LOCK_TICKET = """
SELECT holder_email, holder_email_key, status, transfer_count FROM tickets
WHERE id = %s AND event_id = %s
FOR NO KEY UPDATE
"""
_TRANSFER = f"""
UPDATE tickets
SET holder_email = %s, holder_email_key = %s, holder_name = '', code = %s,
    transfer_count = transfer_count + 1
WHERE id = %s AND status = 'valid' AND transfer_count < {MAX_TRANSFERS}
RETURNING {TICKET_COLUMNS}
"""


def _ticket_id(request: Request) -> str:
    ticket_id = request.path_params["ticket_id"]
    if not is_well_formed_id(ticket_id):
        raise not_found()
    return ticket_id


async def get_ticket(request: Request) -> JSONResponse:
    user = await authenticate(request)
    ticket_id = _ticket_id(request)
    async with request.app.state.pool.connection() as conn:
        cur = await conn.execute(_HOLDER_TICKET, (ticket_id, email_key(user["email"])))
        row = await cur.fetchone()
    if row is None:
        raise not_found()
    return JSONResponse({"ticket": ticket_json(row, include_code=True)})


async def transfer_ticket(request: Request) -> JSONResponse:
    user = await authenticate(request)
    ticket_id = _ticket_id(request)
    caller_key = email_key(user["email"])
    async with request.app.state.pool.connection() as conn:
        cur = await conn.execute(_TICKET_EVENT, (ticket_id, caller_key))
        found = await cur.fetchone()
    if found is None:
        raise not_found()  # not the holder: before anything about the body
    (event_id,) = found
    body = await read_json_object(request, TransferBody)
    to_email = body.to_email

    async def work(conn) -> dict:
        async with conn.transaction():
            cur = await conn.execute(_EVENT_FOR_SHARE, (event_id,))
            event = await cur.fetchone()
            if event is None:
                raise not_found()
            org_id, event_status, started = event
            cur = await conn.execute(_LOCK_TICKET, (ticket_id, event_id))
            locked = await cur.fetchone()
            if locked is None:
                raise not_found()
            from_email, holder_key, status, transfer_count = locked
            if holder_key != caller_key:
                raise not_found()  # passed on meanwhile: the caller is no longer the holder
            try:
                _check_email(to_email)
            except ValueError as exc:
                raise ApiError(400, "validation_error", f"Invalid request body: to_email {exc}")
            to_key = email_key(to_email)
            if to_key == holder_key:
                raise ApiError(400, "validation_error",
                               "Invalid request body: to_email is the current holder's email")
            if status == "void":
                raise ApiError(409, "ticket_void", "This ticket is void")
            if status == "checked_in":
                raise ApiError(409, "ticket_checked_in", "This ticket is already checked in")
            if event_status != "published" or started:
                raise ApiError(409, "transfer_closed", "Transfers are closed for this event")
            if transfer_count >= MAX_TRANSFERS:
                raise ApiError(409, "transfer_limit_reached",
                               "This ticket has been transferred the maximum number of times")
            cur = await conn.execute(
                _TRANSFER, (to_email, to_key, secrets.token_urlsafe(24), ticket_id)
            )
            row = await cur.fetchone()
            if row is None:  # cannot happen while the row lock is held; never a 200
                raise not_found()
            ticket = ticket_json(row, include_code=False)
            await record_event(
                conn, org_id=org_id, event_type=TICKET_TRANSFERRED,
                data={"ticket": ticket, "from_email": from_email, "to_email": to_email},
                ticketing_event_id=event_id,
            )
            return ticket

    ticket = await with_deadlock_retry(request.app.state.pool, work)
    return JSONResponse({"ticket": ticket})


TICKET_ROUTES = [
    Route("/tickets/{ticket_id}", get_ticket, methods=["GET"]),
    Route("/tickets/{ticket_id}/transfer", transfer_ticket, methods=["POST"]),
]
