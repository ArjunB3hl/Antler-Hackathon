"""Inventory release and order expiry: the only code that gives held units back.

`release_inventory` is the ONE function that decrements `held` when a pending order's units
are released (expiry and order cancel), and it hands them to `app.waitlist.on_inventory_released`
in the same transaction. Refunds and event cancellation keep their own counters (refunds call
the hook themselves; event cancel resets counters without it).

Public names and signatures here are FROZEN (others import them): `release_inventory`,
`release_order_holds`, `expire_order`, `expire_due_orders`, `expire_due_orders_of_event`,
`expire_due_holds_for`, `release_promo_redemptions`. Add, never rename, remove or change
parameters (`release_inventory` gained the keyword-only `seat_ids`; old calls still work).

Addendum B: a seated type's release frees exactly the given seats (`seat_ids`) with its
counter, and an unpaid order's promo redemption is released (row deleted, `redemptions - 1`)
by `release_promo_redemptions`, which `release_order_holds` and the expiry batch call BEFORE
any ticket type (promo rows come before ticket types in the lock order).

Lock order (global): idempotency advisory lock -> organization -> membership -> event row ->
order rows (ascending id) -> promo code rows (ascending id) -> ticket-type rows (ascending
id) -> ticket rows. Exclusive row locks are FOR NO KEY UPDATE. Seats have no lock of their
own: the seated ticket type's row lock covers them.
"""

from __future__ import annotations

import inspect

from psycopg import AsyncConnection

from app.seats import free_seats
from app.waitlist import on_inventory_released

# Until the waitlist hook takes `seat_ids` (refunds-waitlist lane), unseated releases call it
# exactly as before; a seated release needs the keyword.
_HOOK_TAKES_SEATS = "seat_ids" in inspect.signature(on_inventory_released).parameters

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
# types, or (Addendum B, B-PROMO-OVERDUE-EXPIRY) that redeemed the requested promo code of
# this event, so an expired hold on another type never answers a false
# promo_code_already_used / promo_code_exhausted. Locks are BLOCKING (taken in ascending id), so a hold another transaction is busy
# releasing is waited for instead of skipped; after the wait Postgres re-evaluates the WHERE
# clause, so an order that is no longer pending (paid, cancelled, expired) drops out.
_DUE_FOR_TYPES = """
SELECT o.id FROM orders o
WHERE o.status = 'pending' AND o.expires_at <= clock_timestamp()
  AND o.event_id = %(event_id)s
  AND (EXISTS (SELECT 1 FROM order_items i
               WHERE i.order_id = o.id AND i.ticket_type_id = ANY(%(types)s))
       OR o.promo_code_id IN (SELECT pc.id FROM promo_codes pc
                              WHERE pc.event_id = %(event_id)s AND pc.code = %(promo)s))
ORDER BY o.id
LIMIT %(limit)s
FOR NO KEY UPDATE OF o
"""

_LOCK_EVENT_SHARE = "SELECT status FROM events WHERE id = %s FOR SHARE"

_ITEMS_FOR_RELEASE = (
    "SELECT ticket_type_id, quantity FROM order_items WHERE order_id = %s ORDER BY ticket_type_id"
)

# RETURNING: holds are released only for orders this statement actually moved to expired.
_MARK_EXPIRED = (
    "UPDATE orders SET status = 'expired' WHERE id = %s AND status = 'pending' RETURNING id"
)

_MARK_EXPIRED_MANY = (
    "UPDATE orders SET status = 'expired' WHERE id = ANY(%s) AND status = 'pending' RETURNING id"
)

_SEATS_OF_ORDERS = """
SELECT ticket_type_id, array_agg(id ORDER BY seq) FROM seats
WHERE order_id = ANY(%s)
GROUP BY ticket_type_id
"""

# Promo redemptions of unpaid orders: lock the promo rows (ascending id), delete the
# redemptions, give each promo back one use per deleted row.
_PROMOS_OF_ORDERS = """
SELECT p.id FROM promo_codes p
WHERE p.id IN (SELECT o.promo_code_id FROM orders o WHERE o.id = ANY(%s) AND o.promo_code_id IS NOT NULL)
ORDER BY p.id
FOR NO KEY UPDATE OF p
"""
_DELETE_REDEMPTIONS = "DELETE FROM promo_redemptions WHERE order_id = ANY(%s) RETURNING promo_code_id"
_GIVE_BACK = "UPDATE promo_codes SET redemptions = redemptions - %s WHERE id = %s"

_ITEMS_FOR_RELEASE_MANY = """
SELECT ticket_type_id, sum(quantity)::int FROM order_items
WHERE order_id = ANY(%s)
GROUP BY ticket_type_id
ORDER BY ticket_type_id
"""


async def release_inventory(
    conn: AsyncConnection, ticket_type_id: str, units: int, *, seat_ids: list[str] | None = None,
    releasing_user_ids: list[str] | None = None,
) -> None:
    """Give `units` held units of a ticket type back, then offer them to the waitlist.

    Seated type: `seat_ids` (len == units) are the exact seats freed with the counter; the
    hook then offers those seats, in seat order. Unseated: `seat_ids` is None, as before.

    The caller holds the event row FOR SHARE (taken before the order lock) and the order row
    lock, inside one transaction for one event.

    Callers must not assume `held` is unchanged afterwards: the waitlist hook may create new
    holds for waiting buyers under the same ticket-type row lock.
    """
    await conn.execute(_RELEASE, (units, ticket_type_id))
    if seat_ids:
        await free_seats(conn, seat_ids)
        if _HOOK_TAKES_SEATS:
            await on_inventory_released(
                conn, ticket_type_id, units, seat_ids=seat_ids, skip_user_ids=releasing_user_ids
            )
        # else: the seats are simply available again until the waitlist lane lands seat_ids
        return
    # Still holding the ticket-type row lock (taken by the UPDATE) and, from the caller, the
    # event row FOR SHARE: released units go to waiting buyers before anyone else can take
    # them. The hook never takes the event lock itself.
    await on_inventory_released(conn, ticket_type_id, units, skip_user_ids=releasing_user_ids)


async def release_promo_redemptions(conn: AsyncConnection, order_ids: list[str]) -> None:
    """Release the promo redemptions of orders that expire or are cancelled UNPAID, in the
    transaction that changes their status. Never for refunds (a paid order keeps its use)."""
    if not order_ids:
        return
    cur = await conn.execute(_PROMOS_OF_ORDERS, (order_ids,))
    if not await cur.fetchall():
        return
    cur = await conn.execute(_DELETE_REDEMPTIONS, (order_ids,))
    released: dict[str, int] = {}
    for (promo_id,) in await cur.fetchall():
        released[promo_id] = released.get(promo_id, 0) + 1
    for promo_id in sorted(released):
        await conn.execute(_GIVE_BACK, (released[promo_id], promo_id))


# Security audit 6: a release never promotes the releasing order's own user (no hold renewed
# forever by cancel / expire + rejoin); they keep their entry for anyone else's release.
_USERS_OF_ORDERS = "SELECT DISTINCT user_id FROM orders WHERE id = ANY(%s) ORDER BY user_id"


async def _users_of_orders(conn: AsyncConnection, order_ids: list[str]) -> list[str]:
    cur = await conn.execute(_USERS_OF_ORDERS, (order_ids,))
    return [r[0] for r in await cur.fetchall()]


async def _seats_by_type(conn: AsyncConnection, order_ids: list[str]) -> dict[str, list[str]]:
    cur = await conn.execute(_SEATS_OF_ORDERS, (order_ids,))
    return {tt: list(ids) for tt, ids in await cur.fetchall()}


async def release_order_holds(conn: AsyncConnection, order_id: str) -> None:
    """Release every item of a pending order: its promo redemption first (lock order), then
    each ticket type in ascending id, with the exact seats of seated types."""
    await release_promo_redemptions(conn, [order_id])
    seats = await _seats_by_type(conn, [order_id])
    users = await _users_of_orders(conn, [order_id])
    cur = await conn.execute(_ITEMS_FOR_RELEASE, (order_id,))
    for ticket_type_id, quantity in await cur.fetchall():
        await release_inventory(conn, ticket_type_id, quantity, seat_ids=seats.get(ticket_type_id),
                                releasing_user_ids=users)


async def expire_order(conn: AsyncConnection, order_id: str) -> None:
    """Mark a locked pending order expired and release its holds (nothing if not pending)."""
    cur = await conn.execute(_MARK_EXPIRED, (order_id,))
    if await cur.fetchone() is None:
        return
    await release_order_holds(conn, order_id)


async def _event_open_for_expiry(conn: AsyncConnection, event_id: str) -> bool:
    """Take the event row FOR SHARE and re-read its status under that lock. A cancelled (or
    missing) event has nothing to expire: its cascade already settled every pending order."""
    cur = await conn.execute(_LOCK_EVENT_SHARE, (event_id,))
    row = await cur.fetchone()
    return row is not None and row[0] != "cancelled"


async def _expire_locked(conn: AsyncConnection, due: list[str]) -> int:
    if not due:
        return 0
    # One release per ticket type across the whole batch, in ascending id: releasing order
    # by order would lock types out of global order (order 1 holds B, order 2 holds A) and
    # could deadlock with a create-order that locks A then B.
    cur = await conn.execute(_MARK_EXPIRED_MANY, (due,))
    expired = [row[0] for row in await cur.fetchall()]
    if not expired:
        return 0
    await release_promo_redemptions(conn, expired)
    seats = await _seats_by_type(conn, expired)
    users = await _users_of_orders(conn, expired)
    cur = await conn.execute(_ITEMS_FOR_RELEASE_MANY, (expired,))
    for ticket_type_id, units in await cur.fetchall():
        await release_inventory(conn, ticket_type_id, units, seat_ids=seats.get(ticket_type_id),
                                releasing_user_ids=users)
    return len(expired)


async def expire_due_orders_of_event(conn: AsyncConnection, *, event_id: str, limit: int = 100) -> int:
    """Background sweep, inside a transaction: expire up to `limit` due pending orders of ONE
    event, taking the event row FOR SHARE first and skipping order rows other transactions
    hold (a pay or cancel holding one judges its expiry itself). Returns how many expired.
    """
    if not await _event_open_for_expiry(conn, event_id):
        return 0
    cur = await conn.execute(_DUE_OF_EVENT, (event_id, limit))
    return await _expire_locked(conn, [row[0] for row in await cur.fetchall()])


async def expire_due_holds_for(
    conn: AsyncConnection, *, event_id: str, ticket_type_ids: list[str], limit: int = 100,
    promo_code: str | None = None,
) -> int:
    """Create-order pre-step, inside a transaction: expire up to `limit` due pending orders of
    `event_id` holding any of `ticket_type_ids`, or that redeemed `promo_code` (upper case, as
    stored) of this event, waiting for rows other transactions hold.

    Returns how many were expired; the caller loops until this returns 0. Both the event and
    the types bind the query, so ids naming another event's ticket types touch nothing.
    """
    # Event row first, FOR SHARE (global lock order: event -> orders -> ticket types), so an
    # event-cancel cascade, which takes it FOR NO KEY UPDATE, never meets this half-way.
    if not await _event_open_for_expiry(conn, event_id):
        return 0
    cur = await conn.execute(_DUE_FOR_TYPES, {
        "event_id": event_id, "types": ticket_type_ids, "promo": promo_code, "limit": limit,
    })
    return await _expire_locked(conn, [row[0] for row in await cur.fetchall()])


async def expire_due_orders(conn: AsyncConnection, *, event_id: str, limit: int = 100) -> int:
    """Supported public name (door's CSV import calls it): the same as
    `expire_due_orders_of_event` -- event row FOR SHARE, then up to `limit` due pending orders
    of that ONE event, skipping rows another transaction holds. Returns how many expired."""
    return await expire_due_orders_of_event(conn, event_id=event_id, limit=limit)
