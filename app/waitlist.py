"""Waitlist: positions, join/leave, and promotion of waiting users when inventory is released.

The release hook (shared rules, contract 9):

    await app.waitlist.on_inventory_released(conn, ticket_type_id, units, seat_ids=None)

Every release of inventory (refund, order cancel, expiry) calls it inside the releasing
transaction, AFTER decrementing the counters, with that ticket-type row still locked FOR NO KEY
UPDATE and the event row held FOR SHARE by the caller. So released units are offered to the
waitlist before any public order or CSV import can take that lock: no path commits a release
and promotes later. The hook never takes the event lock itself (that would invert the global
lock order: event before order and ticket types).

For each released unit (seated types: each freed seat, in seat order), while someone is
waiting: take the first entry (smallest seq), delete it, and create for that user an order for
1 ticket of that type priced fresh by `app.pricing.quote_unit` (current price, fee and event tax
rate; never a promo), with the order's subtotal/fees/tax/total and the line's unit columns:
- total > 0: `pending`, holding the unit (`held = held + 1`) and, for a seated type, THAT seat
  (`app.seats.hold_seats`), until clock_timestamp() + ORDER_HOLD_SECONDS;
- total 0: `paid` at once with its ticket issued (`sold = sold + 1`, the seat sold), as for any
  free order;
then record `waitlist.promoted` with `{"order": order_json, "ticket_type_id": ...}`. Units
nobody is waiting for simply stay released, so they return to public sale only when the
waitlist is empty. Nothing is promoted when the event is not published (cancelled) or has
started; correctness against a concurrent event cancel comes from the caller's event lock,
not from this read.

Positions: 1 + the number of entries of the same ticket type with a smaller seq, so everyone
behind a leaver or a promoted user moves up.
"""

from __future__ import annotations

import os
import uuid
from functools import lru_cache

from psycopg import AsyncConnection

from app.config import _integer
from app.identity import email_key
from app.orders import ITEMS_OF_ORDER, ORDER_COLUMNS, issue_tickets, order_json
from app.pricing import UnitQuote, quote_unit
from app.seats import hold_seats, sell_seats
from app.webhooks.events import WAITLIST_PROMOTED, record_event


@lru_cache(maxsize=1)
def hold_seconds() -> int:
    """ORDER_HOLD_SECONDS, parsed with the same rule as app.config (default 600, at least 1)."""
    return _integer(os.environ, "ORDER_HOLD_SECONDS", default=600, minimum=1)


# Open for promotion: a published event not yet started AND the type inside its sales window
# (security audit 5: the same comparison as checkout, now < sales_start or now >= sales_end is
# closed), all against ONE clock reading. Closed -> nobody is promoted; the units stay in stock.
_TYPE_AND_EVENT = """
SELECT t.price_cents, t.fee_cents, e.tax_rate_bps, t.seated, t.quantity - t.sold - t.held,
       e.id, e.org_id,
       e.status = 'published' AND c.now < e.starts_at
       AND (t.sales_start IS NULL OR c.now >= t.sales_start)
       AND (t.sales_end IS NULL OR c.now < t.sales_end)
FROM ticket_types t JOIN events e ON e.id = t.event_id
CROSS JOIN (SELECT clock_timestamp() AS now) c
WHERE t.id = %s
"""
# The freed seats that are still available, in seat-map order (FIFO: first seat, first waiter),
# at most %s of them (min(units, remaining), the same bound as the unseated branch).
_FREED_SEATS = """
SELECT id FROM seats
WHERE ticket_type_id = %s AND id = ANY(%s) AND status = 'available'
ORDER BY seq
LIMIT %s
"""
# The first waiter, skipping the releasing order's own user(s) (security audit 6: they keep
# their entry and stay eligible on anyone else's release).
_TAKE_FIRST = """
DELETE FROM waitlist_entries
WHERE id = (SELECT id FROM waitlist_entries
            WHERE ticket_type_id = %s AND user_id <> ALL(%s::text[])
            ORDER BY seq LIMIT 1)
RETURNING user_id
"""
_USER = "SELECT email, name FROM users WHERE id = %s"
_HOLD_ONE = "UPDATE ticket_types SET held = held + 1 WHERE id = %s"
_SELL_ONE = "UPDATE ticket_types SET sold = sold + 1 WHERE id = %s"
_INSERT_PENDING = f"""
INSERT INTO orders (id, user_id, event_id, status, subtotal_cents, discount_cents, fees_cents,
                    tax_cents, total_cents, expires_at)
VALUES (%s, %s, %s, 'pending', %s, 0, %s, %s, %s,
        clock_timestamp() + make_interval(secs => %s))
RETURNING {ORDER_COLUMNS}
"""
_INSERT_FREE = f"""
INSERT INTO orders (id, user_id, event_id, status, subtotal_cents, discount_cents, fees_cents,
                    tax_cents, total_cents, paid_at)
VALUES (%s, %s, %s, 'paid', %s, 0, %s, %s, %s, clock_timestamp())
RETURNING {ORDER_COLUMNS}
"""
_INSERT_ITEM = """
INSERT INTO order_items (order_id, ticket_type_id, quantity, unit_price_cents,
                         unit_discount_cents, unit_fee_cents, unit_tax_cents)
VALUES (%s, %s, 1, %s, 0, %s, %s)
"""


async def on_inventory_released(
    conn: AsyncConnection,
    ticket_type_id: str,
    units: int,
    *,
    seat_ids: list[str] | None = None,
    skip_user_ids: list[str] | None = None,
) -> None:
    """Offer released inventory of a ticket type to the waitlist, first come first served.

    Unseated: `units` units, as before. Seated (Addendum B): `seat_ids` are the seats the caller
    has just freed; each one still available goes, in seat order, to the first waiter as an
    order holding THAT seat, at most min(units, remaining) seats (lowest seats first). Every
    promotion is priced fresh (`app.pricing.quote_unit`: current price, fee and tax rate, never
    a promo); a zero-total promotion is paid at once.
    """
    if units <= 0:
        return
    cur = await conn.execute(_TYPE_AND_EVENT, (ticket_type_id,))
    row = await cur.fetchone()
    if row is None:
        return
    price, fee, tax_rate_bps, seated, remaining, event_id, org_id, open_for_promotion = row
    if not open_for_promotion:
        return
    quote = quote_unit(price_cents=price, fee_cents=fee, tax_rate_bps=tax_rate_bps)
    if seated:
        if not seat_ids:
            return
        # Never more offers than released units or than the type's remaining capacity, even
        # if a caller passes extra seat ids (defensive; every caller passes len == units).
        cur = await conn.execute(
            _FREED_SEATS, (ticket_type_id, list(seat_ids), max(0, min(units, remaining)))
        )
        offers: list[str | None] = [r[0] for r in await cur.fetchall()]
    else:
        offers = [None] * min(units, remaining)
    for seat_id in offers:
        cur = await conn.execute(_TAKE_FIRST, (ticket_type_id, list(skip_user_ids or [])))
        taken = await cur.fetchone()
        if taken is None:
            return  # nobody (left) waiting: the units / seats stay on public sale
        await _promote(conn, taken[0], ticket_type_id, event_id, org_id, quote, seat_id)


async def _promote(
    conn: AsyncConnection,
    user_id: str,
    ticket_type_id: str,
    event_id: str,
    org_id: str,
    quote: UnitQuote,
    seat_id: str | None,
) -> None:
    order_id = str(uuid.uuid4())
    free = quote.total_cents == 0  # Addendum B: free only when the TOTAL is 0
    money = (quote.price_cents, quote.fee_cents, quote.tax_cents, quote.total_cents)
    if free:
        await conn.execute(_SELL_ONE, (ticket_type_id,))
        cur = await conn.execute(_INSERT_FREE, (order_id, user_id, event_id, *money))
    else:
        await conn.execute(_HOLD_ONE, (ticket_type_id,))
        cur = await conn.execute(
            _INSERT_PENDING, (order_id, user_id, event_id, *money, hold_seconds())
        )
    order_row = await cur.fetchone()
    await conn.execute(
        _INSERT_ITEM, (order_id, ticket_type_id, quote.price_cents, quote.fee_cents, quote.tax_cents)
    )
    if seat_id is not None:
        # The caller holds the ticket-type row lock (the only seat lock) and just freed it.
        if not await hold_seats(conn, ticket_type_id, [seat_id], order_id):
            raise RuntimeError("freed seat not available to its waitlist promotion")
        if free:
            await sell_seats(conn, order_id)
    if free:
        cur = await conn.execute(_USER, (user_id,))
        email, name = await cur.fetchone()
        await issue_tickets(
            conn, order_id, event_id,
            [(ticket_type_id, 1, quote.price_cents, 0, quote.fee_cents, quote.tax_cents)],
            holder_email=email, holder_email_key=email_key(email), holder_name=name,
        )
    cur = await conn.execute(ITEMS_OF_ORDER, (order_id,))
    items = await cur.fetchall()
    await record_event(
        conn,
        org_id=org_id,
        event_type=WAITLIST_PROMOTED,
        data={"order": order_json(order_row, items), "ticket_type_id": ticket_type_id},
        ticketing_event_id=event_id,
    )


# --- join / leave / position (called by app.routes.waitlist) -------------------------------

POSITION = """
SELECT count(*) FROM waitlist_entries
WHERE ticket_type_id = %s
  AND seq <= (SELECT seq FROM waitlist_entries WHERE ticket_type_id = %s AND user_id = %s)
"""
JOIN = """
INSERT INTO waitlist_entries (id, ticket_type_id, user_id) VALUES (%s, %s, %s)
ON CONFLICT (ticket_type_id, user_id) DO NOTHING
RETURNING id
"""
LEAVE = "DELETE FROM waitlist_entries WHERE ticket_type_id = %s AND user_id = %s RETURNING id"


async def position_of(conn: AsyncConnection, ticket_type_id: str, user_id: str) -> int:
    """1-based position, or 0 when the user is not on the list (one statement, one snapshot)."""
    cur = await conn.execute(POSITION, (ticket_type_id, ticket_type_id, user_id))
    (count,) = await cur.fetchone()
    return count
