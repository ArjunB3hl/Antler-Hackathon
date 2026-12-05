"""Waitlist: positions and promotion of waiting users when inventory is released.

`on_inventory_released(conn, ticket_type_id, units)` is the release hook (shared rules,
contract 9). Every release of inventory (refund, order cancel, expiry) calls it inside the
releasing transaction, with the ticket-type row already locked FOR NO KEY UPDATE and its
counters already decremented.

Piece 1 (refunds) ships this hook as a no-op; piece 2 (waitlist) fills it in.
"""

from __future__ import annotations

from psycopg import AsyncConnection


async def on_inventory_released(conn: AsyncConnection, ticket_type_id: str, units: int) -> None:
    """Offer `units` released units of a ticket type to the waitlist, first come first served."""
    return None
