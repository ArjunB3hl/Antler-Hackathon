"""POST /api/events/{eventId}/orders and GET /api/orders/{orderId}.

Create-order handler order (this is the spec's precedence 401, 404, 400, 409):
1. authenticate (401);
2. read the Idempotency-Key header and the body, HOLDING any 400 until step 5;
3. replay: a stored record for (caller, key) with the same fingerprint is returned verbatim;
4. the event must exist and be published (404);
5. raise the held 400;
6. expire every overdue hold of this event on the requested ticket types (short batches with
   blocking locks, looped until none remain), then ONE transaction (both rerun from the start if Postgres aborts them as a
   deadlock victim, app/txretry.py):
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
from typing import Annotated, Any

from pydantic import AfterValidator
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from app import idempotency
from app.auth import authenticate
from app.errors import ApiError
from app.http import StrictBody, read_json_object
from app.identity import email_key
from app.txretry import with_deadlock_retry
from app.inventory import expire_due_holds_for, expire_order, release_order_holds
from app.order_scope import member_covering
from app.orders import ORDER_COLUMNS, ORDER_COLUMNS_O, issue_tickets, order_with_tickets
from app.orgs import forbidden, not_found
from app.routes.ledger import org_ledger
from app.routes.order_lists import my_orders, my_tickets, org_orders
from app.validation import is_well_formed_id
from app.webhooks.events import record_event

EXPIRY_BATCH = 100


def _positive(value: int) -> int:
    if value < 1:
        raise ValueError("must be an integer of at least 1")
    return value


def _non_empty(value: list) -> list:
    # No cap on the number of raw lines: lines are merged per ticket type before anything
    # else, so [A x 101] and 101 lines of [A x 1] are the same request; the 1 MiB body
    # limit bounds the work.
    if not value:
        raise ValueError("must hold at least one line")
    return value


class OrderLine(StrictBody):
    ticket_type_id: str
    quantity: Annotated[int, AfterValidator(_positive)]


class CreateOrderBody(StrictBody):
    items: Annotated[list[OrderLine], AfterValidator(_non_empty)]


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
SELECT {ORDER_COLUMNS_O}, e.org_id, e.team_id
FROM orders o JOIN events e ON e.id = o.event_id WHERE o.id = %s
"""


async def expire_overdue_holds(pool, event_id: str, ticket_type_ids: list[str]) -> None:
    """Expire every overdue pending order of this event holding one of these types.

    Short batches, each its own transaction (rerun if chosen as a deadlock victim), until a
    batch finds none. The locks wait for a hold another request is busy releasing, so this
    request never sees a stale hold and answers a false sold_out.
    """

    async def batch(conn) -> int:
        async with conn.transaction():
            return await expire_due_holds_for(
                conn, event_id=event_id, ticket_type_ids=ticket_type_ids, limit=EXPIRY_BATCH
            )

    while await with_deadlock_retry(pool, batch):
        pass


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
            # The record was re-checked under the advisory lock in (a), so a same-key winner
            # is already replayed above and none can commit while the lock is held.
            raise not_found()
        org_id, starts_at = event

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
        if free:
            # WEBHOOK (open, Fable/Arjun): does an order created `paid` at a zero total fire
            # order.paid? If yes: record_event(conn, org_id=org_id, event_type="order.paid",
            #                                  data={"order": payload["order"]})
            pass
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
            # The event is hidden (cancelled, unpublished) or unknown. A same-key request may
            # have committed its 201 after step 3 and before the event changed: that replay
            # still wins over the 404.
            if held_error is None:
                stored = await idempotency.lookup(conn, user["id"], key)
                if stored is not None and stored.fingerprint == request_fingerprint:
                    return stored.response()
            raise not_found()

    # 5. The held 400.
    if held_error is not None:
        raise held_error
    assert key is not None and body is not None
    if any(not is_well_formed_id(tt) for tt in canonical_lines):
        raise ApiError(400, "validation_error", "A ticket type does not belong to this event")

    # 6. Release every overdue hold on the requested types, so an already expired hold never
    #    causes a false sold_out (however many other overdue orders the event has).
    await expire_overdue_holds(pool, event_id, sorted(canonical_lines))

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
        # One snapshot for the order, its items and its tickets, so a pay committing in
        # between can never show a `paid` order without tickets or the reverse.
        async with conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cur = await conn.execute(_SELECT_ORDER_FOR_VIEW, (order_id,))
            row = await cur.fetchone()
            if row is None:
                raise not_found()
            order_row, org_id, team_id = row[:-2], row[-2], row[-1]
            if order_row[1] != user["id"]:
                # Not the buyer (the buyer always reads their own order, addendum rule 9):
                # an org member who covers the order's event may view; anyone else 404,
                # the same body as an unknown id.
                await member_covering(conn, org_id, user, team_id)
            payload = await order_with_tickets(conn, order_row)
    return JSONResponse(payload)


# --- pay ----------------------------------------------------------------------------------------

SUCCESS_CARD = "4242424242424242"
DECLINE_CARD = "4000000000000002"


class PayBody(StrictBody):
    # Any JSON value: a missing field is validation_error, a value of any other kind or any
    # other string is invalid_card. The value is never stored, logged or echoed.
    card_number: Any


def _invalid_state() -> ApiError:
    return ApiError(409, "invalid_order_state", "The order is not pending")


_ORDER_OWNERSHIP = (
    "SELECT o.user_id, e.org_id, o.event_id, e.team_id FROM orders o "
    "JOIN events e ON e.id = o.event_id WHERE o.id = %s"
)
_LOCK_ORDER_EVENT = "SELECT status FROM events WHERE id = %s FOR SHARE"
_LOCK_ORDER = f"SELECT {ORDER_COLUMNS} FROM orders WHERE id = %s FOR NO KEY UPDATE"
_ITEMS_FOR_PAY = (
    "SELECT ticket_type_id, quantity, unit_price_cents FROM order_items "
    "WHERE order_id = %s ORDER BY ticket_type_id"
)
_HOLD_TO_SOLD = "UPDATE ticket_types SET held = held - %s, sold = sold + %s WHERE id = %s"
_MARK_PAID = f"""
UPDATE orders SET status = 'paid', paid_at = %s, card_last4 = %s
WHERE id = %s
RETURNING {ORDER_COLUMNS}
"""
_INSERT_LEDGER = (
    "INSERT INTO ledger_entries (id, org_id, order_id, type, amount_cents) "
    "VALUES (%s, %s, %s, %s, %s)"
)


async def load_own_order(request: Request, user) -> tuple[str, str, str]:
    """Pay and cancel: (order_id, org_id, event_id) when the caller is the buyer.

    The buyer always passes (addendum rule 9: teams never affect a buyer's own order).
    Unknown or malformed id, or a caller who is neither the buyer nor an org member who
    covers the order's event -> 404 (the same body); a covering owner or staff member who is
    not the buyer -> 403. A non-buyer never writes, so this read-only snapshot is the whole
    check: membership, the event's team and the team scope come from one instant.
    """
    order_id = request.path_params["order_id"]
    if not is_well_formed_id(order_id):
        raise not_found()
    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cur = await conn.execute(_ORDER_OWNERSHIP, (order_id,))
            row = await cur.fetchone()
            if row is None:
                raise not_found()
            buyer_id, org_id, event_id, team_id = row
            if buyer_id != user["id"]:
                await member_covering(conn, org_id, user, team_id)
                raise forbidden()
    return order_id, org_id, event_id


async def _lock_live_event(conn, event_id: str) -> None:
    """Event row FOR SHARE, status re-read under the lock. A cancelled event's cascade has
    already settled every pending order, so this answers exactly what the order-status check
    would (409 `invalid_order_state`); it only refuses earlier, before any order lock."""
    cur = await conn.execute(_LOCK_ORDER_EVENT, (event_id,))
    row = await cur.fetchone()
    if row is None or row[0] == "cancelled":
        raise _invalid_state()


async def _pay(conn, order_id: str, org_id: str, event_id: str, user, succeed: bool) -> Response:
    """One transaction. Lock order: event FOR SHARE -> order -> ticket types (ascending id).

    The event lock comes first so an event-cancel cascade (event FOR NO KEY UPDATE, then
    orders, then ticket types) and a pay never hold each other's next lock. The order's
    status is judged only after its row lock: one the cascade cancelled answers 409.
    """
    expired = False
    async with conn.transaction():
        await _lock_live_event(conn, event_id)
        cur = await conn.execute(_LOCK_ORDER, (order_id,))
        order_row = await cur.fetchone()
        status, expires_at = order_row[3], order_row[5]
        if status != "pending":
            raise _invalid_state()
        cur = await conn.execute("SELECT clock_timestamp()")
        (now,) = await cur.fetchone()
        if expires_at <= now:
            # Expire it here and COMMIT that; the 409 is raised after the block so raising
            # does not roll the expiry back.
            await expire_order(conn, order_id)
            expired = True
        elif not succeed:
            raise ApiError(402, "payment_declined", "The card was declined")
        else:
            cur = await conn.execute(_ITEMS_FOR_PAY, (order_id,))
            items = await cur.fetchall()
            for tt_id, qty, _price in items:  # ascending ticket-type id
                await conn.execute(_HOLD_TO_SOLD, (qty, qty, tt_id))
            cur = await conn.execute(_MARK_PAID, (now, SUCCESS_CARD[-4:], order_id))
            order_row = await cur.fetchone()
            await issue_tickets(
                conn, order_id, order_row[2], items,
                holder_email=user["email"], holder_email_key=email_key(user["email"]),
                holder_name=user["name"],
            )
            await conn.execute(
                _INSERT_LEDGER, (str(uuid.uuid4()), org_id, order_id, "payment", order_row[4])
            )
            payload = await order_with_tickets(conn, order_row)
            # The webhook event exists exactly when the payment commits (same transaction).
            await record_event(
                conn, org_id=org_id, event_type="order.paid", data={"order": payload["order"]},
                ticketing_event_id=event_id,  # recipients: owners' webhooks + leads of this event
            )
    if expired:
        raise _invalid_state()
    return JSONResponse(payload)


async def pay_order(request: Request) -> Response:
    """401 -> 404 -> 403 -> 400 -> 409/402, then one transaction under the order row lock."""
    user = await authenticate(request)
    order_id, org_id, event_id = await load_own_order(request, user)
    body = await read_json_object(request, PayBody)
    card = body.card_number
    if not isinstance(card, str) or card not in (SUCCESS_CARD, DECLINE_CARD):
        raise ApiError(400, "invalid_card", "The card number is not valid")
    succeed = card == SUCCESS_CARD
    return await with_deadlock_retry(
        request.app.state.pool, lambda conn: _pay(conn, order_id, org_id, event_id, user, succeed)
    )


# --- cancel -------------------------------------------------------------------------------------

_MARK_CANCELLED = f"""
UPDATE orders SET status = 'cancelled' WHERE id = %s AND status = 'pending'
RETURNING {ORDER_COLUMNS}
"""


async def _cancel(conn, order_id: str, event_id: str) -> Response:
    """One transaction. Lock order: event FOR SHARE -> order -> ticket types (ascending id)."""
    expired = False
    async with conn.transaction():
        await _lock_live_event(conn, event_id)
        cur = await conn.execute(_LOCK_ORDER, (order_id,))
        order_row = await cur.fetchone()
        status, expires_at = order_row[3], order_row[5]
        if status != "pending":
            raise _invalid_state()
        cur = await conn.execute("SELECT clock_timestamp()")
        (now,) = await cur.fetchone()
        if expires_at <= now:
            # Expire it and COMMIT that; the 409 is raised after the block.
            await expire_order(conn, order_id)
            expired = True
        else:
            cur = await conn.execute(_MARK_CANCELLED, (order_id,))
            order_row = await cur.fetchone()
            await release_order_holds(conn, order_id)  # ascending ticket-type id
            payload = await order_with_tickets(conn, order_row)
    if expired:
        raise _invalid_state()
    return JSONResponse({"order": payload["order"]})


async def cancel_order(request: Request) -> Response:
    """401 -> 404 -> 403 -> 409; any request body is ignored. Releases the hold at once."""
    user = await authenticate(request)
    order_id, _org_id, event_id = await load_own_order(request, user)
    return await with_deadlock_retry(
        request.app.state.pool, lambda conn: _cancel(conn, order_id, event_id)
    )


# Mounted under /api by app.routes (one `*ORDER_ROUTES,` line there).
ORDER_ROUTES = [
    Route("/events/{event_id}/orders", create_order, methods=["POST"]),
    Route("/orders/{order_id}", get_order, methods=["GET"]),
    Route("/orders/{order_id}/pay", pay_order, methods=["POST"]),
    Route("/orders/{order_id}/cancel", cancel_order, methods=["POST"]),
    Route("/orgs/{org_id}/ledger", org_ledger, methods=["GET"]),
    Route("/orgs/{org_id}/orders", org_orders, methods=["GET"]),
    Route("/me/orders", my_orders, methods=["GET"]),
    Route("/me/tickets", my_tickets, methods=["GET"]),
]
