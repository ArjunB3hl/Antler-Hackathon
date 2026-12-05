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
from app.pricing import quote_unit
from app.seats import hold_seats, label_key, resolve_seats, sell_seats
from app.orders import (
    ORDER_COLUMNS, ORDER_COLUMNS_O, ORDER_KEYS, issue_tickets, order_with_tickets,
    order_with_tickets_bytes,
)
from app.orgs import forbidden, not_found
from app.routes.ledger import org_ledger
from app.routes.order_lists import my_orders, my_tickets, org_orders
from app.validation import canonical_promo_code, is_well_formed_id, seat_label_text
from app.webhooks.events import record_event

EXPIRY_BATCH = 100


# A type's summed quantity is clamped here. Anything this large is over every max_per_order
# (at most 1,000), so it is refused with the same 400 max_per_order_exceeded as before; the
# clamp only keeps the sum and the idempotency fingerprint a bounded integer (two lines of
# 4,300 digits and 1 used to end in an unhandled error while fingerprinting).
MAX_TYPE_QUANTITY = 2_147_483_647
MAX_ORDER_SEATS = 5_000  # the most seats a ticket type can have (app.routes.events.MAX_SEATS)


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


def _seat_labels(value: list[str] | None) -> list[str] | None:
    """The labels in NFC (the shared rule, app.validation.seat_label_text)."""
    if value is None:
        return None
    if not value:
        raise ValueError("must hold at least one seat")
    out: list[str] = []
    for label in value:
        text = seat_label_text(label)
        if text is None:
            raise ValueError("seat labels are 1 to 10 letters, digits or hyphens")
        out.append(text)
    return out


class OrderLine(StrictBody):
    # Exactly one of `quantity` (unseated types) or `seats` (seated types, Addendum B).
    ticket_type_id: str
    quantity: Annotated[int, AfterValidator(_positive)] | None = None
    seats: Annotated[list[str], AfterValidator(_seat_labels)] | None = None


class CreateOrderBody(StrictBody):
    items: Annotated[list[OrderLine], AfterValidator(_non_empty)]
    promo_code: str | None = None




class Basket:
    """The canonical order request: per ticket type either a quantity or a set of seat keys,
    plus the upper-cased promo code. Its fingerprint ignores line order, the split of a type
    over several lines and the order of seats; a body without seats and without a promo code
    fingerprints exactly as before Addendum B, so older idempotency records still replay."""

    def __init__(self, event_id: str, body: CreateOrderBody) -> None:
        self.quantities: dict[str, int] = {}
        self.seats: dict[str, list[str]] = {}   # tt -> seat label keys, sorted
        self.duplicate_seat = False
        self.too_many_seats = False
        self.mixed = False
        seen_by_type: dict[str, set[str]] = {}
        for line in body.items:
            tt = line.ticket_type_id
            if (line.quantity is None) == (line.seats is None):
                self.mixed = True  # neither or both: 400 validation_error
                continue
            if line.quantity is not None:
                self.quantities[tt] = min(
                    self.quantities.get(tt, 0) + line.quantity, MAX_TYPE_QUANTITY)
            else:
                # The list keeps every key (fingerprint, duplicate handling); the set beside it
                # makes the membership test O(1), so a line of 100,000 labels stays linear.
                keys = self.seats.setdefault(tt, [])
                seen = seen_by_type.setdefault(tt, set())
                for label in line.seats:
                    key = label_key(label)
                    if key in seen:
                        self.duplicate_seat = True
                    seen.add(key)
                    keys.append(key)
        for keys in self.seats.values():
            # More labels than any ticket type can have seats cannot all exist: refused as a
            # held 400 before any row lock is taken or any seat is looked up.
            if len(keys) > MAX_ORDER_SEATS:
                self.too_many_seats = True
            keys.sort()
        if set(self.quantities) & set(self.seats):
            self.mixed = True
        # Only a valid code (the shared rule, app.validation.canonical_promo_code) is ever bound
        # as a query parameter (a NUL is refused by PostgreSQL: 500); anything else is simply
        # not a code: 400 invalid_promo_code. The fingerprint uses the canonical form, so the
        # composed and decomposed spelling of one code replay each other; an invalid code keeps
        # its plain upper case (unchanged for ASCII).
        self.promo_code: str | None = None
        self.lookup_code: str | None = None
        if body.promo_code is not None:
            self.lookup_code = canonical_promo_code(body.promo_code)
            self.promo_code = self.lookup_code or body.promo_code.upper()
        fingerprint: dict = {"event_id": event_id}
        if self.seats:
            items = [(tt, qty) for tt, qty in self.quantities.items()]
            items += [(tt, keys) for tt, keys in self.seats.items()]
            fingerprint["items"] = sorted(items, key=lambda item: item[0])
        else:
            fingerprint["items"] = sorted(self.quantities.items())
        if self.promo_code is not None:
            fingerprint["promo_code"] = self.promo_code
        self.fingerprint = idempotency.fingerprint(fingerprint)

    def type_ids(self) -> list[str]:
        return sorted(set(self.quantities) | set(self.seats))

    def units(self, tt: str) -> int:
        return self.quantities.get(tt) or len(self.seats.get(tt, ()))


def _sold_out() -> ApiError:
    return ApiError(409, "sold_out", "Not enough tickets left for this order")


def _sales_closed() -> ApiError:
    return ApiError(409, "sales_closed", "Sales are closed for a ticket type in this order")


def _validation(message: str) -> ApiError:
    return ApiError(400, "validation_error", message)


def _invalid_promo() -> ApiError:
    # One message for all four cases: unknown, inactive, outside its window, applies to nothing.
    return ApiError(400, "invalid_promo_code", "The promo code is not valid for this order")


_PUBLISHED_EVENT = "SELECT 1 FROM events WHERE id = %s AND status = 'published'"
_LOCK_EVENT_SHARE = (
    "SELECT org_id, starts_at, tax_rate_bps FROM events "
    "WHERE id = %s AND status = 'published' FOR SHARE"
)
# The promo row, locked after the event and before the ticket types (global lock order).
_LOCK_PROMO = """
SELECT id, discount_type, discount_value, max_redemptions, ticket_type_ids, starts_at,
       ends_at, active, redemptions
FROM promo_codes WHERE event_id = %s AND code = %s
FOR NO KEY UPDATE
"""
_ALREADY_REDEEMED = "SELECT 1 FROM promo_redemptions WHERE promo_code_id = %s AND user_id = %s"
_REDEEM = "INSERT INTO promo_redemptions (promo_code_id, user_id, order_id) VALUES (%s, %s, %s)"
_COUNT_REDEMPTION = "UPDATE promo_codes SET redemptions = redemptions + 1 WHERE id = %s"
_LOCK_TICKET_TYPES = """
SELECT id, price_cents, max_per_order, sales_start, sales_end, quantity - sold - held,
       fee_cents, seated
FROM ticket_types
WHERE event_id = %s AND id = ANY(%s)
ORDER BY id
FOR NO KEY UPDATE
"""
_HOLD = "UPDATE ticket_types SET held = held + %s WHERE id = %s"
_SELL = "UPDATE ticket_types SET sold = sold + %s WHERE id = %s"
_INSERT_ORDER = f"""
INSERT INTO orders (id, user_id, event_id, status, total_cents, expires_at, paid_at,
                    subtotal_cents, discount_cents, fees_cents, tax_cents, promo_code_id)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
RETURNING {ORDER_COLUMNS}
"""
_INSERT_ITEM = (
    "INSERT INTO order_items (order_id, ticket_type_id, quantity, unit_price_cents, "
    "unit_discount_cents, unit_fee_cents, unit_tax_cents) VALUES (%s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_ORDER_FOR_VIEW = f"""
SELECT {ORDER_COLUMNS_O}, e.org_id, e.team_id
FROM orders o JOIN events e ON e.id = o.event_id WHERE o.id = %s
"""


async def expire_overdue_holds(pool, event_id: str, ticket_type_ids: list[str], *,
                               promo_code: str | None = None) -> None:
    """Expire every overdue pending order of this event holding one of these types, or that
    redeemed `promo_code` (upper case) of this event (Addendum B: its redemption is released).

    Short batches, each its own transaction (rerun if chosen as a deadlock victim), until a
    batch finds none. The locks wait for a hold another request is busy releasing, so this
    request never sees a stale hold and answers a false sold_out.
    """

    async def batch(conn) -> int:
        async with conn.transaction():
            return await expire_due_holds_for(
                conn, event_id=event_id, ticket_type_ids=ticket_type_ids, limit=EXPIRY_BATCH,
                promo_code=promo_code,
            )

    while await with_deadlock_retry(pool, batch):
        pass


async def _place(
    conn, user, key: str, event_id: str, basket: Basket, hold_seconds: int,
) -> Response:
    """Step 6 as one transaction on `conn`; returns the 201 (or a replay).

    Order of checks (Addendum B, contract B4): 400 validation_error -> 400 invalid_promo_code
    -> 409 idempotency_conflict -> 409 sales_closed -> 409 sold_out / seat_unavailable ->
    409 promo_code_already_used -> 409 promo_code_exhausted; every check before any write,
    so a refused request changes no seat, counter or redemption.
    """
    async with conn.transaction():
        # a. Serialize requests with this key; re-check under the lock.
        await idempotency.lock(conn, user["id"], key)
        stored = await idempotency.lookup(conn, user["id"], key)
        conflict = False
        if stored is not None:
            if stored.fingerprint == basket.fingerprint:
                return stored.response()
            conflict = True

        # b. The event, shared with other orders, exclusive against cancel and edits.
        cur = await conn.execute(_LOCK_EVENT_SHARE, (event_id,))
        event = await cur.fetchone()
        if event is None:
            # The record was re-checked under the advisory lock in (a), so a same-key winner
            # is already replayed above and none can commit while the lock is held.
            raise not_found()
        org_id, starts_at, tax_rate_bps = event

        # c. The promo row (before the ticket types: lock order), then the ticket types,
        #    ascending id, one statement.
        promo = None
        if basket.lookup_code is not None:
            cur = await conn.execute(_LOCK_PROMO, (event_id, basket.lookup_code))
            promo = await cur.fetchone()
        ids = basket.type_ids()
        cur = await conn.execute(_LOCK_TICKET_TYPES, (event_id, ids))
        rows = await cur.fetchall()

        # d. 400 validation_error: foreign types, quantity vs seats, labels, max_per_order.
        if len(rows) != len(ids):
            raise _validation("A ticket type does not belong to this event")
        seat_rows: dict[str, list[tuple[str, str, str]]] = {}
        for tt_id, _price, max_per_order, _s, _e, _r, _fee, seated in rows:
            if seated != (tt_id in basket.seats):
                raise _validation(
                    "Send seats for a seated ticket type and quantity for any other"
                )
            if seated:
                found = await resolve_seats(conn, tt_id, basket.seats[tt_id])
                if len(found) != len(basket.seats[tt_id]):
                    raise _validation("A seat does not exist for this ticket type")
                seat_rows[tt_id] = found
            if basket.units(tt_id) > max_per_order:
                raise ApiError(
                    400, "max_per_order_exceeded",
                    "The quantity for a ticket type exceeds its max_per_order",
                )

        # e. 400 invalid_promo_code: unknown, inactive, outside its window, or no type of the
        #    order is eligible -- all with the same message.
        cur = await conn.execute("SELECT clock_timestamp()")
        (now,) = await cur.fetchone()
        eligible: set[str] = set()
        if basket.promo_code is not None:
            if promo is None:
                raise _invalid_promo()
            (_pid, _dtype, _dvalue, _max, promo_types, p_start, p_end, active, _used) = promo
            eligible = set(ids) if not promo_types else set(ids) & set(promo_types)
            if (
                not active
                or (p_start is not None and now < p_start)
                or (p_end is not None and now >= p_end)
                or not eligible
            ):
                raise _invalid_promo()

        # f. The 409s, in order.
        if conflict:
            raise idempotency.conflict()
        for _tt, _price, _max, sales_start, sales_end, *_ in rows:
            if (
                now >= starts_at
                or (sales_start is not None and now < sales_start)
                or (sales_end is not None and now >= sales_end)
            ):
                raise _sales_closed()
        for tt_id, _price, _max, _start, _end, remaining, _fee, seated in rows:
            if seated:
                if any(status != "available" for _sid, _label, status in seat_rows[tt_id]):
                    raise ApiError(409, "seat_unavailable", "A requested seat is not available")
            elif remaining < basket.units(tt_id):
                raise _sold_out()
        if promo is not None:
            promo_id, dtype, dvalue, max_redemptions, *_rest, used = promo
            cur = await conn.execute(_ALREADY_REDEEMED, (promo_id, user["id"]))
            if await cur.fetchone() is not None:
                raise ApiError(409, "promo_code_already_used",
                               "You have already used this promo code")
            if max_redemptions is not None and used >= max_redemptions:
                raise ApiError(409, "promo_code_exhausted", "This promo code has been used up")

        # g. Writes: price every unit once (app.pricing), store the quote on the order lines.
        items = []
        for tt_id, price, _max, _s, _e, _r, fee, _seated in rows:
            quote = quote_unit(
                price_cents=price, fee_cents=fee, tax_rate_bps=tax_rate_bps,
                discount_type=promo[1] if promo is not None else None,
                discount_value=promo[2] if promo is not None else None,
                eligible=tt_id in eligible,
            )
            items.append((tt_id, basket.units(tt_id), quote))
        subtotal = sum(qty * q.price_cents for _tt, qty, q in items)
        discount = sum(qty * q.discount_cents for _tt, qty, q in items)
        fees = sum(qty * q.fee_cents for _tt, qty, q in items)
        tax = sum(qty * q.tax_cents for _tt, qty, q in items)
        total = subtotal - discount + fees + tax
        free = total == 0  # a zero price with a fee is not free
        order_id = str(uuid.uuid4())
        cur = await conn.execute(
            _INSERT_ORDER,
            (
                order_id, user["id"], event_id,
                "paid" if free else "pending",
                total,
                None if free else now + timedelta(seconds=hold_seconds),
                now if free else None,
                subtotal, discount, fees, tax,
                promo[0] if promo is not None else None,
            ),
        )
        order_row = await cur.fetchone()
        if promo is not None:
            # One redemption per order, from the moment it is created (pending or paid).
            await conn.execute(_REDEEM, (promo[0], user["id"], order_id))
            await conn.execute(_COUNT_REDEMPTION, (promo[0],))
        for tt_id, qty, q in items:  # ascending ticket-type id
            await conn.execute(
                _INSERT_ITEM,
                (order_id, tt_id, qty, q.price_cents, q.discount_cents, q.fee_cents, q.tax_cents),
            )
            await conn.execute(_SELL if free else _HOLD, (qty, tt_id))
            if tt_id in seat_rows:
                held = await hold_seats(conn, tt_id, [sid for sid, *_ in seat_rows[tt_id]], order_id)
                assert held  # checked available under the same ticket-type lock in (f)
        buyer_key = email_key(user["email"])
        if free:
            # A zero total is paid at once: seats sold, tickets now, no ledger entry.
            await sell_seats(conn, order_id)
            await issue_tickets(
                conn, order_id, event_id,
                [(tt, qty, q.price_cents, q.discount_cents, q.fee_cents, q.tax_cents)
                 for tt, qty, q in items],
                holder_email=user["email"], holder_email_key=buyer_key,
                holder_name=user["name"],
            )
        payload = await order_with_tickets(conn, order_row, viewer_email_key=buyer_key)
        if free:
            # WEBHOOK (open, Fable/Arjun): does an order created `paid` at a zero total fire
            # order.paid? If yes: record_event(conn, org_id=org_id, event_type="order.paid",
            #                                  data={"order": payload["order"]})
            pass
        text = JSONResponse(payload).body.decode("utf-8")
        await idempotency.store(conn, user["id"], key, basket.fingerprint, 201, text, order_id)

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

    basket = Basket(event_id, body) if body is not None else None
    request_fingerprint = basket.fingerprint if basket is not None else b""
    # Body-shape errors the fingerprint cannot see (a line with neither or both of quantity /
    # seats is dropped from it; a repeated seat collapses) are held 400s, so such a body never
    # matches a stored record at any replay site (B-MIXED-LINE-REPLAY).
    if basket is not None and held_error is None:
        if basket.mixed:
            held_error = _validation(
                "Each line sends either quantity or seats, and a ticket type one of them")
        elif basket.duplicate_seat:
            held_error = _validation("The same seat appears twice in this order")
        elif basket.too_many_seats:
            held_error = _validation("A seat does not exist for this ticket type")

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
    assert key is not None and basket is not None
    if any(not is_well_formed_id(tt) for tt in basket.type_ids()):
        raise _validation("A ticket type does not belong to this event")

    # 6. Release every overdue hold on the requested types, so an already expired hold never
    #    causes a false sold_out or seat_unavailable (however many other overdue orders the
    #    event has). It also gives back the promo uses of those expired orders, and expires
    #    the overdue orders that redeemed the requested promo code on any other type.
    await expire_overdue_holds(pool, event_id, basket.type_ids(), promo_code=basket.lookup_code)

    return await with_deadlock_retry(
        pool, lambda conn: _place(conn, user, key, event_id, basket, hold_seconds),
    )


async def get_order(request: Request) -> Response:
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
                # Organizer view: codes as before (owners and staff covering the event).
                payload = await order_with_tickets_bytes(
                    conn, order_row, viewer_is_org_member=True)
            else:
                # Buyer view (Addendum B): every ticket of the order, `code` only on those the
                # buyer still holds; a ticket passed on shows its new holder_email, no code.
                payload = await order_with_tickets_bytes(
                    conn, order_row, viewer_email_key=email_key(user["email"])
                )
    return Response(payload, 200, media_type="application/json")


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
# The quote stored at creation: payment and tickets use it, nothing is re-priced.
_ITEMS_FOR_PAY = (
    "SELECT ticket_type_id, quantity, unit_price_cents, unit_discount_cents, unit_fee_cents, "
    "unit_tax_cents FROM order_items WHERE order_id = %s ORDER BY ticket_type_id"
)
_HOLD_TO_SOLD = "UPDATE ticket_types SET held = held - %s, sold = sold + %s WHERE id = %s"
_MARK_PAID = f"""
UPDATE orders SET status = 'paid', paid_at = %s, card_last4 = %s
WHERE id = %s
RETURNING {ORDER_COLUMNS}
"""
_INSERT_LEDGER = (
    "INSERT INTO ledger_entries (id, org_id, order_id, type, amount_cents, fee_cents, tax_cents) "
    "VALUES (%s, %s, %s, 'payment', %s, %s, %s)"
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
            for tt_id, qty, *_quote in items:  # ascending ticket-type id
                await conn.execute(_HOLD_TO_SOLD, (qty, qty, tt_id))
            await sell_seats(conn, order_id)
            cur = await conn.execute(_MARK_PAID, (now, SUCCESS_CARD[-4:], order_id))
            order_row = await cur.fetchone()
            await issue_tickets(
                conn, order_id, order_row[2], items,
                holder_email=user["email"], holder_email_key=email_key(user["email"]),
                holder_name=user["name"],
            )
            # The payment is the stored total_cents (Addendum B: never re-priced).
            o = dict(zip(ORDER_KEYS, order_row))
            await conn.execute(
                _INSERT_LEDGER,
                (str(uuid.uuid4()), org_id, order_id, o["total_cents"], o["fees_cents"],
                 o["tax_cents"]),
            )
            payload = await order_with_tickets(
                conn, order_row, viewer_email_key=email_key(user["email"])
            )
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
            # Promo redemption, then ticket types ascending with their exact seats.
            await release_order_holds(conn, order_id)
            payload = await order_with_tickets(conn, order_row)  # pending: no tickets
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
