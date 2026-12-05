"""Addendum B promo codes: the three organizer routes (owner and staff; Addendum A team scope).

    POST  /api/orgs/{org_id}/events/{event_id}/promo-codes             201 {promo_code}
    GET   /api/orgs/{org_id}/events/{event_id}/promo-codes             200 paginated, creation order
    PATCH /api/orgs/{org_id}/events/{event_id}/promo-codes/{promo_id}  200 {promo_code}

Order of checks: 401 -> org 404 (not a member) -> event 404 (unknown, other org) -> 404 (event
the caller does not cover, Addendum A rule 8) -> [PATCH: promo 404] -> 400 -> 409.
Both roles may use every route, so there is no 403 here.

Locks (contract B4): membership FOR SHARE -> event FOR SHARE -> [PATCH: promo row FOR NO KEY
UPDATE]. The event FOR SHARE serializes against event cancel; the promo row lock serializes
against checkout, which counts redemptions under the same row lock. These routes never write
`redemptions` (orders maintains it). There is no delete route.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from psycopg import AsyncConnection
from pydantic import AfterValidator
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.auth import authenticate
from app.errors import ApiError
from app.http import StrictBody, format_timestamp, read_json_object
from app.org_reads import member_snapshot
from app.orgs import ANY_ROLE, not_found, require_member
from app.pagination import finish_page, read_page
from app.routes.events import _require_covered, _require_event_covered
from app.timeutil import parse_instant
from app.txretry import with_deadlock_retry
from app.validation import is_well_formed_id

INT_MAX = 2_147_483_647  # the integer columns' upper bound: anything above is a 400, never a 500
_CODE = re.compile(r"[A-Za-z0-9-]{4,32}")


def _check_code(value: str) -> str:
    if _CODE.fullmatch(value) is None:
        raise ValueError("must be 4 to 32 letters, digits or hyphens")
    return value


def _positive_int(value: int) -> int:
    if not 1 <= value <= INT_MAX:
        raise ValueError(f"must be an integer from 1 to {INT_MAX:,}")
    return value


PromoCodeText = Annotated[str, AfterValidator(_check_code)]
PositiveInt = Annotated[int, AfterValidator(_positive_int)]


class CreatePromoBody(StrictBody):
    code: PromoCodeText
    discount_type: Literal["percent", "amount"]
    discount_value: PositiveInt  # percent: also at most 100 (checked in the handler)
    max_redemptions: PositiveInt | None = None  # null or omitted: unlimited
    ticket_type_ids: list[str] | None = None  # null, omitted or empty: every ticket type
    starts_at: str | None = None
    ends_at: str | None = None
    active: bool = True


class PatchPromoBody(StrictBody):
    # Only these three may change; any other field is unknown here, so 400 (StrictBody).
    max_redemptions: PositiveInt | None = None  # null: unlimited
    ends_at: str | None = None  # null: no end
    active: bool = None  # type: ignore[assignment]  # explicit null fails the strict type: 400


PROMO_COLUMNS = (
    "id, event_id, code, discount_type, discount_value, max_redemptions, ticket_type_ids, "
    "starts_at, ends_at, active, redemptions, created_at"
)
_PROMO_KEYS = tuple(c.strip() for c in PROMO_COLUMNS.split(","))


def _optional_timestamp(value: datetime | None) -> str | None:
    return format_timestamp(value) if value is not None else None


def promo_json(row: tuple) -> dict[str, Any]:
    """The only serializer for promo codes."""
    p = dict(zip(_PROMO_KEYS, row))
    return {
        "id": p["id"],
        "event_id": p["event_id"],
        "code": p["code"],
        "discount_type": p["discount_type"],
        "discount_value": p["discount_value"],
        "max_redemptions": p["max_redemptions"],
        "ticket_type_ids": list(p["ticket_type_ids"]),
        "starts_at": _optional_timestamp(p["starts_at"]),
        "ends_at": _optional_timestamp(p["ends_at"]),
        "active": p["active"],
        "redemptions": p["redemptions"],
        "created_at": format_timestamp(p["created_at"]),
    }


def _invalid(message: str) -> ApiError:
    return ApiError(400, "validation_error", message)


def _instant(name: str, value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        return parse_instant(value)
    except ValueError as exc:
        raise _invalid(f"Invalid request body: {name} {exc}") from None


# --- SQL --------------------------------------------------------------------------------------

_EVENT_FOR_SHARE = "SELECT status, team_id FROM events WHERE id = %s AND org_id = %s FOR SHARE"
_TYPES_OF_EVENT = "SELECT count(*) FROM ticket_types WHERE event_id = %s AND id = ANY(%s::text[])"
_INSERT_PROMO = f"""
INSERT INTO promo_codes (id, event_id, code, discount_type, discount_value, max_redemptions,
                         ticket_type_ids, starts_at, ends_at, active)
VALUES (%s, %s, %s, %s, %s, %s, %s::text[], %s, %s, %s)
ON CONFLICT (event_id, code) DO NOTHING
RETURNING {PROMO_COLUMNS}
"""
_PROMOS_PAGE = (
    f"SELECT {PROMO_COLUMNS}, seq FROM promo_codes WHERE event_id = %s AND seq > %s "
    "ORDER BY seq LIMIT %s"
)
_PROMO_IN_EVENT = "SELECT 1 FROM promo_codes WHERE id = %s AND event_id = %s"
_LOCK_PROMO = (
    f"SELECT {PROMO_COLUMNS} FROM promo_codes WHERE id = %s AND event_id = %s FOR NO KEY UPDATE"
)
_UPDATE_PROMO = f"""
UPDATE promo_codes SET max_redemptions = %s, ends_at = %s, active = %s
WHERE id = %s
RETURNING {PROMO_COLUMNS}
"""


def _event_cancelled() -> ApiError:
    return ApiError(409, "event_cancelled", "The event is cancelled")


async def _lock_event_shared(conn: AsyncConnection, org_id: str, event_id: str,
                             user: dict[str, Any]) -> str:
    """Inside the write transaction: membership FOR SHARE -> event FOR SHARE, re-checking 404
    (gone, or no longer covered). Returns the event status."""
    role = await require_member(conn, org_id, user, ANY_ROLE, lock=True)
    cur = await conn.execute(_EVENT_FOR_SHARE, (event_id, org_id))
    row = await cur.fetchone()
    if row is None:
        raise not_found()
    status, team_id = row
    await _require_covered(conn, org_id, user, role, team_id)
    return status


def _dedupe(ids: list[str] | None) -> list[str]:
    """Collapse duplicates, keeping first-seen order; a value that cannot be an id is a 400
    (it can never name a ticket type of this event)."""
    out: list[str] = []
    seen: set[str] = set()  # membership in O(1): a 1 MiB body must not cost quadratic time
    for value in ids or []:
        if not is_well_formed_id(value):
            raise _invalid("Invalid request body: ticket_type_ids must list ticket types of this event")
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out


# --- routes -----------------------------------------------------------------------------------


async def create_promo_code(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    event_id = request.path_params["event_id"]
    pool = request.app.state.pool
    async with pool.connection() as conn:
        role = await require_member(conn, org_id, user, ANY_ROLE)
        await _require_event_covered(conn, event_id, org_id, user, role)

    body = await read_json_object(request, CreatePromoBody)
    if body.discount_type == "percent" and body.discount_value > 100:
        raise _invalid("Invalid request body: discount_value must be 1 to 100 for percent")
    starts_at = _instant("starts_at", body.starts_at)
    ends_at = _instant("ends_at", body.ends_at)
    if starts_at is not None and ends_at is not None and ends_at <= starts_at:
        raise _invalid("Invalid request body: ends_at must be after starts_at")
    type_ids = _dedupe(body.ticket_type_ids)
    code = body.code.upper()

    async def work(conn: AsyncConnection) -> tuple:
        async with conn.transaction():
            status = await _lock_event_shared(conn, org_id, event_id, user)
            if type_ids:
                # Ticket types are never deleted, so this count holds until commit.
                cur = await conn.execute(_TYPES_OF_EVENT, (event_id, type_ids))
                if (await cur.fetchone())[0] != len(type_ids):
                    raise _invalid(
                        "Invalid request body: ticket_type_ids must list ticket types of this event"
                    )
            if status == "cancelled":
                raise _event_cancelled()
            cur = await conn.execute(
                _INSERT_PROMO,
                (
                    str(uuid.uuid4()), event_id, code, body.discount_type, body.discount_value,
                    body.max_redemptions, type_ids, starts_at, ends_at, body.active,
                ),
            )
            row = await cur.fetchone()
            if row is None:  # same code (ignoring case) already exists for this event
                raise ApiError(409, "promo_code_taken", "This code is already used for this event")
            return row

    row = await with_deadlock_retry(pool, work)
    return JSONResponse({"promo_code": promo_json(row)}, status_code=201)


async def list_promo_codes(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    event_id = request.path_params["event_id"]
    async with member_snapshot(request, org_id, user) as (conn, role):
        await _require_event_covered(conn, event_id, org_id, user, role)
        scope = f"promo-codes:{event_id}"
        page = read_page(request, scope)
        cur = await conn.execute(_PROMOS_PAGE, (event_id, page.after, page.limit + 1))
        rows = await cur.fetchall()
    return JSONResponse(
        finish_page(request, scope, page, rows, seq_of=lambda r: r[-1], to_json=promo_json)
    )


async def patch_promo_code(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    event_id = request.path_params["event_id"]
    promo_id = request.path_params["promo_id"]
    pool = request.app.state.pool
    async with pool.connection() as conn:
        role = await require_member(conn, org_id, user, ANY_ROLE)
        await _require_event_covered(conn, event_id, org_id, user, role)
        if not is_well_formed_id(promo_id):
            raise not_found()
        cur = await conn.execute(_PROMO_IN_EVENT, (promo_id, event_id))
        if await cur.fetchone() is None:
            raise not_found()

    body = await read_json_object(request, PatchPromoBody)
    sent = body.model_fields_set
    new_end = _instant("ends_at", body.ends_at) if "ends_at" in sent else None

    async def work(conn: AsyncConnection) -> tuple:
        async with conn.transaction():
            status = await _lock_event_shared(conn, org_id, event_id, user)
            cur = await conn.execute(_LOCK_PROMO, (promo_id, event_id))
            row = await cur.fetchone()
            if row is None:
                raise not_found()
            current = dict(zip(_PROMO_KEYS, row))
            max_redemptions = body.max_redemptions if "max_redemptions" in sent else current["max_redemptions"]
            ends_at = new_end if "ends_at" in sent else current["ends_at"]
            active = body.active if "active" in sent else current["active"]
            starts_at = current["starts_at"]
            # 400 on the resulting combination, then the 409s (spec order).
            if starts_at is not None and ends_at is not None and ends_at <= starts_at:
                raise _invalid("Invalid request body: ends_at must be after starts_at")
            if status == "cancelled":
                raise _event_cancelled()
            if max_redemptions is not None and max_redemptions < current["redemptions"]:
                raise ApiError(
                    409, "max_redemptions_below_used",
                    "max_redemptions cannot be lower than the current redemptions",
                )
            if not sent:
                return row  # empty PATCH: no-op
            cur = await conn.execute(_UPDATE_PROMO, (max_redemptions, ends_at, active, promo_id))
            return await cur.fetchone()

    row = await with_deadlock_retry(pool, work)
    return JSONResponse({"promo_code": promo_json(row)})
