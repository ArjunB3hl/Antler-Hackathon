"""Order and ticket serializers and loaders, shared by every order route."""

from __future__ import annotations

import secrets
import uuid
from typing import Any

from psycopg import AsyncConnection

from app.http import format_timestamp

ORDER_COLUMNS = (
    "id, user_id, event_id, status, total_cents, expires_at, card_last4, paid_at, created_at"
)
_ORDER_KEYS = tuple(c.strip() for c in ORDER_COLUMNS.split(","))
# The same columns qualified with `o.`, for queries that join orders to events.
ORDER_COLUMNS_O = ", ".join(f"o.{c}" for c in _ORDER_KEYS)

TICKET_COLUMNS = (
    "id, order_id, event_id, ticket_type_id, holder_email, holder_name, code, status, "
    "price_cents, checked_in_at, created_at"
)
_TICKET_KEYS = tuple(c.strip() for c in TICKET_COLUMNS.split(","))


def _ts(value) -> str | None:
    return format_timestamp(value) if value is not None else None


def order_json(row: tuple, items: list[tuple]) -> dict[str, Any]:
    """The only serializer for orders. `items` rows: (ticket_type_id, quantity, unit_price_cents)."""
    o = dict(zip(_ORDER_KEYS, row))
    return {
        "id": o["id"],
        "user_id": o["user_id"],
        "event_id": o["event_id"],
        "status": o["status"],
        "items": [
            {"ticket_type_id": tt, "quantity": qty, "unit_price_cents": price}
            for tt, qty, price in items
        ],
        "total_cents": o["total_cents"],
        "expires_at": _ts(o["expires_at"]),
        "card_last4": o["card_last4"],
        "paid_at": _ts(o["paid_at"]),
        "created_at": format_timestamp(o["created_at"]),
    }


def ticket_json(row: tuple) -> dict[str, Any]:
    """The only serializer for tickets."""
    t = dict(zip(_TICKET_KEYS, row))
    return {
        "id": t["id"],
        "order_id": t["order_id"],
        "event_id": t["event_id"],
        "ticket_type_id": t["ticket_type_id"],
        "holder_email": t["holder_email"],
        "holder_name": t["holder_name"],
        "code": t["code"],
        "status": t["status"],
        "price_cents": t["price_cents"],
        "checked_in_at": _ts(t["checked_in_at"]),
        "created_at": format_timestamp(t["created_at"]),
    }


# Items are listed in ticket-type creation order.
ITEMS_OF_ORDER = (
    "SELECT i.ticket_type_id, i.quantity, i.unit_price_cents FROM order_items i "
    "JOIN ticket_types t ON t.id = i.ticket_type_id WHERE i.order_id = %s ORDER BY t.seq"
)
_TICKETS = f"SELECT {TICKET_COLUMNS} FROM tickets WHERE order_id = %s ORDER BY seq"


async def order_with_tickets(conn: AsyncConnection, order_row: tuple) -> dict[str, Any]:
    """`{order, tickets}` for an order row already loaded with ORDER_COLUMNS."""
    order_id = order_row[0]
    cur = await conn.execute(ITEMS_OF_ORDER, (order_id,))
    items = await cur.fetchall()
    cur = await conn.execute(_TICKETS, (order_id,))
    tickets = await cur.fetchall()
    return {"order": order_json(order_row, items), "tickets": [ticket_json(t) for t in tickets]}


_INSERT_TICKET = """
INSERT INTO tickets (id, order_id, event_id, ticket_type_id, holder_email, holder_email_key,
                     holder_name, code, price_cents)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
"""


async def issue_tickets(
    conn: AsyncConnection,
    order_id: str,
    event_id: str,
    items: list[tuple[str, int, int]],
    *,
    holder_email: str,
    holder_email_key: str,
    holder_name: str,
) -> None:
    """One ticket per unit. `items`: (ticket_type_id, quantity, unit_price_cents).

    Codes are `secrets.token_urlsafe(24)`: 192 random bits, 32 characters, never sequential.
    """
    for ticket_type_id, quantity, price in items:
        for _ in range(quantity):
            await conn.execute(
                _INSERT_TICKET,
                (
                    str(uuid.uuid4()), order_id, event_id, ticket_type_id, holder_email,
                    holder_email_key, holder_name, secrets.token_urlsafe(24), price,
                ),
            )
