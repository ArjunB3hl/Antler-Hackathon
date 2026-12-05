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
from app.orders import ORDER_COLUMNS, ORDER_COLUMNS_O, TICKET_COLUMNS, order_json, ticket_json
from app.pagination import finish_page, read_page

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
_ITEMS_OF_ORDERS = """
SELECT i.order_id, i.ticket_type_id, i.quantity, i.unit_price_cents
FROM order_items i JOIN ticket_types t ON t.id = i.ticket_type_id
WHERE i.order_id = ANY(%s)
ORDER BY t.seq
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
        for order_id, tt_id, qty, price in await cur.fetchall():
            items[order_id].append((tt_id, qty, price))
    return rows, items


def _order_item_json(items: dict[str, list[tuple]]):
    def to_json(row: tuple) -> dict[str, Any]:
        return order_json(row[:-1], items.get(row[0], []))

    return to_json


async def my_orders(request: Request) -> JSONResponse:
    user = await authenticate(request)
    scope = f"me-orders:{user['id']}"
    page = read_page(request, scope)
    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(_READ_ONLY_SNAPSHOT)
            cur = await conn.execute(_MY_ORDERS, (user["id"], page.after, page.limit + 1))
            rows, items = await _orders_page(conn, await cur.fetchall())
    body = finish_page(request, scope, page, rows, lambda row: row[-1], _order_item_json(items))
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
                _ORG_ORDERS, (org_id, *team_scope.cover_filter(), page.after, page.limit + 1)
            )
            rows, items = await _orders_page(conn, await cur.fetchall())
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
        request, scope, page, rows, lambda row: row[-1], lambda row: ticket_json(row[:-1])
    )
    return JSONResponse(body)
