"""Order and ticket serializers and loaders, shared by every order route."""

from __future__ import annotations

import json
import secrets
import uuid
from typing import Any

from psycopg import AsyncConnection

from app.http import format_timestamp

# Positions 0-8 are unchanged since slice 3 (other modules index them, e.g. status = [3]);
# Addendum B appends the money columns and the promo code. The promo code is a correlated
# subquery on the unqualified `promo_code_id`, so the same text works in SELECT ... FROM
# orders [o], in UPDATE/INSERT ... RETURNING, and in joins with tables that have no
# `promo_code_id` column (events, ledger_entries).
_ORDER_PLAIN = (
    "id", "user_id", "event_id", "status", "total_cents", "expires_at", "card_last4",
    "paid_at", "created_at", "subtotal_cents", "discount_cents", "fees_cents", "tax_cents",
)
_PROMO_CODE_EXPR = "(SELECT pc.code FROM promo_codes pc WHERE pc.id = promo_code_id)"
ORDER_COLUMNS = ", ".join(_ORDER_PLAIN) + f", {_PROMO_CODE_EXPR}"
ORDER_KEYS = (*_ORDER_PLAIN, "promo_code")
_ORDER_KEYS = ORDER_KEYS
# The same columns qualified with `o.`, for queries that join orders to events.
ORDER_COLUMNS_O = ", ".join(f"o.{c}" for c in _ORDER_PLAIN) + f", {_PROMO_CODE_EXPR}"

# Positions 0-10 unchanged; Addendum B appends money, seat and transfer columns, and the
# holder's email key (internal: decides who may see `code`, never serialized).
TICKET_COLUMNS = (
    "id, order_id, event_id, ticket_type_id, holder_email, holder_name, code, status, "
    "price_cents, checked_in_at, created_at, price_paid_cents, fee_cents, tax_cents, "
    "refunded_cents, seat_label, transfer_count, holder_email_key"
)
_TICKET_KEYS = tuple(c.strip() for c in TICKET_COLUMNS.split(","))
_HOLDER_KEY_INDEX = _TICKET_KEYS.index("holder_email_key")


def _ts(value) -> str | None:
    return format_timestamp(value) if value is not None else None


def _item_json(item: tuple) -> dict[str, Any]:
    # (ticket_type_id, quantity, unit_price_cents[, unit_discount, unit_fee, unit_tax, seats])
    tt, qty, price = item[0], item[1], item[2]
    extra = tuple(item[3:7])
    discount, fee, tax, seats = extra + (0, 0, 0, None)[len(extra):]
    return {
        "ticket_type_id": tt,
        "quantity": qty,
        "unit_price_cents": price,
        "unit_discount_cents": discount,
        "unit_fee_cents": fee,
        "unit_tax_cents": tax,
        "seats": list(seats) if seats else None,
    }


def order_json(row: tuple, items: list[tuple]) -> dict[str, Any]:
    """The only serializer for orders. `items` rows: (ticket_type_id, quantity,
    unit_price_cents[, unit_discount_cents, unit_fee_cents, unit_tax_cents, seat labels])."""
    o = dict(zip(_ORDER_KEYS, row))
    total = o["total_cents"]
    subtotal = o.get("subtotal_cents")
    return {
        "id": o["id"],
        "user_id": o["user_id"],
        "event_id": o["event_id"],
        "status": o["status"],
        "items": [_item_json(item) for item in items],
        "subtotal_cents": int(subtotal) if subtotal is not None else total,
        "discount_cents": int(o.get("discount_cents") or 0),
        "fees_cents": int(o.get("fees_cents") or 0),
        "tax_cents": int(o.get("tax_cents") or 0),
        "promo_code": o.get("promo_code"),
        "total_cents": total,
        "expires_at": _ts(o["expires_at"]),
        "card_last4": o["card_last4"],
        "paid_at": _ts(o["paid_at"]),
        "created_at": format_timestamp(o["created_at"]),
    }


def may_see_code(ticket_holder_email_key: str, *, viewer_email_key: str | None = None,
                 viewer_is_org_member: bool = False) -> bool:
    """The ONE ticket-code disclosure policy (Addendum B): the current holder, or an org owner
    or staff member acting through an organizer route for an event they cover. Never webhooks.
    A buyer who passed a ticket on is no longer its holder and does not see its code."""
    if viewer_is_org_member:
        return True
    return viewer_email_key is not None and viewer_email_key == ticket_holder_email_key


def ticket_holder_key(row: tuple) -> str:
    """The holder's email key of a row selected with TICKET_COLUMNS (for may_see_code)."""
    return row[_HOLDER_KEY_INDEX]


def ticket_json(row: tuple, *, include_code: bool) -> dict[str, Any]:
    """The only serializer for tickets. The `code` KEY is omitted when include_code is False;
    decide include_code with may_see_code."""
    t = dict(zip(_TICKET_KEYS, row))
    body: dict[str, Any] = {
        "id": t["id"],
        "order_id": t["order_id"],
        "event_id": t["event_id"],
        "ticket_type_id": t["ticket_type_id"],
        "holder_email": t["holder_email"],
        "holder_name": t["holder_name"],
        "code": t["code"],
        "status": t["status"],
        "price_cents": t["price_cents"],
        "price_paid_cents": t["price_paid_cents"],
        "fee_cents": t["fee_cents"],
        "tax_cents": t["tax_cents"],
        "refunded_cents": t["refunded_cents"],
        "seat": t["seat_label"],
        "transfer_count": t["transfer_count"],
        "checked_in_at": _ts(t["checked_in_at"]),
        "created_at": format_timestamp(t["created_at"]),
    }
    if not include_code:
        del body["code"]
    return body


# The seat labels of one order line, in seat order: from its tickets once issued (they keep
# their seat after a refund frees it), else from the seats it holds; NULL for unseated types.
ITEM_SEATS_SQL = """
CASE WHEN t.seated THEN coalesce(
    (SELECT array_agg(k.seat_label ORDER BY s.seq) FROM tickets k JOIN seats s ON s.id = k.seat_id
     WHERE k.order_id = i.order_id AND k.ticket_type_id = i.ticket_type_id),
    (SELECT array_agg(s.label ORDER BY s.seq) FROM seats s
     WHERE s.order_id = i.order_id AND s.ticket_type_id = i.ticket_type_id))
END
"""
# Items are listed in ticket-type creation order.
ITEMS_OF_ORDER = (
    "SELECT i.ticket_type_id, i.quantity, i.unit_price_cents, i.unit_discount_cents, "
    f"i.unit_fee_cents, i.unit_tax_cents, {ITEM_SEATS_SQL} FROM order_items i "
    "JOIN ticket_types t ON t.id = i.ticket_type_id WHERE i.order_id = %s ORDER BY t.seq"
)
_TICKETS = f"SELECT {TICKET_COLUMNS} FROM tickets WHERE order_id = %s ORDER BY seq"


async def order_with_tickets(
    conn: AsyncConnection, order_row: tuple, *, viewer_email_key: str | None = None,
    viewer_is_org_member: bool = False,
) -> dict[str, Any]:
    """`{order, tickets}` for an order row already loaded with ORDER_COLUMNS.

    Every ticket of the order is listed; `code` only where may_see_code allows it: for the
    buyer (pass `viewer_email_key`), on tickets they still hold; for an org member viewing
    through an organizer route (`viewer_is_org_member=True`), on all of them. Neither ->
    no codes (fail closed).
    """
    order_id = order_row[0]
    cur = await conn.execute(ITEMS_OF_ORDER, (order_id,))
    items = await cur.fetchall()
    cur = await conn.execute(_TICKETS, (order_id,))
    tickets = await cur.fetchall()
    return {
        "order": order_json(order_row, items),
        "tickets": [
            ticket_json(t, include_code=may_see_code(
                ticket_holder_key(t), viewer_email_key=viewer_email_key,
                viewer_is_org_member=viewer_is_org_member))
            for t in tickets
        ],
    }


# --- large orders: tickets serialized batch by batch (security audit, finding 1) -----------
#
# An order may hold up to 1,000 tickets per ticket type over any number of types, and the buyer
# always gets every ticket. Reading them all into rows, then dicts, then one JSON text held
# several copies of the largest order in the worker at once. These helpers read the tickets
# through a server-side cursor TICKET_READ_BATCH at a time and keep only the finished JSON
# bytes, yielding to the event loop between batches, so the worker's extra memory is about the
# size of the response and other requests are served while a large order is being read.

TICKET_READ_BATCH = 1_000
_TICKETS_OF_ORDERS_SEQ = f"SELECT {TICKET_COLUMNS} FROM tickets WHERE order_id = ANY(%s) ORDER BY seq"


def json_bytes(value: Any) -> bytes:
    """Exactly the bytes starlette's JSONResponse would send for `value`."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, indent=None,
                      separators=(",", ":")).encode("utf-8")


async def tickets_json_by_order(
    conn: AsyncConnection, order_ids: list[str], *, viewer_email_key: str | None = None,
    viewer_is_org_member: bool = False,
) -> dict[str, bytearray]:
    """For each order id that has tickets: its ticket objects as JSON, comma-joined (the inside
    of the `tickets` array), in ticket order. Must run inside a transaction (server-side cursor).
    `code` is shown exactly as in order_with_tickets (may_see_code)."""
    out: dict[str, bytearray] = {}
    if not order_ids:
        return out
    async with conn.cursor(name=f"tix_{uuid.uuid4().hex}") as cur:
        await cur.execute(_TICKETS_OF_ORDERS_SEQ, (list(order_ids),))
        while True:
            rows = await cur.fetchmany(TICKET_READ_BATCH)
            if not rows:
                break
            for t in rows:
                buf = out.get(t[1])  # TICKET_COLUMNS: order_id second
                if buf is None:
                    buf = out[t[1]] = bytearray()
                else:
                    buf += b","
                buf += json_bytes(ticket_json(t, include_code=may_see_code(
                    ticket_holder_key(t), viewer_email_key=viewer_email_key,
                    viewer_is_org_member=viewer_is_org_member)))
    return out


async def order_with_tickets_bytes(
    conn: AsyncConnection, order_row: tuple, *, viewer_email_key: str | None = None,
    viewer_is_org_member: bool = False,
) -> bytes:
    """The JSON bytes of order_with_tickets' `{order, tickets}`, byte for byte, built without
    holding the ticket rows (see above). Must run inside a transaction."""
    order_id = order_row[0]
    cur = await conn.execute(ITEMS_OF_ORDER, (order_id,))
    order = order_json(order_row, await cur.fetchall())
    tickets = await tickets_json_by_order(
        conn, [order_id], viewer_email_key=viewer_email_key,
        viewer_is_org_member=viewer_is_org_member)
    body = bytearray(b'{"order":')
    body += json_bytes(order)
    body += b',"tickets":['
    body += tickets.pop(order_id, b"")
    body += b"]}"
    return bytes(body)


_INSERT_TICKET = """
INSERT INTO tickets (id, order_id, event_id, ticket_type_id, holder_email, holder_email_key,
                     holder_name, code, price_cents, price_paid_cents, fee_cents, tax_cents,
                     seat_id, seat_label)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""
_SEATS_OF_ORDER = "SELECT ticket_type_id, id, label FROM seats WHERE order_id = %s ORDER BY seq"
TICKET_INSERT_BATCH = 500


async def issue_tickets(
    conn: AsyncConnection,
    order_id: str,
    event_id: str,
    items: list[tuple],
    *,
    holder_email: str,
    holder_email_key: str,
    holder_name: str,
) -> None:
    """One ticket per unit. `items`: (ticket_type_id, quantity, unit_price_cents[,
    unit_discount_cents, unit_fee_cents, unit_tax_cents]) -- the order line's stored quote;
    a 3-tuple means no discount, fee or tax. Each ticket stores its list price, price paid,
    fee and tax, which never change afterwards. Tickets of a seated type take the order's
    seats of that type, one each, in seat order.

    Codes are `secrets.token_urlsafe(24)`: 192 random bits, 32 characters, never sequential.
    """
    cur = await conn.execute(_SEATS_OF_ORDER, (order_id,))
    seats: dict[str, list[tuple[str, str]]] = {}
    for tt, seat_id, label in await cur.fetchall():
        seats.setdefault(tt, []).append((seat_id, label))
    # Batched: one pipeline round trip per TICKET_INSERT_BATCH rows, not one per ticket, so the
    # time the transaction holds the event and ticket-type locks does not grow with a network
    # round trip per unit. Rows are sent in order, so `seq` keeps the unit order.
    batch: list[tuple] = []
    async with conn.cursor() as ins:
        for item in items:
            ticket_type_id, quantity, price = item[0], item[1], item[2]
            extra = tuple(item[3:6])
            discount, fee, tax = extra + (0, 0, 0)[len(extra):]
            type_seats = seats.get(ticket_type_id, [])
            for n in range(quantity):
                seat_id, label = type_seats[n] if n < len(type_seats) else (None, None)
                batch.append((
                    str(uuid.uuid4()), order_id, event_id, ticket_type_id, holder_email,
                    holder_email_key, holder_name, secrets.token_urlsafe(24), price,
                    price - discount, fee, tax, seat_id, label,
                ))
                if len(batch) >= TICKET_INSERT_BATCH:
                    await ins.executemany(_INSERT_TICKET, batch)
                    batch = []
        if batch:
            await ins.executemany(_INSERT_TICKET, batch)
