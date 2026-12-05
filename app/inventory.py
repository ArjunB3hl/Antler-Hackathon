"""Inventory release and order expiry: the only code that gives held units back.

`release_inventory` is the ONE function that decrements `held` when units are released
(expiry, order cancel, and later refunds and event cancellation). The waitlist slice will
make it promote waiting buyers first; nothing else may decrement `held` on release.

Lock order (global): idempotency advisory lock -> organization -> membership -> event row ->
order rows (ascending id) -> ticket-type rows (ascending id) -> ticket rows. Exclusive row
locks are FOR NO KEY UPDATE.
"""

from __future__ import annotations

from psycopg import AsyncConnection

_RELEASE = "UPDATE ticket_types SET held = held - %s WHERE id = %s"

# Background sweep, one event per transaction; rows another transaction holds are skipped,
# not waited on (a pay or cancel holding one judges its expiry itself).
_DUE_OF_EVENT = """
SELECT o.id FROM orders o
WHERE o.status = 'pending' AND o.expires_at <= clock_timestamp() AND o.event_id = %s
ORDER BY o.id
LIMIT %s
FOR NO KEY UPDATE OF o SKIP LOCKED
"""

# Request-scoped reconciliation: the due orders of ONE event that hold any of the requested
# types. Locks are BLOCKING (taken in ascending id), so a hold another transaction is busy
# releasing is waited for instead of skipped; after the wait Postgres re-evaluates the WHERE
# clause, so an order that is no longer pending (paid, cancelled, expired) drops out.
_DUE_FOR_TYPES = """
SELECT o.id FROM orders o
WHERE o.status = 'pending' AND o.expires_at <= clock_timestamp()
  AND o.event_id = %s
  AND EXISTS (SELECT 1 FROM order_items i
              WHERE i.order_id = o.id AND i.ticket_type_id = ANY(%s))
ORDER BY o.id
LIMIT %s
FOR NO KEY UPDATE OF o
"""

_LOCK_EVENT_SHARE = "SELECT 1 FROM events WHERE id = %s FOR SHARE"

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
    """Give `units` held units of a ticket type back. Caller holds the order row lock.

    Callers must not assume `held` is unchanged afterwards: the waitlist hook may create new
    holds for waiting buyers under the same ticket-type row lock.
    """
    await conn.execute(_RELEASE, (units, ticket_type_id))
    # WAITLIST: await on_inventory_released(conn, ticket_type_id, units)


async def release_order_holds(conn: AsyncConnection, order_id: str) -> None:
    """Release every item of a pending order, in ascending ticket-type id."""
    cur = await conn.execute(_ITEMS_FOR_RELEASE, (order_id,))
    for ticket_type_id, quantity in await cur.fetchall():
        await release_inventory(conn, ticket_type_id, quantity)


async def expire_order(conn: AsyncConnection, order_id: str) -> None:
    """Mark a locked pending order expired and release its holds."""
    await conn.execute(_MARK_EXPIRED, (order_id,))
    await release_order_holds(conn, order_id)


async def _expire_locked(conn: AsyncConnection, due: list[str]) -> int:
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


async def expire_due_orders_of_event(conn: AsyncConnection, *, event_id: str, limit: int = 100) -> int:
    """Background sweep, inside a transaction: expire up to `limit` due pending orders of ONE
    event, taking the event row FOR SHARE first and skipping order rows other transactions
    hold (a pay or cancel holding one judges its expiry itself). Returns how many expired.
    """
    await conn.execute(_LOCK_EVENT_SHARE, (event_id,))
    cur = await conn.execute(_DUE_OF_EVENT, (event_id, limit))
    return await _expire_locked(conn, [row[0] for row in await cur.fetchall()])


async def expire_due_holds_for(
    conn: AsyncConnection, *, event_id: str, ticket_type_ids: list[str], limit: int = 100
) -> int:
    """Create-order pre-step, inside a transaction: expire up to `limit` due pending orders of
    `event_id` holding any of `ticket_type_ids`, waiting for rows other transactions hold.

    Returns how many were expired; the caller loops until this returns 0. Both the event and
    the types bind the query, so ids naming another event's ticket types touch nothing.
    """
    # Event row first, FOR SHARE (global lock order: event -> orders -> ticket types), so an
    # event-cancel cascade, which takes it FOR NO KEY UPDATE, never meets this half-way.
    await conn.execute(_LOCK_EVENT_SHARE, (event_id,))
    cur = await conn.execute(_DUE_FOR_TYPES, (event_id, ticket_type_ids, limit))
    return await _expire_locked(conn, [row[0] for row in await cur.fetchall()])
