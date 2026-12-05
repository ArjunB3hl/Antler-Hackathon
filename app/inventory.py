"""Inventory release and order expiry: the only code that gives held units back.

`release_inventory` is the ONE function that decrements `held` when units are released
(expiry, order cancel, and later refunds and event cancellation). The waitlist slice will
make it promote waiting buyers first; nothing else may decrement `held` on release.

Lock order (global): idempotency advisory lock -> event row -> order row -> ticket-type
rows in ascending id. Exclusive row locks are FOR NO KEY UPDATE.
"""

from __future__ import annotations

from psycopg import AsyncConnection

_RELEASE = "UPDATE ticket_types SET held = held - %s WHERE id = %s"

_DUE = """
SELECT id FROM orders
WHERE status = 'pending' AND expires_at <= clock_timestamp() {scope}
ORDER BY id
LIMIT %s
FOR NO KEY UPDATE SKIP LOCKED
"""

_ITEMS_FOR_RELEASE = (
    "SELECT ticket_type_id, quantity FROM order_items WHERE order_id = %s ORDER BY ticket_type_id"
)

_MARK_EXPIRED = "UPDATE orders SET status = 'expired' WHERE id = %s AND status = 'pending'"

_MARK_EXPIRED_MANY = "UPDATE orders SET status = 'expired' WHERE id = ANY(%s) AND status = 'pending'"

_ITEMS_FOR_RELEASE_MANY = """
SELECT ticket_type_id, sum(quantity)::int FROM order_items
WHERE order_id = ANY(%s)
GROUP BY ticket_type_id
ORDER BY ticket_type_id
"""


async def release_inventory(conn: AsyncConnection, ticket_type_id: str, units: int) -> None:
    """Give `units` held units of a ticket type back. Caller holds the order row lock."""
    await conn.execute(_RELEASE, (units, ticket_type_id))


async def release_order_holds(conn: AsyncConnection, order_id: str) -> None:
    """Release every item of a pending order, in ascending ticket-type id."""
    cur = await conn.execute(_ITEMS_FOR_RELEASE, (order_id,))
    for ticket_type_id, quantity in await cur.fetchall():
        await release_inventory(conn, ticket_type_id, quantity)


async def expire_order(conn: AsyncConnection, order_id: str) -> None:
    """Mark a locked pending order expired and release its holds."""
    await conn.execute(_MARK_EXPIRED, (order_id,))
    await release_order_holds(conn, order_id)


async def expire_due_orders(
    conn: AsyncConnection, *, event_id: str | None = None, limit: int = 100
) -> int:
    """Inside a transaction: expire pending orders past `expires_at`. Returns how many.

    Rows another transaction holds (a pay or cancel in progress) are skipped, not waited on.
    """
    if event_id is None:
        cur = await conn.execute(_DUE.format(scope=""), (limit,))
    else:
        cur = await conn.execute(_DUE.format(scope="AND event_id = %s"), (event_id, limit))
    due = [row[0] for row in await cur.fetchall()]
    if not due:
        return 0
    # One release per ticket type across the whole batch, in ascending id: releasing order
    # by order would lock types out of global order (order 1 holds B, order 2 holds A) and
    # could deadlock with a create-order that locks A then B.
    await conn.execute(_MARK_EXPIRED_MANY, (due,))
    cur = await conn.execute(_ITEMS_FOR_RELEASE_MANY, (due,))
    for ticket_type_id, units in await cur.fetchall():
        await release_inventory(conn, ticket_type_id, units)
    return len(due)
