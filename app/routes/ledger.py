"""GET /api/orgs/{orgId}/ledger: the org's append-only ledger, paginated, with a whole-org summary.

Owner only (staff 403, anyone else or an unknown or malformed org 404). The membership
check, the page and the summary are read in one REPEATABLE READ, READ ONLY transaction, so
the summary always matches the entries that existed at that instant, whatever page is
returned, and a just-removed member sees nothing written after the removal.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from app.auth import authenticate
from app.http import format_timestamp
from app.orgs import OWNER_ONLY, require_member
from app.pagination import finish_page, read_page

LEDGER_COLUMNS = "id, org_id, order_id, type, amount_cents, created_at, seq"

_PAGE = f"""
SELECT {LEDGER_COLUMNS} FROM ledger_entries
WHERE org_id = %s AND seq > %s
ORDER BY seq
LIMIT %s
"""
_SUMMARY = """
SELECT coalesce(sum(amount_cents) FILTER (WHERE type = 'payment'), 0),
       coalesce(sum(amount_cents) FILTER (WHERE type = 'refund'), 0)
FROM ledger_entries WHERE org_id = %s
"""


def ledger_entry_json(row: tuple) -> dict[str, Any]:
    """The only serializer for ledger entries (`seq` is internal and never returned)."""
    entry_id, org_id, order_id, kind, amount, created_at, _seq = row
    return {
        "id": entry_id,
        "org_id": org_id,
        "order_id": order_id,
        "type": kind,
        "amount_cents": amount,
        "created_at": format_timestamp(created_at),
    }


async def org_ledger(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    scope = f"org-ledger:{org_id}"
    async with request.app.state.pool.connection() as conn:
        # Membership, entries and summary from ONE snapshot: a member removed a moment ago
        # never sees entries written after the removal, and the summary always agrees with
        # the page. 404/403 come before the 400 for a bad cursor or limit.
        async with conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            await require_member(conn, org_id, user, OWNER_ONLY)
            page = read_page(request, scope)
            cur = await conn.execute(_PAGE, (org_id, page.after, page.limit + 1))
            rows = await cur.fetchall()
            cur = await conn.execute(_SUMMARY, (org_id,))
            gross, refunded = await cur.fetchone()
    body = finish_page(request, scope, page, rows, lambda row: row[-1], ledger_entry_json)
    body["summary"] = {
        "gross_cents": int(gross),
        "refunded_cents": int(refunded),
        "net_cents": int(gross) - int(refunded),
    }
    return JSONResponse(body)
