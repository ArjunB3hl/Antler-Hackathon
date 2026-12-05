"""POST /api/orgs/{orgId}/events/{eventId}/check-in (owner, staff; body `code`) -> 200 {ticket}.

Order: authenticate (401); membership, event-in-org and team coverage (404, from
app.door_access, before the body is read, so a hidden event is a 404 even with a valid
code); body (400); then one transaction, following the global lock order (membership ->
event -> ticket): membership re-checked FOR SHARE; event row FOR SHARE with its status
and team read and coverage re-judged under that lock (a
concurrent cancellation takes this row FOR NO KEY UPDATE, so it is ordered wholly
before or after us and nothing of ours lands after it); the ticket row found through
the unique index on `code` (scoped to this event) and locked FOR NO KEY UPDATE; its
status re-read from the locked row and judged in the spec's order: no row -> 404,
`void` -> 409 ticket_void, `checked_in` -> 409 already_checked_in, still `valid` on a
cancelled event -> 409 event_cancelled (a fallback: the cancel cascade voids every
ticket), otherwise check in; then the write `WHERE id = %s AND status = 'valid'`. A refund locks the same
row the same way, so a check-in racing a refund has exactly one winner and a void
ticket is never checked in. Twenty scanners with one code queue on the row lock;
the first checks in and the rest re-read `checked_in`. Codes are compared only by
the database index, never in Python, and never logged or put in an error message.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse

from app.auth import authenticate
from app.door_access import require_event_access
from app.errors import ApiError
from app.http import StrictBody, read_json_object
from app.orders import TICKET_COLUMNS, ticket_json
from app.orgs import not_found
from app.txretry import with_deadlock_retry
from app.validation import has_control
from app.webhooks.events import record_event

MAX_CODE_LENGTH = 256


class CheckInBody(StrictBody):
    code: str


_LOCK_TICKET = (
    "SELECT id, status FROM tickets WHERE code = %s AND event_id = %s FOR NO KEY UPDATE"
)
_CHECK_IN = f"""
UPDATE tickets SET status = 'checked_in', checked_in_at = clock_timestamp()
WHERE id = %s AND status = 'valid'
RETURNING {TICKET_COLUMNS}
"""


def _already_checked_in() -> ApiError:
    return ApiError(409, "already_checked_in", "This ticket is already checked in")


def webhook_ticket(ticket: dict) -> dict:
    """The ticket as webhooks carry it: the API object without its code."""
    return {key: value for key, value in ticket.items() if key != "code"}


async def check_in(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    event_id = request.path_params["event_id"]
    async with request.app.state.pool.connection() as conn:
        await require_event_access(conn, org_id, event_id, user)  # 404 incl. teams, before the body

    body = await read_json_object(request, CheckInBody)
    code = body.code
    if not 1 <= len(code) <= MAX_CODE_LENGTH or has_control(code):
        raise ApiError(400, "validation_error", "Invalid request body: code is invalid")

    async def work(conn) -> dict:
        async with conn.transaction():
            # Membership FOR SHARE, event row FOR SHARE, team coverage re-judged under them.
            event_status = await require_event_access(conn, org_id, event_id, user, lock="share")
            cur = await conn.execute(_LOCK_TICKET, (code, event_id))
            locked = await cur.fetchone()
            if locked is None:
                raise not_found()  # unknown code, or a ticket of another event
            ticket_id, status = locked
            if status == "checked_in":
                raise _already_checked_in()
            if status == "void":
                raise ApiError(409, "ticket_void", "This ticket is void")
            if event_status == "cancelled":
                # Judged under the event lock (CANCEL-LOCK). The cancel cascade voids every
                # ticket, so a still-valid ticket here is a fallback that is never checked in.
                raise ApiError(409, "event_cancelled", "The event is cancelled")
            cur = await conn.execute(_CHECK_IN, (ticket_id,))
            row = await cur.fetchone()
            if row is None:  # cannot happen while the row lock is held; never a 200
                raise _already_checked_in()
            ticket = ticket_json(row)
            # Committed exactly with the check-in. record_event strips `code` keys too.
            await record_event(
                conn, org_id=org_id, event_type="ticket.checked_in",
                data={"ticket": webhook_ticket(ticket)}, ticketing_event_id=event_id,
            )
            return ticket

    ticket = await with_deadlock_retry(request.app.state.pool, work)
    return JSONResponse({"ticket": ticket})
