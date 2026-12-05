"""Order and ticket lists: GET /api/me/orders, GET /api/me/tickets, GET /api/orgs/{orgId}/orders.

Every list uses the shared pagination (`app/pagination.py`): oldest first by the internal
`seq`, `{"items", "next_cursor"}`, cursors bound to the list and its owner. Each handler reads
(membership check, if any, and) its rows in ONE `REPEATABLE READ, READ ONLY` transaction, so
a member removed a moment ago never sees rows written after the removal, and an order's items
come from the same instant as the order. 401 -> 404 -> 403 come before the 400 for a bad
`limit` or `cursor`.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from app.auth import authenticate
from app.identity import email_key
from app.order_scope import ORG_ORDERS_COVERED, org_list_scope
from app.orders import (
    ITEM_SEATS_SQL, ORDER_COLUMNS, ORDER_COLUMNS_O, ORDER_KEYS, TICKET_COLUMNS, may_see_code,
    order_json,
    ticket_holder_key, ticket_json,
)
from app.pagination import Page, finish_page, read_page

_READ_ONLY_SNAPSHOT = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"

_MY_ORDERS = f"""
SELECT {ORDER_COLUMNS}, seq FROM orders
WHERE user_id = %s AND seq > %s
ORDER BY seq
LIMIT %s
"""
# Addendum A: only orders of events the caller covers, filtered here, before cursor and
# limit (one event per order, so no row can repeat however the caller's teams overlap).
_ORG_ORDERS = f"""
SELECT {ORDER_COLUMNS_O}, o.seq FROM orders o JOIN events e ON e.id = o.event_id
WHERE e.org_id = %s AND {ORG_ORDERS_COVERED} AND o.seq > %s
ORDER BY o.seq
LIMIT %s
"""
# The org list reads a page and its items in ONE statement (PERF-ORG-ORDERS): the page
# query above runs unchanged as a subquery (covered filter, cursor and limit applied there,
# before any join), then each page row is joined LATERALLY to its own items (primary-key
# lookups per order, never a scan of order_items), in ticket-type creation order. One round
# trip less while the connection is held.
_ORG_ORDERS_WITH_ITEMS = f"""
SELECT p.*, x.ticket_type_id, x.quantity, x.unit_price_cents, x.unit_discount_cents,
       x.unit_fee_cents, x.unit_tax_cents, x.seats
FROM ({_ORG_ORDERS}) p
LEFT JOIN LATERAL (
    SELECT i.ticket_type_id, i.quantity, i.unit_price_cents, i.unit_discount_cents,
           i.unit_fee_cents, i.unit_tax_cents, {ITEM_SEATS_SQL} AS seats, t.seq AS tt_seq
    FROM order_items i JOIN ticket_types t ON t.id = i.ticket_type_id
    WHERE i.order_id = p.id
    OFFSET 0  -- keeps the planner from flattening this into a scan of all order_items
) x ON true
ORDER BY p.seq, x.tt_seq
"""
_ORDER_WIDTH = len(ORDER_KEYS) + 1  # order columns + seq
_ITEMS_OF_ORDERS = f"""
SELECT i.order_id, i.ticket_type_id, i.quantity, i.unit_price_cents, i.unit_discount_cents,
       i.unit_fee_cents, i.unit_tax_cents, {ITEM_SEATS_SQL}
FROM order_items i JOIN ticket_types t ON t.id = i.ticket_type_id
WHERE i.order_id = ANY(%s)
ORDER BY t.seq
"""
# Addendum B (R1.5): the tickets of a page of the caller's orders, in one query.
_TICKETS_OF_ORDERS = f"""
SELECT {TICKET_COLUMNS} FROM tickets WHERE order_id = ANY(%s) ORDER BY seq
"""
_MY_TICKETS = f"""
SELECT {TICKET_COLUMNS}, seq FROM tickets
WHERE holder_email_key = %s AND seq > %s
ORDER BY seq
LIMIT %s
"""


async def _orders_page(conn, rows: list[tuple]) -> tuple[list[tuple], dict[str, list[tuple]]]:
    """The page's order rows plus their items (ticket-type creation order), one query."""
    items: dict[str, list[tuple]] = defaultdict(list)
    if rows:
        cur = await conn.execute(_ITEMS_OF_ORDERS, ([row[0] for row in rows],))
        for order_id, *item in await cur.fetchall():
            items[order_id].append(tuple(item))
    return rows, items


# The most tickets one page of GET /api/me/orders loads. A page stops early (with a
# next_cursor) once the orders already on it carry this many units; the first order is always
# returned whole. Ordinary pages (up to 100 orders of a few tickets each) are never shortened.
PAGE_TICKET_BUDGET = 5_000


def _within_ticket_budget(rows: list[tuple], items: dict[str, list[tuple]]) -> int:
    """How many of `rows` (in order) fit PAGE_TICKET_BUDGET units; at least one."""
    total = 0
    for n, row in enumerate(rows):
        total += sum(item[1] for item in items.get(row[0], ()))
        if n and total > PAGE_TICKET_BUDGET:
            return n
    return len(rows)


def _split_orders_items(flat: list[tuple]) -> tuple[list[tuple], dict[str, list[tuple]]]:
    """Rows of _ORG_ORDERS_WITH_ITEMS -> (order rows in seq order, items by order id)."""
    rows: list[tuple] = []
    items: dict[str, list[tuple]] = defaultdict(list)
    for row in flat:
        order = row[:_ORDER_WIDTH]
        if not rows or rows[-1][0] != order[0]:
            rows.append(order)
        if row[_ORDER_WIDTH] is not None:  # LEFT JOIN: an order always has items, but be safe
            items[order[0]].append(tuple(row[_ORDER_WIDTH:]))
    return rows, items


def _order_item_json(items: dict[str, list[tuple]]):
    def to_json(row: tuple) -> dict[str, Any]:
        return order_json(row[:-1], items.get(row[0], []))

    return to_json


async def my_orders(request: Request) -> JSONResponse:
    """The caller's orders, each carrying its tickets like GET /api/orders/{id} (Addendum B
    R1.5): every ticket listed, `code` only on tickets the caller still holds. Orders, items
    and tickets come from one snapshot, with one items query and one tickets query per page."""
    user = await authenticate(request)
    scope = f"me-orders:{user['id']}"
    page = read_page(request, scope)
    tickets: dict[str, list[tuple]] = defaultdict(list)
    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(_READ_ONLY_SNAPSHOT)
            cur = await conn.execute(_MY_ORDERS, (user["id"], page.after, page.limit + 1))
            rows = await cur.fetchall()
            # Only the orders that will be returned are hydrated: never the lookahead row, and
            # no more orders than fit the page's ticket budget (see _within_ticket_budget).
            head, items = await _orders_page(conn, rows[: page.limit])
            kept = _within_ticket_budget(head, items)
            if kept < len(head):
                rows, page = rows[: kept + 1], Page(limit=kept, after=page.after)
            head = head[:kept]
            if head:
                cur = await conn.execute(_TICKETS_OF_ORDERS, ([row[0] for row in head],))
                for ticket in await cur.fetchall():
                    tickets[ticket[1]].append(ticket)  # TICKET_COLUMNS: order_id second
    viewer_key = email_key(user["email"])
    to_order = _order_item_json(items)

    def to_json(row: tuple) -> dict[str, Any]:
        body = to_order(row)
        body["tickets"] = [
            ticket_json(t, include_code=may_see_code(ticket_holder_key(t),
                                                     viewer_email_key=viewer_key))
            for t in tickets.get(row[0], [])
        ]
        return body

    body = finish_page(request, scope, page, rows, lambda row: row[-1], to_json)
    return JSONResponse(body)


async def org_orders(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    scope = f"org-orders:{org_id}"
    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(_READ_ONLY_SNAPSHOT)
            # Owner or staff, else 404; staff visibility even for orders the caller bought.
            team_scope = await org_list_scope(conn, org_id, user)
            page = read_page(request, scope)
            cur = await conn.execute(
                _ORG_ORDERS_WITH_ITEMS,
                (org_id, *team_scope.cover_filter(), page.after, page.limit + 1),
            )
            rows, items = _split_orders_items(await cur.fetchall())
    body = finish_page(request, scope, page, rows, lambda row: row[-1], _order_item_json(items))
    return JSONResponse(body)


async def my_tickets(request: Request) -> JSONResponse:
    """Tickets whose holder email is the caller's (compared by email key, any status)."""
    user = await authenticate(request)
    scope = f"me-tickets:{user['id']}"
    page = read_page(request, scope)
    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(_READ_ONLY_SNAPSHOT)
            cur = await conn.execute(
                _MY_TICKETS, (email_key(user["email"]), page.after, page.limit + 1)
            )
            rows = await cur.fetchall()
    body = finish_page(
        request, scope, page, rows, lambda row: row[-1],
        # The caller is the current holder of every ticket listed here: codes shown.
        lambda row: ticket_json(row[:-1], include_code=True),
    )
    return JSONResponse(body)
