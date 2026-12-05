"""Members of an organization: list (member), add, change role, remove (owner).

Handler order, top to bottom: authenticate (401), load the resource (404: org membership of the
caller, then the target member), check permission (403), parse the body (400), state conflicts
(409).

Concurrency (an org always keeps at least one owner, also when two owners demote or remove
each other at the same moment): every membership mutation runs in ONE transaction that first
locks the ORGANIZATION row `FOR NO KEY UPDATE`, which serializes all membership changes of
that org; then re-reads the caller's role with a plain read, reads the target, applies the
last-owner rule (409 `last_owner`), and only then the caller's re-read role (404 if removed,
403 if demoted while waiting), then writes. Of two owners demoting or removing each other,
exactly one succeeds. When the two requests overlap, the other gets 409 `last_owner`; if the
first had already committed before the second arrived, the second caller is by then staff (403)
or not a member (404), as in the sequential case (404 -> 403 -> 409 order). The caller's
membership row is deliberately NOT taken FOR SHARE here: two owners acting on each other would
each hold a share lock the other's UPDATE needs, a deadlock.
"""

from __future__ import annotations

from typing import Annotated, Any

from psycopg import AsyncConnection
from pydantic import AfterValidator
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.auth import authenticate
from app.errors import ApiError
from app.http import StrictBody, read_json_object
from app.identity import email_key
from app.org_reads import member_snapshot
from app.orgs import ANY_ROLE, OWNER, OWNER_ONLY, STAFF, forbidden, not_found, require_member
from app.pagination import finish_page, read_page
from app.routes.auth import user_json
from app.validation import is_well_formed_id

MAX_EMAIL_LENGTH = 254


def _check_role(value: str) -> str:
    if value not in (OWNER, STAFF):
        raise ValueError("must be owner or staff")
    return value


Role = Annotated[str, AfterValidator(_check_role)]


class AddMemberBody(StrictBody):
    # Any string: an address no account has is simply "no such user" (404).
    email: str
    role: Role


class ChangeRoleBody(StrictBody):
    role: Role


_USER_COLUMNS = ("id", "email", "name", "created_at")

_MEMBERS_PAGE = """
SELECT u.id, u.email, u.name, u.created_at, m.role, m.seq
FROM memberships m
JOIN users u ON u.id = m.user_id
WHERE m.org_id = %s AND m.seq > %s
ORDER BY m.seq
LIMIT %s
"""
_MEMBER = """
SELECT u.id, u.email, u.name, u.created_at, m.role
FROM memberships m
JOIN users u ON u.id = m.user_id
WHERE m.org_id = %s AND m.user_id = %s
"""
_LOCK_ORG = "SELECT 1 FROM organizations WHERE id = %s FOR NO KEY UPDATE"
_CALLER_ROLE = "SELECT role FROM memberships WHERE org_id = %s AND user_id = %s"
_USER_BY_KEY = "SELECT id, email, name, created_at FROM users WHERE email_normalized = %s"
_INSERT_MEMBER = """
INSERT INTO memberships (org_id, user_id, role) VALUES (%s, %s, %s)
ON CONFLICT (org_id, user_id) DO NOTHING
RETURNING role
"""
_OWNER_COUNT = "SELECT count(*) FROM memberships WHERE org_id = %s AND role = 'owner'"
_UPDATE_ROLE = "UPDATE memberships SET role = %s WHERE org_id = %s AND user_id = %s"
_DELETE_MEMBER = "DELETE FROM memberships WHERE org_id = %s AND user_id = %s"


def member_json(row: tuple) -> dict[str, Any]:
    """The only serializer for a membership: {user, role}. Never a hash or token."""
    return {"user": user_json(dict(zip(_USER_COLUMNS, row[:4]))), "role": row[4]}


def _last_owner() -> ApiError:
    return ApiError(409, "last_owner", "An organization must keep at least one owner")


async def _require_target(conn: AsyncConnection, org_id: str, target_id: str) -> tuple:
    """The target's (user..., role) row, or 404 (unknown, malformed or not a member)."""
    if not is_well_formed_id(target_id):
        raise not_found()
    cur = await conn.execute(_MEMBER, (org_id, target_id))
    row = await cur.fetchone()
    if row is None:
        raise not_found()
    return row


async def _lock_org(conn: AsyncConnection, org_id: str, user: dict[str, Any]) -> str | None:
    """Inside a transaction: lock the org row, then re-read the caller's role (None if removed)."""
    await conn.execute(_LOCK_ORG, (org_id,))
    cur = await conn.execute(_CALLER_ROLE, (org_id, user["id"]))
    row = await cur.fetchone()
    return row[0] if row else None


def _require_owner(caller_role: str | None) -> None:
    if caller_role is None:
        raise not_found()  # removed while waiting for the lock
    if caller_role != OWNER:
        raise forbidden()  # demoted while waiting for the lock


async def _would_remove_last_owner(conn: AsyncConnection, org_id: str, target: tuple) -> bool:
    if target[4] != OWNER:
        return False
    cur = await conn.execute(_OWNER_COUNT, (org_id,))
    return (await cur.fetchone())[0] <= 1


async def list_members(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    async with member_snapshot(request, org_id, user) as (conn, _role):
        scope = f"org-members:{org_id}"
        page = read_page(request, scope)
        cur = await conn.execute(_MEMBERS_PAGE, (org_id, page.after, page.limit + 1))
        rows = await cur.fetchall()
    return JSONResponse(
        finish_page(request, scope, page, rows, seq_of=lambda r: r[5], to_json=member_json)
    )


async def add_member(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    async with request.app.state.pool.connection() as conn:
        await require_member(conn, org_id, user, OWNER_ONLY)

    body = await read_json_object(request, AddMemberBody)
    # No account can have such an address, and Postgres cannot compare NUL: no such user.
    if len(body.email) > MAX_EMAIL_LENGTH or "\x00" in body.email:
        raise not_found()
    key = email_key(body.email)

    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            _require_owner(await _lock_org(conn, org_id, user))
            cur = await conn.execute(_USER_BY_KEY, (key,))
            target = await cur.fetchone()
            if target is None:
                raise not_found()
            cur = await conn.execute(_INSERT_MEMBER, (org_id, target[0], body.role))
            if await cur.fetchone() is None:
                raise ApiError(409, "already_member", "This user is already a member of the organization")
    return JSONResponse(member_json((*target, body.role)), status_code=201)


async def change_member_role(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    target_id = request.path_params["user_id"]
    async with request.app.state.pool.connection() as conn:
        # 404 for the target member wins over 403 for the caller's role (spec order).
        role = await require_member(conn, org_id, user, ANY_ROLE)
        await _require_target(conn, org_id, target_id)
        if role != OWNER:
            raise forbidden()

    body = await read_json_object(request, ChangeRoleBody)

    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            caller_role = await _lock_org(conn, org_id, user)
            target = await _require_target(conn, org_id, target_id)
            # The last-owner rule is judged before the caller's re-read role: when two owners
            # demote each other, the second finds itself already demoted, and the spec answers
            # that request 409 last_owner (not 403).
            if body.role != OWNER and await _would_remove_last_owner(conn, org_id, target):
                raise _last_owner()
            _require_owner(caller_role)
            if target[4] == body.role:
                return JSONResponse(member_json(target))  # unchanged
            await conn.execute(_UPDATE_ROLE, (body.role, org_id, target_id))
    return JSONResponse(member_json((*target[:4], body.role)))


async def remove_member(request: Request) -> Response:
    # No request body: anything sent is ignored, never parsed.
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    target_id = request.path_params["user_id"]
    async with request.app.state.pool.connection() as conn:
        # 404 for the target member wins over 403 for the caller's role (spec order).
        role = await require_member(conn, org_id, user, ANY_ROLE)
        await _require_target(conn, org_id, target_id)
        if role != OWNER:
            raise forbidden()

    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            caller_role = await _lock_org(conn, org_id, user)
            target = await _require_target(conn, org_id, target_id)
            if await _would_remove_last_owner(conn, org_id, target):
                raise _last_owner()  # before the caller re-check, as for PATCH
            _require_owner(caller_role)
            await conn.execute(_DELETE_MEMBER, (org_id, target_id))
    return Response(status_code=204)
