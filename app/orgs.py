"""Tenancy: the one authorization check for everything inside an organization.

Every org-scoped handler calls `require_member`. It never reveals that an org
exists to a non-member: an unknown org and an org the caller does not belong to
are the same 404. A member whose role is not allowed gets 403.
"""

from __future__ import annotations

from typing import Any

from psycopg import AsyncConnection

from app.errors import ApiError
from app.validation import is_well_formed_id

OWNER = "owner"
STAFF = "staff"
ANY_ROLE: frozenset[str] = frozenset({OWNER, STAFF})
OWNER_ONLY: frozenset[str] = frozenset({OWNER})


def not_found() -> ApiError:
    return ApiError(404, "not_found", "Resource not found")


def forbidden() -> ApiError:
    return ApiError(403, "forbidden", "Your role in this organization does not allow this action")


_MEMBER_ROLE = "SELECT role FROM memberships WHERE org_id = %s AND user_id = %s"
_ORG_SHARE = "SELECT 1 FROM organizations WHERE id = %s FOR SHARE"


async def require_member(
    conn: AsyncConnection,
    org_id: str,
    user: dict[str, Any],
    allowed_roles: frozenset[str],
    *,
    lock: bool = False,
) -> str:
    """Return the caller's role in `org_id`, or raise 404 (not a member) or 403 (role not allowed).

    With lock=True (inside a transaction) the membership row is held FOR SHARE until
    commit, so a concurrent role change or removal cannot slip in between this check
    and the write that depends on it.

    A handler whose 404 for a sub-resource must win over 403 (spec order 401, 404,
    403) passes ANY_ROLE here, loads the sub-resource, then checks the returned role.
    """
    if not is_well_formed_id(org_id):
        raise not_found()
    shared_org = False
    if lock:
        # Security audit, finding 3. A staff member's right to write depends on team
        # memberships and team parents, which the team routes change while holding the
        # organization row FOR NO KEY UPDATE. Taking that row FOR SHARE here, BEFORE the
        # membership row (global lock order: organization -> membership -> event), makes the
        # team scope this transaction is about to read stable until it commits: a team change
        # either commits first (and is seen) or waits for this write. Owners do not depend on
        # teams, so they skip it (peeked without a lock, re-checked below under the lock).
        cur = await conn.execute(_MEMBER_ROLE, (org_id, user["id"]))
        peek = await cur.fetchone()
        if peek is not None and peek[0] != OWNER:
            await conn.execute(_ORG_SHARE, (org_id,))
            shared_org = True
    query = _MEMBER_ROLE + (" FOR SHARE" if lock else "")
    cur = await conn.execute(query, (org_id, user["id"]))
    row = await cur.fetchone()
    if row is None:
        raise not_found()
    role = row[0]
    if lock and role != OWNER and not shared_org:
        # Demoted from owner between the peek and the lock (rare): still take the org lock.
        await conn.execute(_ORG_SHARE, (org_id,))
    if role not in allowed_roles:
        raise forbidden()
    return role
