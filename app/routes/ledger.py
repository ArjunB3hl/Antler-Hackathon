"""GET /api/orgs/{orgId}/ledger: the org's append-only ledger, paginated, with a whole-org summary.

Owner: every entry. Staff who lead at least one team (addendum A): only entries whose order's
event they lead, with `summary` over exactly those entries. Other staff 403; anyone else or an
unknown or malformed org 404. The membership check, the team scope, the page and the summary
are read in one REPEATABLE READ, READ ONLY transaction, so
the summary always matches the entries that existed at that instant, whatever page is
returned, and a just-removed member sees nothing written after the removal.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from app.auth import authenticate
from app.http import format_timestamp
from app.order_scope import LEDGER_LED, ledger_scope
from app.pagination import finish_page, read_page

LEDGER_COLUMNS = "id, org_id, order_id, type, amount_cents, created_at, seq"
LEDGER_COLUMNS_L = ", ".join(f"l.{c.strip()}" for c in LEDGER_COLUMNS.split(","))

# Addendum A: an owner sees every entry; a lead only entries whose order's event they lead.
# The page and the summary share this one filter (each entry has one order and one event, so
# overlapping led subtrees can never repeat an entry or double an amount).
_SCOPED = f"""
FROM ledger_entries l JOIN orders o ON o.id = l.order_id JOIN events e ON e.id = o.event_id
WHERE l.org_id = %s AND {LEDGER_LED}
"""
_PAGE = f"""
SELECT {LEDGER_COLUMNS_L} {_SCOPED} AND l.seq > %s
ORDER BY l.seq
LIMIT %s
"""
# Addendum B: fees and tax charged and not refunded = the payments' fee/tax parts minus the
# refunds' fee/tax parts, from the same scoped entries in the same statement.
_SUMMARY = f"""
SELECT coalesce(sum(l.amount_cents) FILTER (WHERE l.type = 'payment'), 0),
       coalesce(sum(l.amount_cents) FILTER (WHERE l.type = 'refund'), 0),
       coalesce(sum(l.fee_cents) FILTER (WHERE l.type = 'payment'), 0)
         - coalesce(sum(l.fee_cents) FILTER (WHERE l.type = 'refund'), 0),
       coalesce(sum(l.tax_cents) FILTER (WHERE l.type = 'payment'), 0)
         - coalesce(sum(l.tax_cents) FILTER (WHERE l.type = 'refund'), 0)
{_SCOPED}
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
            # 404 non-member; 403 staff who lead nothing; then the 400 for limit/cursor.
            team_scope = await ledger_scope(conn, org_id, user)
            led = team_scope.lead_filter()
            page = read_page(request, scope)
            cur = await conn.execute(_PAGE, (org_id, *led, page.after, page.limit + 1))
            rows = await cur.fetchall()
            cur = await conn.execute(_SUMMARY, (org_id, *led))
            gross, refunded, fees, tax = await cur.fetchone()
    body = finish_page(request, scope, page, rows, lambda row: row[-1], ledger_entry_json)
    body["summary"] = {
        "gross_cents": int(gross),
        "refunded_cents": int(refunded),
        "net_cents": int(gross) - int(refunded),
        "fees_cents": int(fees),
        "tax_cents": int(tax),
    }
    return JSONResponse(body)
