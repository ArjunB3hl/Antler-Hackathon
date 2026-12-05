"""Addendum B reserved seats: the per-seat truth for seated ticket types.

Seat rows (`seats`, migration 0019) change together with the ticket type's `held` / `sold`
counters, in one transaction. Every caller holds the seated ticket type's row FOR NO KEY
UPDATE (taken in the global lock order: event -> order -> promo code -> ticket types ascending);
that lock is the ONLY seat lock: no seat-row locks and no SKIP LOCKED. So two orders asking
for the same seat serialize on the ticket type, and the second sees the first one's result.

Statuses: `available` (order_id NULL), `held` (a pending order has it), `sold` (a paid order
has it). Labels are matched case-insensitively through `label_key` = casefold of the NFC label,
computed in Python (app.validation.seat_label_key; for ASCII the same as lower()), and returned
as created (NFC).
"""

from __future__ import annotations

from psycopg import AsyncConnection

from app.validation import seat_label_key

_RESOLVE = """
SELECT id, label, status FROM seats
WHERE ticket_type_id = %s AND label_key = ANY(%s)
ORDER BY seq
"""
_COUNT_AVAILABLE = """
SELECT count(*) FROM seats
WHERE ticket_type_id = %s AND id = ANY(%s) AND status = 'available'
"""
_HOLD = """
UPDATE seats SET status = 'held', order_id = %s
WHERE ticket_type_id = %s AND id = ANY(%s) AND status = 'available'
"""
_SELL = "UPDATE seats SET status = 'sold' WHERE order_id = %s AND status = 'held'"
_FREE = "UPDATE seats SET status = 'available', order_id = NULL WHERE id = ANY(%s)"
_OF_ORDER = """
SELECT ticket_type_id, id, label FROM seats WHERE order_id = %s ORDER BY seq
"""


def label_key(label: str) -> str:
    """How a seat label is matched (the stored `label_key`): app.validation.seat_label_key."""
    return seat_label_key(label)


async def resolve_seats(conn: AsyncConnection, ticket_type_id: str,
                        keys: list[str]) -> list[tuple[str, str, str]]:
    """(seat_id, label, status) for each seat of this type whose label_key is in `keys`, in
    seat order. `keys` are already label keys, distinct (checkout's Basket normalizes, sorts
    and refuses repeats before this runs), so they are bound as they are.

    Fewer rows than keys means an unknown label: the caller answers 400.
    """
    cur = await conn.execute(_RESOLVE, (ticket_type_id, keys))
    return [tuple(row) for row in await cur.fetchall()]


async def hold_seats(conn: AsyncConnection, ticket_type_id: str, seat_ids: list[str],
                     order_id: str) -> bool:
    """available -> held by `order_id`, for ALL of `seat_ids` or none (returns False, nothing
    changed). Caller holds the ticket type row lock, so the check and the write cannot be
    split by another order."""
    ids = sorted(set(seat_ids))
    cur = await conn.execute(_COUNT_AVAILABLE, (ticket_type_id, ids))
    (available,) = await cur.fetchone()
    if available != len(ids):
        return False
    await conn.execute(_HOLD, (order_id, ticket_type_id, ids))
    return True


async def sell_seats(conn: AsyncConnection, order_id: str) -> None:
    """held -> sold for every seat of the order (at payment; for a zero-total order at creation)."""
    await conn.execute(_SELL, (order_id,))


async def free_seats(conn: AsyncConnection, seat_ids: list[str]) -> None:
    """-> available, order_id NULL (expiry, unpaid cancel, refund, event cancel)."""
    if seat_ids:
        await conn.execute(_FREE, (sorted(set(seat_ids)),))


async def seats_of_order(conn: AsyncConnection, order_id: str) -> list[tuple[str, str, str]]:
    """(ticket_type_id, seat_id, label) of every seat the order holds or bought, in seat order."""
    cur = await conn.execute(_OF_ORDER, (order_id,))
    return [tuple(row) for row in await cur.fetchall()]
