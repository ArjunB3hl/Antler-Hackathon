"""Attendees of an event (owner, staff).

GET  /api/orgs/{orgId}/events/{eventId}/attendees         paginated tickets, `?q=` search
GET  /api/orgs/{orgId}/events/{eventId}/attendees.csv     every ticket, spreadsheet-safe CSV
POST /api/orgs/{orgId}/events/{eventId}/attendees/import  multipart `file` -> {imported, errors}

List: membership, event and page read in one REPEATABLE READ, READ ONLY snapshot;
one indexed query per page on tickets (event_id, seq), oldest first, through
the shared pagination contract (app.pagination; the cursor scope binds event and `q`). Items are
the ticket objects (app.orders.ticket_json) without `code`. `q` matches a
case-insensitive substring of holder name or email; `%`, `_` and `\\` are escaped so
they match literally, and the pattern is a bound parameter.

Import, one transaction (retried as a whole on a deadlock):
  membership FOR SHARE -> event row FOR SHARE (cancelled -> 409) -> ticket types of the
  event resolved by name -> the needed ticket-type rows FOR NO KEY UPDATE in ascending
  id -> every `remaining` checked (any short -> 409 sold_out, nothing written) ->
  `sold = sold + n` per type -> one complimentary ticket per valid row (order_id NULL,
  price 0, no ledger entry, fresh code).
Before that transaction, the overdue holds on the ticket types the upload names are drained
with the same pre-step order creation uses (app.routes.orders.expire_overdue_holds:
blocking locks, batches until none is left), so an overdue hold, however many there are
and even while another transaction holds one, never causes a false sold_out. Only the
background sweep skips locked rows.
"""

from __future__ import annotations

import secrets
import uuid
from collections import Counter

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.auth import authenticate
from app.csvio import MAX_IMPORT_BYTES, export_csv, parse_import
from app.errors import ApiError
from app.http import format_timestamp
from app.identity import email_key
from app.orders import TICKET_COLUMNS, ticket_json
from app.orgs import ANY_ROLE, not_found, require_member
from app.pagination import finish_page, read_page
from app.routes.orders import expire_overdue_holds
from app.txretry import with_deadlock_retry
from app.uploads import drain_unread_body, read_upload
from app.validation import has_control, is_well_formed_id


ATTENDEE_VIEWERS = ANY_ROLE
MAX_QUERY_LENGTH = 200

# --- serializer ----------------------------------------------------------------------


def attendee_json(row: tuple) -> dict:
    """A ticket as the attendee list shows it: the ticket object without its code."""
    ticket = ticket_json(row)
    del ticket["code"]
    return ticket


# --- SQL -----------------------------------------------------------------------------

_EVENT_IN_ORG = "SELECT 1 FROM events WHERE id = %s AND org_id = %s"

# Index use: `event_id = (SELECT %s::text)` hides the value from the planner's statistics,
# so it always takes tickets (event_id, seq) instead of walking the global seq index and
# filtering other events' rows. EXPLAIN ANALYZE on 10,000 + 20,000 tickets: a list page
# is an Index Scan on tickets_event_seq_idx (0.4 ms, was 13 ms on tickets_seq_key); the
# search and the export read only this event's rows (Bitmap Index Scan on the same index).
_PAGE = f"""
SELECT {TICKET_COLUMNS}, seq FROM tickets
WHERE event_id = (SELECT %s::text) AND seq > %s
ORDER BY event_id, seq
LIMIT %s
"""

_PAGE_SEARCH = f"""
SELECT {TICKET_COLUMNS}, seq FROM tickets
WHERE event_id = (SELECT %s::text) AND seq > %s
  AND (holder_name ILIKE %s ESCAPE '\\' OR holder_email ILIKE %s ESCAPE '\\')
ORDER BY event_id, seq
LIMIT %s
"""

_EXPORT = """
SELECT t.id, t.holder_email, t.holder_name, tt.name, t.status, t.checked_in_at
FROM tickets t
JOIN ticket_types tt ON tt.id = t.ticket_type_id AND tt.event_id = t.event_id
WHERE t.event_id = (SELECT %s::text)
ORDER BY t.event_id, t.seq
"""

_EVENT_STATUS_FOR_SHARE = "SELECT status FROM events WHERE id = %s AND org_id = %s FOR SHARE"
_TICKET_TYPE_NAMES = "SELECT id, name FROM ticket_types WHERE event_id = %s"
_LOCK_TICKET_TYPES = """
SELECT id, quantity - sold - held FROM ticket_types
WHERE id = ANY(%s) AND event_id = %s
ORDER BY id
FOR NO KEY UPDATE
"""
_ADD_SOLD = "UPDATE ticket_types SET sold = sold + %s WHERE id = %s"
_INSERT_TICKET = """
INSERT INTO tickets (id, order_id, event_id, ticket_type_id, holder_email, holder_email_key,
                     holder_name, code, price_cents)
VALUES (%s, NULL, %s, %s, %s, %s, %s, %s, 0)
"""


# --- shared checks ---------------------------------------------------------------------


async def _member_and_event(request: Request, *, drain: bool = False) -> tuple[dict, str, str]:
    """401 / 404 for the caller and the event. With drain=True an unread body is dropped first."""
    org_id = request.path_params["org_id"]
    event_id = request.path_params["event_id"]
    try:
        user = await authenticate(request)
        async with request.app.state.pool.connection() as conn:
            await require_member(conn, org_id, user, ATTENDEE_VIEWERS)
            if not is_well_formed_id(event_id):
                raise not_found()
            cur = await conn.execute(_EVENT_IN_ORG, (event_id, org_id))
            if await cur.fetchone() is None:
                raise not_found()
    except ApiError:
        if drain:
            await drain_unread_body(request)
        raise
    return user, org_id, event_id


def like_pattern(q: str) -> str:
    """`%q%` with the LIKE metacharacters of q escaped (escape character: backslash)."""
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


# --- list ----------------------------------------------------------------------------


async def _require_event_in_org(conn, org_id: str, event_id: str) -> None:
    if not is_well_formed_id(event_id):
        raise not_found()
    cur = await conn.execute(_EVENT_IN_ORG, (event_id, org_id))
    if await cur.fetchone() is None:
        raise not_found()


async def list_attendees(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    event_id = request.path_params["event_id"]
    q = request.query_params.get("q", "")
    # The filter is part of the scope: a cursor from one `q` is refused on another.
    scope = f"event-attendees:{event_id}:{q}"
    async with request.app.state.pool.connection() as conn:
        # Membership, event and tickets from ONE snapshot (EVENT-LIST-AUTH): a member
        # removed before this snapshot gets 404, never rows created after the removal.
        async with conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            await require_member(conn, org_id, user, ATTENDEE_VIEWERS)
            await _require_event_in_org(conn, org_id, event_id)
            # 400s only after the 404 checks.
            if len(q) > MAX_QUERY_LENGTH or has_control(q):
                raise ApiError(400, "validation_error", f"q must be at most {MAX_QUERY_LENGTH} "
                               "characters with no control characters")
            page = read_page(request, scope)
            if q:
                pattern = like_pattern(q)
                cur = await conn.execute(
                    _PAGE_SEARCH, (event_id, page.after, pattern, pattern, page.limit + 1)
                )
            else:
                cur = await conn.execute(_PAGE, (event_id, page.after, page.limit + 1))
            rows = await cur.fetchall()
    return JSONResponse(
        finish_page(request, scope, page, rows, lambda r: r[-1], lambda r: attendee_json(r[:-1]))
    )


# --- export --------------------------------------------------------------------------


async def export_attendees(request: Request) -> Response:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    event_id = request.path_params["event_id"]
    async with request.app.state.pool.connection() as conn:
        # One snapshot for membership, event and every row (EVENT-LIST-AUTH). The rows are
        # read in full inside it, then the snapshot closes before anything is sent, so a
        # slow client never holds a transaction open.
        async with conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            await require_member(conn, org_id, user, ATTENDEE_VIEWERS)
            await _require_event_in_org(conn, org_id, event_id)
            cur = await conn.execute(_EXPORT, (event_id,))
            rows = await cur.fetchall()
    text = export_csv(
        (
            ticket_id, email, name, ticket_type, status,
            format_timestamp(checked_in_at) if checked_in_at is not None else "",
        )
        for ticket_id, email, name, ticket_type, status, checked_in_at in rows
    )
    return Response(
        text.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="attendees.csv"'},
    )


# --- import --------------------------------------------------------------------------


async def _ticket_type_ids_by_name(conn, event_id: str) -> dict[str, list[str]]:
    cur = await conn.execute(_TICKET_TYPE_NAMES, (event_id,))
    ids_by_name: dict[str, list[str]] = {}
    for type_id, name in await cur.fetchall():
        ids_by_name.setdefault(name, []).append(type_id)
    return ids_by_name


async def import_attendees(request: Request) -> JSONResponse:
    user, org_id, event_id = await _member_and_event(request, drain=True)
    data = await read_upload(request, MAX_IMPORT_BYTES)
    parsed = parse_import(data)
    pool = request.app.state.pool

    # The ticket types this upload would consume (unique name matches only), then their
    # overdue holds drained exactly as create-order does, before the import transaction.
    async with pool.connection() as conn:
        ids_by_name = await _ticket_type_ids_by_name(conn, event_id)
    needed_ids = sorted({
        ids_by_name[row.ticket_type][0]
        for row in parsed.rows
        if len(ids_by_name.get(row.ticket_type, ())) == 1
    })
    if needed_ids:
        await expire_overdue_holds(pool, event_id, needed_ids)

    async def work(conn) -> dict:
        async with conn.transaction():
            await require_member(conn, org_id, user, ATTENDEE_VIEWERS, lock=True)
            cur = await conn.execute(_EVENT_STATUS_FOR_SHARE, (event_id, org_id))
            event = await cur.fetchone()
            if event is None:
                raise not_found()
            if event[0] == "cancelled":
                raise ApiError(409, "event_cancelled", "The event is cancelled")

            ids_by_name = await _ticket_type_ids_by_name(conn, event_id)

            errors = list(parsed.errors)
            accepted: list[tuple[str, object]] = []  # (ticket_type_id, row)
            for row in parsed.rows:
                matches = ids_by_name.get(row.ticket_type, [])
                if not matches:
                    errors.append({"row": row.number, "reason": "ticket_type is not a ticket type of this event"})
                elif len(matches) > 1:
                    errors.append({"row": row.number, "reason": "ticket_type matches more than one ticket type"})
                else:
                    accepted.append((matches[0], row))
            errors.sort(key=lambda e: e["row"])

            needed = Counter(type_id for type_id, _ in accepted)
            if needed:
                cur = await conn.execute(_LOCK_TICKET_TYPES, (sorted(needed), event_id))
                remaining = dict(await cur.fetchall())
                if any(remaining.get(type_id, 0) < units for type_id, units in needed.items()):
                    raise ApiError(409, "sold_out", "Not enough tickets remain for this import")
                for type_id in sorted(needed):
                    await conn.execute(_ADD_SOLD, (needed[type_id], type_id))
                async with conn.cursor() as cur:
                    await cur.executemany(
                        _INSERT_TICKET,
                        [
                            (
                                str(uuid.uuid4()), event_id, type_id, row.email,
                                email_key(row.email), row.name, secrets.token_urlsafe(24),
                            )
                            for type_id, row in accepted
                        ],
                    )
            return {"imported": len(accepted), "errors": errors}

    return JSONResponse(await with_deadlock_retry(pool, work))
