"""One snapshot for an org-scoped read: membership check and listing see the same data.

    async with member_snapshot(request, org_id, user) as (conn, role):
        page = read_page(request, scope)          # 400 only after the 404/403 check
        rows = await (await conn.execute(...)).fetchall()

The block runs in ONE `REPEATABLE READ, READ ONLY` transaction on one pooled connection,
and `require_member` (404 for a non-member or unknown org, 403 for a role not in
`allowed_roles`) is its first query. So a caller removed from the org at the same moment
as a new draft is created either sees the page as it was while they were a member, or
gets a 404: never data created after their removal (Astra EVENT-LIST-AUTH). Any exception
raised inside the block rolls the read-only transaction back and propagates.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

from psycopg import AsyncConnection
from starlette.requests import Request

from app.orgs import ANY_ROLE, require_member

_SNAPSHOT = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"


@contextlib.asynccontextmanager
async def member_snapshot(
    request: Request,
    org_id: str,
    user: dict[str, Any],
    allowed_roles: frozenset[str] = ANY_ROLE,
) -> AsyncIterator[tuple[AsyncConnection, str]]:
    """Yield (connection, caller's role) inside one read-only snapshot, after the member check."""
    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(_SNAPSHOT)  # must be the transaction's first statement
            role = await require_member(conn, org_id, user, allowed_roles)
            yield conn, role
