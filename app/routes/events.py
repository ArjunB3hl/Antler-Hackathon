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
from psycopg.errors import ForeignKeyViolation
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.auth import authenticate
from app.errors import ApiError
from app.http import StrictBody, format_timestamp, read_json_dict, read_json_object, validate_json_object
from app.org_reads import member_snapshot
from app.orgs import ANY_ROLE, forbidden, not_found, require_member
from app.pagination import finish_page, read_page
from app.routes.orders import expire_overdue_holds
from app.teams import COVERS_SQL, TeamScope, load_scope, require_team_in_org
from app.txretry import with_deadlock_retry
from app.timeutil import TimeInputError, event_instants, parse_instant
from app.validation import (
    Description,
    Label,
    LocalTime,
    MaxPerOrder,
    FeeCents,
    PriceCents,
    SeatLabel,
    seat_label_key,
    Quantity,
    TaxRateBps,
    TimeZoneName,
    is_well_formed_id,
)

# Owner and staff may create, edit and publish events and ticket types.
EDITORS = ANY_ROLE

# --- serializers ----------------------------------------------------------------

EVENT_COLUMNS = (
    "id, org_id, title, description, timezone, starts_at_local, ends_at_local, "
    "starts_at, ends_at, status, created_at, has_cover, team_id, tax_rate_bps"
)
_EVENT_KEYS = tuple(c.strip() for c in EVENT_COLUMNS.split(","))

# `remaining` is computed in SQL; `sold`, `held` and `seq` never leave the database.
TICKET_TYPE_COLUMNS = (
    "id, event_id, name, price_cents, quantity, max_per_order, sales_start, sales_end, "
    "quantity - sold - held AS remaining, created_at, fee_cents, seated"
)
_TICKET_TYPE_KEYS = (
    "id", "event_id", "name", "price_cents", "quantity", "max_per_order",
    "sales_start", "sales_end", "remaining", "created_at", "fee_cents", "seated",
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
        "team_id": e["team_id"],
        "tax_rate_bps": e["tax_rate_bps"],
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
        "fee_cents": t["fee_cents"],
        "seated": t["seated"],
        "created_at": format_timestamp(t["created_at"]),
    }


# --- request bodies ---------------------------------------------------------------


class CreateEventBody(StrictBody):
    title: Label
    description: Description = ""
    timezone: TimeZoneName
    starts_at_local: LocalTime
    ends_at_local: LocalTime
    # Addendum A: optional; null or omitted means "no team". Checked in the handler.
    team_id: str | None = None
    tax_rate_bps: TaxRateBps = 0  # Addendum B


class CreateTicketTypeBody(StrictBody):
    name: Label
    price_cents: PriceCents
    # Exactly one of `quantity` and `seats` (Addendum B), checked in _inventory_of. A default of
    # None is never validated, so an explicit JSON null still fails the strict type: 400.
    quantity: Quantity = None  # type: ignore[assignment]
    seats: list[SeatLabel] = None  # type: ignore[assignment]
    max_per_order: MaxPerOrder = 10
    fee_cents: FeeCents = 0  # Addendum B
    # Parsed by app.timeutil.parse_instant in the handler: Z or an explicit offset required.
    sales_start: str | None = None
    sales_end: str | None = None


def _invalid(message: str) -> ApiError:
    return ApiError(400, "validation_error", message)


def _time_error(exc: TimeInputError) -> ApiError:
    return ApiError(400, exc.code, exc.message)


def _event_cancelled() -> ApiError:
    return ApiError(409, "event_cancelled", "The event is cancelled")


MAX_SEATS = 5_000


def _inventory_of(body: CreateTicketTypeBody) -> tuple[int, list[str] | None]:
    """(quantity, seat labels or None). Addendum B: a seated type is created with `seats`
    (1 to 5,000 labels, unique ignoring case) instead of `quantity`; both or neither is 400."""
    sent = body.model_fields_set
    if ("quantity" in sent) == ("seats" in sent):
        raise _invalid("Invalid request body: send exactly one of quantity and seats")
    if "quantity" in sent:
        return body.quantity, None
    labels = body.seats
    if not 1 <= len(labels) <= MAX_SEATS:
        raise _invalid(f"Invalid request body: seats must list 1 to {MAX_SEATS:,} labels")
    if len({seat_label_key(label) for label in labels}) != len(labels):
        raise _invalid("Invalid request body: seat labels must be unique, ignoring case")
    return len(labels), labels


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
                    starts_at_local, ends_at_local, starts_at, ends_at, team_id, tax_rate_bps)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
RETURNING {EVENT_COLUMNS}
"""

_INSERT_TICKET_TYPE = f"""
INSERT INTO ticket_types (id, event_id, name, price_cents, quantity, max_per_order,
                          sales_start, sales_end, fee_cents, seated)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
RETURNING {TICKET_TYPE_COLUMNS}
"""

# One statement for up to 5,000 seats. Rows are produced in list order, so the identity `seq`
# (the seat-map order) follows the order the labels were sent. The match key is computed in
# Python (app.validation.seat_label_key), never with SQL lower().
_INSERT_SEATS = """
INSERT INTO seats (id, ticket_type_id, label, label_key)
SELECT gen_random_uuid()::text, %s, u.label, u.label_key
FROM unnest(%s::text[], %s::text[]) WITH ORDINALITY AS u(label, label_key, n)
ORDER BY u.n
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


_EVENT_TEAM = "SELECT team_id FROM events WHERE id = %s AND org_id = %s"


async def _require_covered(conn: AsyncConnection, org_id: str, user: dict[str, Any], role: str,
                           team_id: str | None) -> TeamScope:
    """Addendum A rule 8: an event the caller does not cover is a 404, exactly like a missing one."""
    scope = await load_scope(conn, org_id, user["id"], role)
    if not scope.covers(team_id):
        raise not_found()
    return scope


async def _require_event_covered(conn: AsyncConnection, event_id: str, org_id: str,
                                 user: dict[str, Any], role: str) -> tuple[TeamScope, str | None]:
    """Pre-body check: the event exists in this org (404) and the caller covers it (404).
    Returns the caller's scope and the event's current team_id."""
    if not is_well_formed_id(event_id):
        raise not_found()
    cur = await conn.execute(_EVENT_TEAM, (event_id, org_id))
    row = await cur.fetchone()
    if row is None:
        raise not_found()
    return await _require_covered(conn, org_id, user, role, row[0]), row[0]


# --- org routes ---------------------------------------------------------------------


async def create_event(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    pool = request.app.state.pool
    async with pool.connection() as conn:
        await require_member(conn, org_id, user, EDITORS)

    # Addendum A, ruling 2: a team named in the body is resolved (404) and the caller's right to
    # use it checked (403) before the other fields are validated (400).
    data = await read_json_dict(request)
    if isinstance(data.get("team_id"), str):
        async with pool.connection() as conn:
            role = await require_member(conn, org_id, user, EDITORS)
            await _require_usable_team(conn, org_id, user, role, data["team_id"])
    body = validate_json_object(data, CreateEventBody)
    try:
        starts_at, ends_at = event_instants(body.timezone, body.starts_at_local, body.ends_at_local)
    except TimeInputError as exc:
        raise _time_error(exc) from None

    async def work(conn: AsyncConnection) -> tuple:
        async with conn.transaction():
            role = await require_member(conn, org_id, user, EDITORS, lock=True)
            if body.team_id is not None:
                # Team row FOR KEY SHARE until commit (lock order: membership -> team row).
                await _require_usable_team(conn, org_id, user, role, body.team_id, lock=True)
            cur = await conn.execute(
                _INSERT_EVENT,
                (
                    str(uuid.uuid4()), org_id, body.title, body.description, body.timezone,
                    body.starts_at_local, body.ends_at_local, starts_at, ends_at, body.team_id,
                    body.tax_rate_bps,
                ),
            )
            return await cur.fetchone()

    try:
        row = await with_deadlock_retry(pool, work)
    except ForeignKeyViolation:
        raise not_found() from None  # backstop: the team vanished (the row lock prevents it)
    return JSONResponse({"event": event_json(row)}, status_code=201)


async def _require_usable_team(conn: AsyncConnection, org_id: str, user: dict[str, Any], role: str,
                               team_id: str, *, lock: bool = False) -> None:
    """Event create: a team of this org (404); staff in teams may only pick a team whose events
    they would cover, staff in no team any team (else 403)."""
    await require_team_in_org(conn, team_id, org_id, lock=lock)
    scope = await load_scope(conn, org_id, user["id"], role)
    if not scope.covers(team_id):
        raise forbidden()


async def create_ticket_type(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    event_id = request.path_params["event_id"]
    async with request.app.state.pool.connection() as conn:
        role = await require_member(conn, org_id, user, EDITORS)
        await _require_event_covered(conn, event_id, org_id, user, role)

    body = await read_json_object(request, CreateTicketTypeBody)
    quantity, seat_labels = _inventory_of(body)
    sales_start, sales_end = _sales_window(body)

    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            role = await require_member(conn, org_id, user, EDITORS, lock=True)
            event = await _lock_event(conn, event_id, org_id)
            await _require_covered(conn, org_id, user, role, _event_value(event, "team_id"))
            if _status(event) == "cancelled":
                raise _event_cancelled()
            tt_id = str(uuid.uuid4())
            cur = await conn.execute(
                _INSERT_TICKET_TYPE,
                (
                    tt_id, event_id, body.name, body.price_cents, quantity,
                    body.max_per_order, sales_start, sales_end, body.fee_cents,
                    seat_labels is not None,
                ),
            )
            row = await cur.fetchone()
            if seat_labels is not None:
                await conn.execute(
                    _INSERT_SEATS,
                    (tt_id, seat_labels, [seat_label_key(label) for label in seat_labels]),
                )
    return JSONResponse({"ticket_type": ticket_type_json(row)}, status_code=201)


async def publish_event(request: Request) -> JSONResponse:
    # No request body: anything sent is ignored, never parsed.
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    event_id = request.path_params["event_id"]
    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            role = await require_member(conn, org_id, user, EDITORS, lock=True)
            event = await _lock_event(conn, event_id, org_id)
            await _require_covered(conn, org_id, user, role, _event_value(event, "team_id"))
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


# Addendum B seat map. The type must belong to a PUBLISHED event (unknown, draft and cancelled
# events look the same, as on the public event detail); an unseated type has no seats.
_PUBLIC_TICKET_TYPE = """
SELECT 1 FROM ticket_types t JOIN events e ON e.id = t.event_id
WHERE t.id = %s AND t.event_id = %s AND e.status = 'published'
"""
_SEATS_PAGE = """
SELECT label, status, seq FROM seats
WHERE ticket_type_id = %s AND seq > %s ORDER BY seq LIMIT %s
"""


def _seat_json(row: tuple) -> dict[str, Any]:
    return {"label": row[0], "status": row[1]}


async def public_seat_map(request: Request) -> JSONResponse:
    """GET /api/events/{event_id}/ticket-types/{tt_id}/seats: anyone, published events only.

    Order: 404 (ids, published event, type of that event) -> 400 (pagination) -> expire overdue
    holds on this type (the same pre-step order creation runs, app.routes.orders
    .expire_overdue_holds, so a seat held by an overdue pending order reads `available`) ->
    one read-only snapshot for the published check and the page.
    """
    event_id = request.path_params["event_id"]
    tt_id = request.path_params["tt_id"]
    if not (is_well_formed_id(event_id) and is_well_formed_id(tt_id)):
        raise not_found()
    pool = request.app.state.pool
    async with pool.connection() as conn:
        cur = await conn.execute(_PUBLIC_TICKET_TYPE, (tt_id, event_id))
        if await cur.fetchone() is None:
            raise not_found()
    scope = f"seats:{tt_id}"
    page = read_page(request, scope)
    await expire_overdue_holds(pool, event_id, [tt_id])
    async with pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cur = await conn.execute(_PUBLIC_TICKET_TYPE, (tt_id, event_id))
            if await cur.fetchone() is None:
                raise not_found()  # cancelled in between
            cur = await conn.execute(_SEATS_PAGE, (tt_id, page.after, page.limit + 1))
            rows = await cur.fetchall()
    return JSONResponse(
        finish_page(request, scope, page, rows, seq_of=lambda r: r[-1], to_json=_seat_json)
    )


# --- identity-events area: org list and detail, PATCH, public list ----------------------
#
# PATCH changes only the fields sent (`model_fields_set`). A field sent as null is a 400,
# except `sales_start` / `sales_end`, where null clears the bound. Rules that depend on the
# stored row (time zones, end after start, sales window) are judged on the RESULTING
# combination inside the event-row lock, before the 409 checks (spec order 400 then 409).
# Lock order (shared rules, contract 5): membership row (FOR SHARE) -> event row ->
# ticket-type row, every exclusive lock FOR NO KEY UPDATE.

# Defaults of None are never validated, so an explicit JSON null fails the strict type: 400.
class PatchEventBody(StrictBody):
    title: Label = None  # type: ignore[assignment]
    description: Description = None  # type: ignore[assignment]
    timezone: TimeZoneName = None  # type: ignore[assignment]
    starts_at_local: LocalTime = None  # type: ignore[assignment]
    ends_at_local: LocalTime = None  # type: ignore[assignment]
    # Addendum A: omitted keeps the team; explicit null asks to move the event to no team.
    team_id: str | None = None
    tax_rate_bps: TaxRateBps = None  # type: ignore[assignment]  # Addendum B


class PatchTicketTypeBody(StrictBody):
    name: Label = None  # type: ignore[assignment]
    price_cents: PriceCents = None  # type: ignore[assignment]
    quantity: Quantity = None  # type: ignore[assignment]
    max_per_order: MaxPerOrder = None  # type: ignore[assignment]
    fee_cents: FeeCents = None  # type: ignore[assignment]  # Addendum B
    sales_start: str | None = None  # null clears the bound
    sales_end: str | None = None


_EVENT_FIELDS = (
    "title", "description", "timezone", "starts_at_local", "ends_at_local", "tax_rate_bps",
)
_TICKET_TYPE_FIELDS = ("name", "price_cents", "quantity", "max_per_order", "sales_start", "sales_end")

# Addendum A: the caller's team scope is applied in SQL, before cursor and limit.
_ORG_EVENTS_PAGE = (
    f"SELECT {EVENT_COLUMNS}, seq FROM events WHERE org_id = %s "
    f"AND {COVERS_SQL.format(col='team_id')} AND seq > %s ORDER BY seq LIMIT %s"
)
_ORG_EVENT = f"SELECT {EVENT_COLUMNS} FROM events WHERE id = %s AND org_id = %s"
_PUBLIC_EVENTS_PAGE = (
    f"SELECT {EVENT_COLUMNS}, seq FROM events "
    "WHERE status = 'published' AND seq > %s ORDER BY seq LIMIT %s"
)
# One indexed query (events_org_published_seq_idx, migration 0010); no per-row queries.
_PUBLIC_ORG_EVENTS_PAGE = (
    f"SELECT {EVENT_COLUMNS}, seq FROM events "
    "WHERE org_id = (SELECT id FROM organizations WHERE slug = %s) "
    "AND status = 'published' AND seq > %s ORDER BY seq LIMIT %s"
)
_TICKET_TYPE_IN_EVENT = "SELECT 1 FROM ticket_types WHERE id = %s AND event_id = %s"
_LOCK_TICKET_TYPE = (
    "SELECT name, price_cents, quantity, max_per_order, sales_start, sales_end, sold, held, "
    "fee_cents, seated FROM ticket_types WHERE id = %s AND event_id = %s FOR NO KEY UPDATE"
)
_UPDATE_EVENT = f"""
UPDATE events
SET title = %s, description = %s, timezone = %s, starts_at_local = %s, ends_at_local = %s,
    starts_at = %s, ends_at = %s, team_id = %s, tax_rate_bps = %s
WHERE id = %s
RETURNING {EVENT_COLUMNS}
"""
_UPDATE_TICKET_TYPE = f"""
UPDATE ticket_types
SET name = %s, price_cents = %s, quantity = %s, max_per_order = %s,
    sales_start = %s, sales_end = %s, fee_cents = %s
WHERE id = %s
RETURNING {TICKET_TYPE_COLUMNS}
"""
_SELECT_TICKET_TYPE = f"SELECT {TICKET_TYPE_COLUMNS} FROM ticket_types WHERE id = %s"


def _event_value(event_row: tuple, key: str) -> Any:
    return event_row[_EVENT_KEYS.index(key)]


async def _require_ticket_type_in_event(conn: AsyncConnection, tt_id: str, event_id: str) -> None:
    """404 unless the ticket type exists AND belongs to this event."""
    if not is_well_formed_id(tt_id):
        raise not_found()
    cur = await conn.execute(_TICKET_TYPE_IN_EVENT, (tt_id, event_id))
    if await cur.fetchone() is None:
        raise not_found()


def _parse_bound(name: str, value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        return parse_instant(value)
    except ValueError as exc:
        raise _invalid(f"Invalid request body: {name} {exc}") from None


async def list_org_events(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    async with member_snapshot(request, org_id, user) as (conn, role):
        scope = f"org-events:{org_id}"
        page = read_page(request, scope)
        teams = await load_scope(conn, org_id, user["id"], role)
        cur = await conn.execute(
            _ORG_EVENTS_PAGE, (org_id, *teams.cover_filter(), page.after, page.limit + 1)
        )
        rows = await cur.fetchall()
    return JSONResponse(
        finish_page(request, scope, page, rows, seq_of=lambda r: r[-1], to_json=event_json)
    )


async def get_org_event(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    event_id = request.path_params["event_id"]
    async with member_snapshot(request, org_id, user) as (conn, role):
        if not is_well_formed_id(event_id):
            raise not_found()
        cur = await conn.execute(_ORG_EVENT, (event_id, org_id))
        event = await cur.fetchone()
        if event is None:
            raise not_found()
        teams = await load_scope(conn, org_id, user["id"], role)
        if not teams.covers(_event_value(event, "team_id")):
            raise not_found()  # Addendum A rule 8: an event the caller does not cover is 404
        cur = await conn.execute(_TICKET_TYPES_OF_EVENT, (event_id,))
        ticket_types = await cur.fetchall()
    return JSONResponse(
        {"event": event_json(event), "ticket_types": [ticket_type_json(t) for t in ticket_types]}
    )


async def patch_event(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    event_id = request.path_params["event_id"]
    pool = request.app.state.pool
    async with pool.connection() as conn:
        role = await require_member(conn, org_id, user, EDITORS)
        scope, current_team = await _require_event_covered(conn, event_id, org_id, user, role)

    # Addendum A, ruling 2: a team move named in the body is resolved (404) and authorized (403)
    # before the other fields are validated (400).
    data = await read_json_dict(request)
    named = data.get("team_id", current_team)
    if (named is None or isinstance(named, str)) and named != current_team:
        if named is not None:
            async with pool.connection() as conn:
                await require_team_in_org(conn, named, org_id)
        _require_mover(scope, current_team, named)
    body = validate_json_object(data, PatchEventBody)
    sent = body.model_fields_set

    async def work(conn: AsyncConnection) -> tuple:
        async with conn.transaction():
            role = await require_member(conn, org_id, user, EDITORS, lock=True)
            event = await _lock_event(conn, event_id, org_id)
            current_team = _event_value(event, "team_id")
            scope = await _require_covered(conn, org_id, user, role, current_team)
            new_team = body.team_id if "team_id" in sent else current_team
            if new_team != current_team:
                if new_team is not None:
                    # Lock order: membership -> event -> team row (FOR KEY SHARE).
                    await require_team_in_org(conn, new_team, org_id, lock=True)
                _require_mover(scope, current_team, new_team)
            merged = {
                key: getattr(body, key) if key in sent else _event_value(event, key)
                for key in _EVENT_FIELDS
            }
            # 400s on the resulting combination come before the 409 (spec order).
            try:
                starts_at, ends_at = event_instants(
                    merged["timezone"], merged["starts_at_local"], merged["ends_at_local"]
                )
            except TimeInputError as exc:
                raise _time_error(exc) from None
            if _status(event) == "cancelled":
                raise _event_cancelled()
            if not sent:
                return event  # empty PATCH: no-op
            cur = await conn.execute(
                _UPDATE_EVENT,
                (
                    merged["title"], merged["description"], merged["timezone"],
                    merged["starts_at_local"], merged["ends_at_local"], starts_at, ends_at,
                    new_team, merged["tax_rate_bps"], event_id,
                ),
            )
            return await cur.fetchone()

    try:
        row = await with_deadlock_retry(pool, work)
    except ForeignKeyViolation:
        raise not_found() from None  # backstop: the team vanished (the row lock prevents it)
    return JSONResponse({"event": event_json(row)})


def _require_mover(scope: TeamScope, current_team: str | None, new_team: str | None) -> None:
    """Addendum A "Events and teams": changing team_id needs the org owner, or a lead of BOTH
    the current and the new team. Nobody but the owner leads "no team", so a lead can move an
    event neither to nor from no team. Anyone else (who can see the event) gets 403."""
    if not (scope.leads(current_team) and scope.leads(new_team)):
        raise forbidden()


async def patch_ticket_type(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    event_id = request.path_params["event_id"]
    tt_id = request.path_params["tt_id"]
    async with request.app.state.pool.connection() as conn:
        role = await require_member(conn, org_id, user, EDITORS)
        await _require_event_covered(conn, event_id, org_id, user, role)
        await _require_ticket_type_in_event(conn, tt_id, event_id)

    body = await read_json_object(request, PatchTicketTypeBody)
    sent = body.model_fields_set
    new_start = _parse_bound("sales_start", body.sales_start) if "sales_start" in sent else None
    new_end = _parse_bound("sales_end", body.sales_end) if "sales_end" in sent else None

    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            role = await require_member(conn, org_id, user, EDITORS, lock=True)
            event = await _lock_event(conn, event_id, org_id)
            await _require_covered(conn, org_id, user, role, _event_value(event, "team_id"))
            cur = await conn.execute(_LOCK_TICKET_TYPE, (tt_id, event_id))
            current = await cur.fetchone()
            if current is None:
                raise not_found()
            name, price, quantity, max_per_order, start, end, sold, held, fee, seated = current
            if "name" in sent:
                name = body.name
            if "price_cents" in sent:
                price = body.price_cents
            if "quantity" in sent:
                quantity = body.quantity
            if "max_per_order" in sent:
                max_per_order = body.max_per_order
            if "fee_cents" in sent:
                fee = body.fee_cents
            if "sales_start" in sent:
                start = new_start
            if "sales_end" in sent:
                end = new_end
            if start is not None and end is not None and end <= start:
                raise _invalid("Invalid request body: sales_end must be after sales_start")
            if seated and "quantity" in sent:
                # Addendum B: seats can't change after creation (`seats` itself is an unknown
                # field here, so it is already a 400).
                raise _invalid("Invalid request body: quantity cannot change on a seated ticket type")
            if _status(event) == "cancelled":
                raise _event_cancelled()
            if quantity < sold + held:
                raise ApiError(
                    409, "quantity_below_sold",
                    "quantity cannot be lower than the tickets already sold or held",
                )
            if not sent:
                cur = await conn.execute(_SELECT_TICKET_TYPE, (tt_id,))
            else:
                cur = await conn.execute(
                    _UPDATE_TICKET_TYPE,
                    (name, price, quantity, max_per_order, start, end, fee, tt_id),
                )
            row = await cur.fetchone()
    return JSONResponse({"ticket_type": ticket_type_json(row)})


def _public_org_filter(request: Request) -> tuple[bool, str | None]:
    """(filtered, slug). A repeated `org` is 400; a value that cannot be a slug matches nothing."""
    values = request.query_params.getlist("org")
    if not values:
        return False, None
    if len(values) != 1:
        raise _invalid("org must be given at most once")
    return True, values[0]


async def list_public_events(request: Request) -> JSONResponse:
    # No authentication; any Authorization header is ignored.
    filtered, slug = _public_org_filter(request)
    scope = f"public-events:org:{slug}" if filtered else "public-events"
    page = read_page(request, scope)
    if filtered and not _is_slug(slug):
        return JSONResponse({"items": [], "next_cursor": None})  # unknown slug: empty list
    async with request.app.state.pool.connection() as conn:
        if filtered:
            cur = await conn.execute(_PUBLIC_ORG_EVENTS_PAGE, (slug, page.after, page.limit + 1))
        else:
            cur = await conn.execute(_PUBLIC_EVENTS_PAGE, (page.after, page.limit + 1))
        rows = await cur.fetchall()
    return JSONResponse(
        finish_page(request, scope, page, rows, seq_of=lambda r: r[-1], to_json=event_json)
    )


def _is_slug(value: str | None) -> bool:
    return value is not None and 3 <= len(value) <= 40 and all(
        c in "abcdefghijklmnopqrstuvwxyz0123456789-" for c in value
    )
