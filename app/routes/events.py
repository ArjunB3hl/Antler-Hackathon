"""Events and ticket types: org routes (members only) and public routes (no auth).

Handler order, top to bottom: authenticate (401), load the resource (404), check
permission (403), parse the body (400), detect state conflicts (409).

Concurrency: every mutation of an event or of its ticket-type definitions runs in
one transaction that first re-checks membership (row held FOR SHARE) and then
locks the event row FOR NO KEY UPDATE, then checks status, then writes. That one lock
serializes publish, edit, cancel and ticket-type changes for the event. No pooled
connection is held while a request body is being read.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from psycopg import AsyncConnection
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.auth import authenticate
from app.errors import ApiError
from app.http import StrictBody, format_timestamp, read_json_object
from app.orgs import ANY_ROLE, not_found, require_member
from app.timeutil import TimeInputError, event_instants, parse_instant
from app.validation import (
    Description,
    Label,
    LocalTime,
    MaxPerOrder,
    PriceCents,
    Quantity,
    TimeZoneName,
    is_well_formed_id,
)

# Owner and staff may create, edit and publish events and ticket types.
EDITORS = ANY_ROLE

# --- serializers ----------------------------------------------------------------

EVENT_COLUMNS = (
    "id, org_id, title, description, timezone, starts_at_local, ends_at_local, "
    "starts_at, ends_at, status, created_at, has_cover"
)
_EVENT_KEYS = tuple(c.strip() for c in EVENT_COLUMNS.split(","))

# `remaining` is computed in SQL; `sold`, `held` and `seq` never leave the database.
TICKET_TYPE_COLUMNS = (
    "id, event_id, name, price_cents, quantity, max_per_order, sales_start, sales_end, "
    "quantity - sold - held AS remaining, created_at"
)
_TICKET_TYPE_KEYS = (
    "id", "event_id", "name", "price_cents", "quantity", "max_per_order",
    "sales_start", "sales_end", "remaining", "created_at",
)


def _optional_timestamp(value: datetime | None) -> str | None:
    return format_timestamp(value) if value is not None else None


def event_json(row: tuple) -> dict[str, Any]:
    """The only serializer for events. Local times are echoed exactly as submitted."""
    e = dict(zip(_EVENT_KEYS, row))
    return {
        "id": e["id"],
        "org_id": e["org_id"],
        "title": e["title"],
        "description": e["description"],
        "timezone": e["timezone"],
        "starts_at_local": e["starts_at_local"],
        "ends_at_local": e["ends_at_local"],
        "starts_at": format_timestamp(e["starts_at"]),
        "ends_at": format_timestamp(e["ends_at"]),
        "status": e["status"],
        "cover_url": f"/api/events/{e['id']}/cover" if e["has_cover"] else None,
        "created_at": format_timestamp(e["created_at"]),
    }


def ticket_type_json(row: tuple) -> dict[str, Any]:
    """The only serializer for ticket types."""
    t = dict(zip(_TICKET_TYPE_KEYS, row))
    return {
        "id": t["id"],
        "event_id": t["event_id"],
        "name": t["name"],
        "price_cents": t["price_cents"],
        "quantity": t["quantity"],
        "max_per_order": t["max_per_order"],
        "sales_start": _optional_timestamp(t["sales_start"]),
        "sales_end": _optional_timestamp(t["sales_end"]),
        "remaining": t["remaining"],
        "created_at": format_timestamp(t["created_at"]),
    }


# --- request bodies ---------------------------------------------------------------


class CreateEventBody(StrictBody):
    title: Label
    description: Description = ""
    timezone: TimeZoneName
    starts_at_local: LocalTime
    ends_at_local: LocalTime


class CreateTicketTypeBody(StrictBody):
    name: Label
    price_cents: PriceCents
    quantity: Quantity
    max_per_order: MaxPerOrder = 10
    # Parsed by app.timeutil.parse_instant in the handler: Z or an explicit offset required.
    sales_start: str | None = None
    sales_end: str | None = None


def _invalid(message: str) -> ApiError:
    return ApiError(400, "validation_error", message)


def _time_error(exc: TimeInputError) -> ApiError:
    return ApiError(400, exc.code, exc.message)


def _event_cancelled() -> ApiError:
    return ApiError(409, "event_cancelled", "The event is cancelled")


def _sales_window(body: CreateTicketTypeBody) -> tuple[datetime | None, datetime | None]:
    try:
        start = parse_instant(body.sales_start) if body.sales_start is not None else None
    except ValueError as exc:
        raise _invalid(f"Invalid request body: sales_start {exc}") from None
    try:
        end = parse_instant(body.sales_end) if body.sales_end is not None else None
    except ValueError as exc:
        raise _invalid(f"Invalid request body: sales_end {exc}") from None
    if start is not None and end is not None and end <= start:
        raise _invalid("Invalid request body: sales_end must be after sales_start")
    return start, end


# --- SQL --------------------------------------------------------------------------

_EVENT_IN_ORG = "SELECT 1 FROM events WHERE id = %s AND org_id = %s"
_LOCK_EVENT = f"SELECT {EVENT_COLUMNS} FROM events WHERE id = %s AND org_id = %s FOR NO KEY UPDATE"

_INSERT_EVENT = f"""
INSERT INTO events (id, org_id, title, description, timezone,
                    starts_at_local, ends_at_local, starts_at, ends_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
RETURNING {EVENT_COLUMNS}
"""

_INSERT_TICKET_TYPE = f"""
INSERT INTO ticket_types (id, event_id, name, price_cents, quantity, max_per_order,
                          sales_start, sales_end)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
RETURNING {TICKET_TYPE_COLUMNS}
"""

_HAS_TICKET_TYPE = "SELECT EXISTS (SELECT 1 FROM ticket_types WHERE event_id = %s)"

_PUBLISH = f"UPDATE events SET status = 'published' WHERE id = %s RETURNING {EVENT_COLUMNS}"

_PUBLIC_EVENT = f"SELECT {EVENT_COLUMNS} FROM events WHERE id = %s AND status = 'published'"

_TICKET_TYPES_OF_EVENT = (
    f"SELECT {TICKET_TYPE_COLUMNS} FROM ticket_types WHERE event_id = %s ORDER BY seq"
)


async def _require_event_in_org(conn: AsyncConnection, event_id: str, org_id: str) -> None:
    """404 unless the event exists AND belongs to this org (another org's event is a 404)."""
    if not is_well_formed_id(event_id):
        raise not_found()
    cur = await conn.execute(_EVENT_IN_ORG, (event_id, org_id))
    if await cur.fetchone() is None:
        raise not_found()


async def _lock_event(conn: AsyncConnection, event_id: str, org_id: str) -> tuple:
    """Inside a transaction: lock the event row FOR NO KEY UPDATE and return it, or raise 404.

    NO KEY UPDATE, not UPDATE: inserts that reference the event (orders, tickets) take
    FOR KEY SHARE on it, which UPDATE would block; it still conflicts with the FOR SHARE
    that order creation takes, so orders and event changes serialize.
    """
    if not is_well_formed_id(event_id):
        raise not_found()
    cur = await conn.execute(_LOCK_EVENT, (event_id, org_id))
    row = await cur.fetchone()
    if row is None:
        raise not_found()
    return row


def _status(event_row: tuple) -> str:
    return event_row[_EVENT_KEYS.index("status")]


# --- org routes ---------------------------------------------------------------------


async def create_event(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    async with request.app.state.pool.connection() as conn:
        await require_member(conn, org_id, user, EDITORS)

    body = await read_json_object(request, CreateEventBody)
    try:
        starts_at, ends_at = event_instants(body.timezone, body.starts_at_local, body.ends_at_local)
    except TimeInputError as exc:
        raise _time_error(exc) from None

    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            await require_member(conn, org_id, user, EDITORS, lock=True)
            cur = await conn.execute(
                _INSERT_EVENT,
                (
                    str(uuid.uuid4()), org_id, body.title, body.description, body.timezone,
                    body.starts_at_local, body.ends_at_local, starts_at, ends_at,
                ),
            )
            row = await cur.fetchone()
    return JSONResponse({"event": event_json(row)}, status_code=201)


async def create_ticket_type(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    event_id = request.path_params["event_id"]
    async with request.app.state.pool.connection() as conn:
        await require_member(conn, org_id, user, EDITORS)
        await _require_event_in_org(conn, event_id, org_id)

    body = await read_json_object(request, CreateTicketTypeBody)
    sales_start, sales_end = _sales_window(body)

    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            await require_member(conn, org_id, user, EDITORS, lock=True)
            event = await _lock_event(conn, event_id, org_id)
            if _status(event) == "cancelled":
                raise _event_cancelled()
            cur = await conn.execute(
                _INSERT_TICKET_TYPE,
                (
                    str(uuid.uuid4()), event_id, body.name, body.price_cents, body.quantity,
                    body.max_per_order, sales_start, sales_end,
                ),
            )
            row = await cur.fetchone()
    return JSONResponse({"ticket_type": ticket_type_json(row)}, status_code=201)


async def publish_event(request: Request) -> JSONResponse:
    # No request body: anything sent is ignored, never parsed.
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    event_id = request.path_params["event_id"]
    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            await require_member(conn, org_id, user, EDITORS, lock=True)
            event = await _lock_event(conn, event_id, org_id)
            status = _status(event)
            if status == "cancelled":
                raise _event_cancelled()
            if status == "published":
                return JSONResponse({"event": event_json(event)})  # unchanged
            cur = await conn.execute(_HAS_TICKET_TYPE, (event_id,))
            if not (await cur.fetchone())[0]:
                raise ApiError(409, "no_ticket_types", "Add a ticket type before publishing")
            cur = await conn.execute(_PUBLISH, (event_id,))
            row = await cur.fetchone()
    return JSONResponse({"event": event_json(row)})


# --- public routes (no authentication; any Authorization header is ignored) ----------


async def public_event(request: Request) -> JSONResponse:
    event_id = request.path_params["event_id"]
    if not is_well_formed_id(event_id):
        raise not_found()
    async with request.app.state.pool.connection() as conn:
        # One snapshot for the event and its ticket types.
        async with conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cur = await conn.execute(_PUBLIC_EVENT, (event_id,))
            event = await cur.fetchone()
            if event is None:
                raise not_found()  # unknown, draft and cancelled look the same
            cur = await conn.execute(_TICKET_TYPES_OF_EVENT, (event_id,))
            ticket_types = await cur.fetchall()
    return JSONResponse(
        {"event": event_json(event), "ticket_types": [ticket_type_json(t) for t in ticket_types]}
    )
