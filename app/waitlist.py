"""Waitlist: positions, join/leave, and promotion of waiting users when inventory is released.

The release hook (shared rules, contract 9):

    await app.waitlist.on_inventory_released(conn, ticket_type_id, units)

Every release of inventory (refund, order cancel, expiry) calls it inside the releasing
transaction, AFTER decrementing the counters, with that ticket-type row still locked FOR NO KEY
UPDATE and the event row held FOR SHARE by the caller. So released units are offered to the
waitlist before any public order or CSV import can take that lock: no path commits a release
and promotes later. The hook never takes the event lock itself (that would invert the global
lock order: event before order and ticket types).

For each released unit, while someone is waiting: take the first entry (smallest seq), delete
it, and create for that user an order for 1 ticket of that type at the current price:
- price > 0: `pending`, holding the unit (`held = held + 1`) until clock_timestamp() +
  ORDER_HOLD_SECONDS;
- price 0: `paid` at once with its ticket issued (`sold = sold + 1`), as for any free order;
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
from app.webhooks.events import WAITLIST_PROMOTED, record_event


@lru_cache(maxsize=1)
def hold_seconds() -> int:
    """ORDER_HOLD_SECONDS, parsed with the same rule as app.config (default 600, at least 1)."""
    return _integer(os.environ, "ORDER_HOLD_SECONDS", default=600, minimum=1)


_TYPE_AND_EVENT = """
SELECT t.price_cents, t.quantity - t.sold - t.held, e.id, e.org_id,
       e.status = 'published' AND clock_timestamp() < e.starts_at
FROM ticket_types t JOIN events e ON e.id = t.event_id
WHERE t.id = %s
"""
_TAKE_FIRST = """
DELETE FROM waitlist_entries
WHERE id = (SELECT id FROM waitlist_entries WHERE ticket_type_id = %s ORDER BY seq LIMIT 1)
RETURNING user_id
"""
_USER = "SELECT email, name FROM users WHERE id = %s"
_HOLD_ONE = "UPDATE ticket_types SET held = held + 1 WHERE id = %s"
_SELL_ONE = "UPDATE ticket_types SET sold = sold + 1 WHERE id = %s"
_INSERT_PENDING = f"""
INSERT INTO orders (id, user_id, event_id, status, total_cents, expires_at)
VALUES (%s, %s, %s, 'pending', %s, clock_timestamp() + make_interval(secs => %s))
RETURNING {ORDER_COLUMNS}
"""
_INSERT_FREE = f"""
INSERT INTO orders (id, user_id, event_id, status, total_cents, paid_at)
VALUES (%s, %s, %s, 'paid', 0, clock_timestamp())
RETURNING {ORDER_COLUMNS}
"""
_INSERT_ITEM = (
    "INSERT INTO order_items (order_id, ticket_type_id, quantity, unit_price_cents) "
    "VALUES (%s, %s, 1, %s)"
)


async def on_inventory_released(conn: AsyncConnection, ticket_type_id: str, units: int) -> None:
    """Offer `units` released units of a ticket type to the waitlist, first come first served."""
    if units <= 0:
        return
    cur = await conn.execute(_TYPE_AND_EVENT, (ticket_type_id,))
    row = await cur.fetchone()
    if row is None:
        return
    price, remaining, event_id, org_id, open_for_promotion = row
    if not open_for_promotion:
        return
    for _ in range(min(units, remaining)):
        cur = await conn.execute(_TAKE_FIRST, (ticket_type_id,))
        taken = await cur.fetchone()
        if taken is None:
            return  # nobody (left) waiting: the units stay on public sale
        await _promote(conn, taken[0], ticket_type_id, event_id, org_id, price)


async def _promote(
    conn: AsyncConnection, user_id: str, ticket_type_id: str, event_id: str, org_id: str, price: int
) -> None:
    order_id = str(uuid.uuid4())
    if price == 0:
        await conn.execute(_SELL_ONE, (ticket_type_id,))
        cur = await conn.execute(_INSERT_FREE, (order_id, user_id, event_id))
    else:
        await conn.execute(_HOLD_ONE, (ticket_type_id,))
        cur = await conn.execute(
            _INSERT_PENDING, (order_id, user_id, event_id, price, hold_seconds())
        )
    order_row = await cur.fetchone()
    await conn.execute(_INSERT_ITEM, (order_id, ticket_type_id, price))
    if price == 0:
        cur = await conn.execute(_USER, (user_id,))
        email, name = await cur.fetchone()
        await issue_tickets(
            conn, order_id, event_id, [(ticket_type_id, 1, 0)],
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
