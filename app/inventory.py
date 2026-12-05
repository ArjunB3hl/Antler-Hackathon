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
SELECT o.id FROM orders o
WHERE o.status = 'pending' AND o.expires_at <= clock_timestamp() {scope}
ORDER BY o.id
LIMIT %s
FOR NO KEY UPDATE OF o SKIP LOCKED
"""
_SCOPE_EVENT = "AND o.event_id = %s"
_SCOPE_TYPES = (
    "AND EXISTS (SELECT 1 FROM order_items i "
    "WHERE i.order_id = o.id AND i.ticket_type_id = ANY(%s))"
)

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
    conn: AsyncConnection,
    *,
    event_id: str | None = None,
    ticket_type_ids: list[str] | None = None,
    limit: int = 100,
) -> int:
    """Inside a transaction: expire up to `limit` pending orders past `expires_at`.

    Scope: every order, one event's orders, or the orders holding any of `ticket_type_ids`.
    Returns how many were expired; a caller that must reach every overdue hold loops until
    this returns less than `limit`. Rows another transaction holds (a pay or cancel in
    progress) are skipped, not waited on: that transaction judges expiry itself.
    """
    if ticket_type_ids is not None:
        cur = await conn.execute(_DUE.format(scope=_SCOPE_TYPES), (ticket_type_ids, limit))
    elif event_id is not None:
        cur = await conn.execute(_DUE.format(scope=_SCOPE_EVENT), (event_id, limit))
    else:
        cur = await conn.execute(_DUE.format(scope=""), (limit,))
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
