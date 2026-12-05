"""POST /api/events/{eventId}/orders and GET /api/orders/{orderId}.

Create-order handler order (this is the spec's precedence 401, 404, 400, 409):
1. authenticate (401);
2. read the Idempotency-Key header and the body, HOLDING any 400 until step 5;
3. replay: a stored record for (caller, key) with the same fingerprint is returned verbatim;
4. the event must exist and be published (404);
5. raise the held 400;
6. expire this event's overdue holds (own short transaction), then ONE transaction (both
   rerun from the start if Postgres aborts them as a deadlock victim, app/txretry.py):
   a. advisory lock on (caller, key); re-check the record (replay, or remember a conflict);
   b. event row FOR SHARE (cancel and edits take FOR NO KEY UPDATE), still published or 404;
   c. the requested ticket-type rows FOR NO KEY UPDATE in ascending id, one statement:
      unknown or foreign ids -> 400; summed quantity over max_per_order -> 400;
   d. the 409s in order: idempotency_conflict, sales_closed (clock read after the locks),
      sold_out;
   e. only now write: holds (or, for a zero total, sold units and tickets), the order, its
      items and the idempotency record with the exact response text.
Every check precedes every write, so an unfillable line leaves every line untouched.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Annotated

from pydantic import AfterValidator
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app import idempotency
from app.auth import authenticate
from app.errors import ApiError
from app.http import StrictBody, read_json_object
from app.identity import email_key
from app.txretry import with_deadlock_retry
from app.inventory import expire_due_orders
from app.orders import ORDER_COLUMNS, issue_tickets, order_with_tickets
from app.orgs import ANY_ROLE, not_found, require_member
from app.validation import is_well_formed_id

MAX_LINES = 100


def _positive(value: int) -> int:
    if value < 1:
        raise ValueError("must be an integer of at least 1")
    return value


def _line_count(value: list) -> list:
    if not 1 <= len(value) <= MAX_LINES:
        raise ValueError(f"must hold 1 to {MAX_LINES} lines")
    return value


class OrderLine(StrictBody):
    ticket_type_id: str
    quantity: Annotated[int, AfterValidator(_positive)]


class CreateOrderBody(StrictBody):
    items: Annotated[list[OrderLine], AfterValidator(_line_count)]


def _sold_out() -> ApiError:
    return ApiError(409, "sold_out", "Not enough tickets left for this order")


def _sales_closed() -> ApiError:
    return ApiError(409, "sales_closed", "Sales are closed for a ticket type in this order")


_PUBLISHED_EVENT = "SELECT 1 FROM events WHERE id = %s AND status = 'published'"
_LOCK_EVENT_SHARE = (
    "SELECT org_id, starts_at FROM events WHERE id = %s AND status = 'published' FOR SHARE"
)
_LOCK_TICKET_TYPES = """
SELECT id, price_cents, max_per_order, sales_start, sales_end, quantity - sold - held
FROM ticket_types
WHERE event_id = %s AND id = ANY(%s)
ORDER BY id
FOR NO KEY UPDATE
"""
_HOLD = "UPDATE ticket_types SET held = held + %s WHERE id = %s"
_SELL = "UPDATE ticket_types SET sold = sold + %s WHERE id = %s"
_INSERT_ORDER = f"""
INSERT INTO orders (id, user_id, event_id, status, total_cents, expires_at, paid_at)
VALUES (%s, %s, %s, %s, %s, %s, %s)
RETURNING {ORDER_COLUMNS}
"""
_INSERT_ITEM = (
    "INSERT INTO order_items (order_id, ticket_type_id, quantity, unit_price_cents) "
    "VALUES (%s, %s, %s, %s)"
)
_SELECT_ORDER_FOR_VIEW = f"""
SELECT {ORDER_COLUMNS}, (SELECT org_id FROM events e WHERE e.id = o.event_id)
FROM orders o WHERE id = %s
"""


async def _place(
    conn, user, key: str, event_id: str, canonical_lines: dict[str, int],
    request_fingerprint: bytes, hold_seconds: int,
) -> Response:
    """Step 6 as one transaction on `conn`; returns the 201 (or a replay)."""
    async with conn.transaction():
        # a. Serialize requests with this key; re-check under the lock.
        await idempotency.lock(conn, user["id"], key)
        stored = await idempotency.lookup(conn, user["id"], key)
        conflict = False
        if stored is not None:
            if stored.fingerprint == request_fingerprint:
                return stored.response()
            conflict = True

        # b. The event, shared with other orders, exclusive against cancel and edits.
        cur = await conn.execute(_LOCK_EVENT_SHARE, (event_id,))
        event = await cur.fetchone()
        if event is None:
            raise not_found()
        _org_id, starts_at = event

        # c. The ticket-type rows, ascending id, one statement.
        ids = sorted(canonical_lines)
        cur = await conn.execute(_LOCK_TICKET_TYPES, (event_id, ids))
        rows = await cur.fetchall()
        if len(rows) != len(ids):
            raise ApiError(400, "validation_error", "A ticket type does not belong to this event")
        for tt_id, _price, max_per_order, *_ in rows:
            if canonical_lines[tt_id] > max_per_order:
                raise ApiError(
                    400, "max_per_order_exceeded",
                    "The quantity for a ticket type exceeds its max_per_order",
                )

        # d. The 409s, in order.
        if conflict:
            raise idempotency.conflict()
        cur = await conn.execute("SELECT clock_timestamp()")
        (now,) = await cur.fetchone()
        for _tt, _price, _max, sales_start, sales_end, _remaining in rows:
            if (
                now >= starts_at
                or (sales_start is not None and now < sales_start)
                or (sales_end is not None and now >= sales_end)
            ):
                raise _sales_closed()
        for tt_id, _price, _max, _start, _end, remaining in rows:
            if remaining < canonical_lines[tt_id]:
                raise _sold_out()

        # e. Writes.
        items = [(tt_id, canonical_lines[tt_id], price) for tt_id, price, *_ in rows]
        total = sum(qty * price for _tt, qty, price in items)
        free = total == 0
        for tt_id, qty, _price in items:
            await conn.execute(_SELL if free else _HOLD, (qty, tt_id))
        order_id = str(uuid.uuid4())
        cur = await conn.execute(
            _INSERT_ORDER,
            (
                order_id, user["id"], event_id,
                "paid" if free else "pending",
                total,
                None if free else now + timedelta(seconds=hold_seconds),
                now if free else None,
            ),
        )
        order_row = await cur.fetchone()
        for tt_id, qty, price in items:
            await conn.execute(_INSERT_ITEM, (order_id, tt_id, qty, price))
        if free:
            # A zero total is paid at once: tickets now, no ledger entry.
            await issue_tickets(
                conn, order_id, event_id, items,
                holder_email=user["email"], holder_email_key=email_key(user["email"]),
                holder_name=user["name"],
            )
        payload = await order_with_tickets(conn, order_row)
        text = JSONResponse(payload).body.decode("utf-8")
        await idempotency.store(conn, user["id"], key, request_fingerprint, 201, text, order_id)

    return Response(text.encode("utf-8"), 201, media_type="application/json")


async def create_order(request: Request) -> Response:
    user = await authenticate(request)
    event_id = request.path_params["event_id"]
    pool = request.app.state.pool
    hold_seconds = request.app.state.settings.order_hold_seconds

    # 2. Parse, holding any 400 until after the 404 check.
    held_error: ApiError | None = None
    key = body = None
    try:
        key = idempotency.parse_key(request)
    except ApiError as exc:
        held_error = exc
    try:
        body = await read_json_object(request, CreateOrderBody)
    except ApiError as exc:
        held_error = held_error or exc

    canonical_lines: dict[str, int] = {}
    request_fingerprint = b""
    if body is not None:
        for line in body.items:
            canonical_lines[line.ticket_type_id] = (
                canonical_lines.get(line.ticket_type_id, 0) + line.quantity
            )
        request_fingerprint = idempotency.fingerprint(
            {"event_id": event_id, "items": sorted(canonical_lines.items())}
        )

    # 3. Replay before anything else is checked.
    if held_error is None:
        async with pool.connection() as conn:
            stored = await idempotency.lookup(conn, user["id"], key)
        if stored is not None and stored.fingerprint == request_fingerprint:
            return stored.response()

    # 4. The event must exist and be published.
    if not is_well_formed_id(event_id):
        raise not_found()
    async with pool.connection() as conn:
        cur = await conn.execute(_PUBLISHED_EVENT, (event_id,))
        if await cur.fetchone() is None:
            raise not_found()

    # 5. The held 400.
    if held_error is not None:
        raise held_error
    assert key is not None and body is not None
    if any(not is_well_formed_id(tt) for tt in canonical_lines):
        raise ApiError(400, "validation_error", "A ticket type does not belong to this event")

    # 6. Scoped expiry, so an already expired hold never causes a false sold_out.
    async def expire(conn) -> None:
        async with conn.transaction():
            await expire_due_orders(conn, event_id=event_id)

    await with_deadlock_retry(pool, expire)

    return await with_deadlock_retry(
        pool,
        lambda conn: _place(
            conn, user, key, event_id, canonical_lines, request_fingerprint, hold_seconds
        ),
    )


async def get_order(request: Request) -> JSONResponse:
    user = await authenticate(request)
    order_id = request.path_params["order_id"]
    if not is_well_formed_id(order_id):
        raise not_found()
    async with request.app.state.pool.connection() as conn:
        cur = await conn.execute(_SELECT_ORDER_FOR_VIEW, (order_id,))
        row = await cur.fetchone()
        if row is None:
            raise not_found()
        order_row, org_id = row[:-1], row[-1]
        if order_row[1] != user["id"]:
            # Not the buyer: owners and staff of the event's org may view; anyone else 404.
            await require_member(conn, org_id, user, ANY_ROLE)
        payload = await order_with_tickets(conn, order_row)
    return JSONResponse(payload)
