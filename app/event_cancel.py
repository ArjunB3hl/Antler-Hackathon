"""Event cancellation: the whole cascade, as one function inside the caller's transaction.

`cancel_event_cascade(conn, event_row)` is called with the event row already locked FOR NO KEY
UPDATE (after the caller's membership check) and the event known not to be cancelled. Every
path that touches an event's orders, tickets or inventory (create-order, pay, order cancel,
refund, waitlist join/leave, expiry) first takes that event row FOR SHARE, so by the time the
cascade holds its lock every in-flight release, promotion and payment has committed, and none
can start until the cascade commits and they see `cancelled`.

Lock order: event (caller) -> the event's orders in ascending id -> its ticket types in
ascending id -> tickets (taken by the set-based UPDATE). Every write below is a fresh
set-based statement keyed by the event, run after all those locks are held, never derived
from ids collected earlier (defence in depth against a promotion that slipped past):

1. void every ticket of the event that is not void yet (checked-in and complimentary tickets
   included), returning per order the summed `price_cents` of the tickets voided NOW;
2. every `paid` / `partially_refunded` order becomes `refunded`;
3. ONE `refund` ledger entry per such order whose tickets voided now had a price
   (amount > 0); tickets refunded earlier add nothing;
4. every `pending` order becomes `cancelled`;
5. the event's ticket types get `sold = 0, held = 0` (every ticket is void and no order is
   pending any more) WITHOUT calling the release hook: nobody is promoted;
6. the event's waitlist entries are deleted (under the ticket-type locks, so no later
   promotion can find one);
7. the event becomes `cancelled`;
8. webhook events: `order.refunded` (`{"order": ...}`) for each order moved to `refunded`
   here, then `event.cancelled` (`{"event": ...}`) last.

Steps 1-7 are a constant number of statements whatever the event's size. Step 8 calls
`record_event` once per refunded order (two statements each).
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from psycopg import AsyncConnection

from app.orders import ORDER_COLUMNS, order_json
from app.routes.events import EVENT_COLUMNS, event_json
from app.webhooks.events import EVENT_CANCELLED, ORDER_REFUNDED, record_event

_LOCK_ORDERS = "SELECT count(*) FROM (SELECT id FROM orders WHERE event_id = %s ORDER BY id FOR NO KEY UPDATE) o"
_LOCK_TYPES = (
    "SELECT count(*) FROM (SELECT id FROM ticket_types WHERE event_id = %s ORDER BY id "
    "FOR NO KEY UPDATE) t"
)
_VOID_ALL = """
WITH voided AS (
    UPDATE tickets SET status = 'void'
    WHERE event_id = %s AND status <> 'void'
    RETURNING order_id, price_cents
)
SELECT order_id, sum(price_cents)::bigint FROM voided
WHERE order_id IS NOT NULL
GROUP BY order_id
"""
_REFUND_PAID = f"""
UPDATE orders SET status = 'refunded'
WHERE event_id = %s AND status IN ('paid', 'partially_refunded')
RETURNING {ORDER_COLUMNS}
"""
_LEDGER = """
INSERT INTO ledger_entries (id, org_id, order_id, type, amount_cents)
SELECT gen_random_uuid()::text, %s, x.order_id, 'refund', x.amount
FROM unnest(%s::text[], %s::bigint[]) AS x(order_id, amount)
WHERE x.amount > 0
"""
_CANCEL_PENDING = "UPDATE orders SET status = 'cancelled' WHERE event_id = %s AND status = 'pending'"
_RESET_COUNTERS = "UPDATE ticket_types SET sold = 0, held = 0 WHERE event_id = %s"
_CLEAR_WAITLIST = """
DELETE FROM waitlist_entries w USING ticket_types t
WHERE w.ticket_type_id = t.id AND t.event_id = %s
"""
_MARK_CANCELLED = f"UPDATE events SET status = 'cancelled' WHERE id = %s RETURNING {EVENT_COLUMNS}"
_ITEMS_OF_ORDERS = """
SELECT i.order_id, i.ticket_type_id, i.quantity, i.unit_price_cents
FROM order_items i JOIN ticket_types t ON t.id = i.ticket_type_id
WHERE i.order_id = ANY(%s)
ORDER BY i.order_id, t.seq
"""


async def cancel_event_cascade(conn: AsyncConnection, event_row: tuple) -> dict[str, Any]:
    """Inside a transaction, the event row locked FOR NO KEY UPDATE. Returns the event JSON."""
    event_id, org_id = event_row[0], event_row[1]  # EVENT_COLUMNS: id, org_id, ...

    await conn.execute(_LOCK_ORDERS, (event_id,))
    await conn.execute(_LOCK_TYPES, (event_id,))

    cur = await conn.execute(_VOID_ALL, (event_id,))
    voided_now = {order_id: amount for order_id, amount in await cur.fetchall()}

    cur = await conn.execute(_REFUND_PAID, (event_id,))
    refunded_rows = await cur.fetchall()
    refunded_ids = [row[0] for row in refunded_rows]
    amounts = [voided_now.get(order_id, 0) for order_id in refunded_ids]
    if refunded_ids:
        await conn.execute(_LEDGER, (org_id, refunded_ids, amounts))

    await conn.execute(_CANCEL_PENDING, (event_id,))
    await conn.execute(_RESET_COUNTERS, (event_id,))
    await conn.execute(_CLEAR_WAITLIST, (event_id,))
    cur = await conn.execute(_MARK_CANCELLED, (event_id,))
    event = event_json(await cur.fetchone())

    if refunded_ids:
        cur = await conn.execute(_ITEMS_OF_ORDERS, (refunded_ids,))
        items: dict[str, list[tuple]] = defaultdict(list)
        for order_id, tt, qty, price in await cur.fetchall():
            items[order_id].append((tt, qty, price))
        for row in refunded_rows:
            await record_event(
                conn, org_id=org_id, event_type=ORDER_REFUNDED,
                data={"order": order_json(row, items[row[0]])},
                ticketing_event_id=event_id,
            )
    await record_event(
        conn, org_id=org_id, event_type=EVENT_CANCELLED, data={"event": event},
        ticketing_event_id=event_id,
    )
    return event
