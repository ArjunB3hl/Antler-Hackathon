"""Teams (Addendum A): create teams and manage team memberships.

Order of checks: authenticate (401), the caller's org membership (404), the team named in the
path / the membership named in the path (404), the caller's right to manage it (403), the body
(400), body-named things (parent team, target user: 404), the lead-only limits (403), tree
limits (400 `team_too_deep`), conflicts (409 `already_member`).

Who may (addendum "Managing teams"):
  * create a root team: org owners only;
  * create a child team under P: an org owner, or a lead of P or of any ancestor of P;
  * add / remove a member or lead of team T: an org owner, or a lead of T or of any ancestor of
    T. A lead may only add a user who is already in a team of their subtree (so a lead can never
    give anyone their FIRST team), and may not remove a user's LAST team of the org (403, also
    when removing themselves). Only an owner can do either.

Concurrency: every write runs in ONE transaction that first locks the ORGANIZATION row FOR NO
KEY UPDATE (the lock org membership changes already take), then re-checks everything and
writes. All team administration of an org is serialized, so two individually allowed removals
cannot together remove someone's last team, and tree checks cannot race a concurrent change.
Prechecks before the body is read only decide the order of errors; the in-transaction checks
decide the outcome.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from psycopg import AsyncConnection
from pydantic import AfterValidator
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.auth import authenticate
from app.errors import ApiError
from app.http import StrictBody, format_timestamp, read_json_object
from app.orgs import ANY_ROLE, OWNER, forbidden, not_found, require_member
from app.routes.auth import user_json
from app.teams import MAX_DEPTH, TeamScope, load_scope, require_team_in_org
from app.validation import Label, is_well_formed_id

LEAD = "lead"
MEMBER = "member"


def _check_team_role(value: str) -> str:
    if value not in (LEAD, MEMBER):
        raise ValueError("must be lead or member")
    return value


TeamRole = Annotated[str, AfterValidator(_check_team_role)]


class CreateTeamBody(StrictBody):
    name: Label
    parent_team_id: str | None = None  # omitted or null: a root team


class AddTeamMemberBody(StrictBody):
    user_id: str
    role: TeamRole


_TEAM_COLUMNS = "id, org_id, name, parent_team_id, created_at"
_TEAM_KEYS = tuple(c.strip() for c in _TEAM_COLUMNS.split(","))

_LOCK_ORG = "SELECT 1 FROM organizations WHERE id = %s FOR NO KEY UPDATE"
_INSERT_TEAM = f"""
INSERT INTO teams (id, org_id, name, parent_team_id) VALUES (%s, %s, %s, %s)
RETURNING {_TEAM_COLUMNS}
"""
# Level of a team: 1 for a root, counting itself and every ancestor.
_LEVEL = """
WITH RECURSIVE anc (id, parent_team_id, depth) AS (
    SELECT id, parent_team_id, 1 FROM teams WHERE id = %(team_id)s
  UNION ALL
    SELECT t.id, t.parent_team_id, a.depth + 1
    FROM anc a JOIN teams t ON t.id = a.parent_team_id
    WHERE a.depth <= %(max_depth)s
)
SELECT max(depth) FROM anc
"""
_ORG_MEMBER_USER = """
SELECT u.id, u.email, u.name, u.created_at
FROM memberships m JOIN users u ON u.id = m.user_id
WHERE m.org_id = %s AND m.user_id = %s
"""
_TEAM_MEMBER = """
SELECT u.id, u.email, u.name, u.created_at, tm.role
FROM team_memberships tm JOIN users u ON u.id = tm.user_id
WHERE tm.team_id = %s AND tm.user_id = %s
"""
_USER_TEAMS = "SELECT team_id FROM team_memberships WHERE org_id = %s AND user_id = %s"
_INSERT_TEAM_MEMBER = """
INSERT INTO team_memberships (team_id, user_id, org_id, role) VALUES (%s, %s, %s, %s)
ON CONFLICT (team_id, user_id) DO NOTHING
RETURNING role
"""
_DELETE_TEAM_MEMBER = "DELETE FROM team_memberships WHERE team_id = %s AND user_id = %s"

_USER_KEYS = ("id", "email", "name", "created_at")


def team_json(row: tuple) -> dict[str, Any]:
    """The only serializer for a team."""
    t = dict(zip(_TEAM_KEYS, row))
    return {
        "id": t["id"],
        "org_id": t["org_id"],
        "name": t["name"],
        "parent_team_id": t["parent_team_id"],
        "created_at": format_timestamp(t["created_at"]),
    }


def team_member_json(team_id: str, user_row: tuple, role: str) -> dict[str, Any]:
    return {"team_id": team_id, "user": user_json(dict(zip(_USER_KEYS, user_row[:4]))), "role": role}


def _too_deep() -> ApiError:
    return ApiError(400, "team_too_deep", f"Teams nest at most {MAX_DEPTH} levels deep")


def _already_member() -> ApiError:
    return ApiError(409, "already_member", "This user is already a member of the team")


async def _caller(conn: AsyncConnection, org_id: str, user: dict[str, Any]) -> tuple[str, TeamScope]:
    role = await require_member(conn, org_id, user, ANY_ROLE)
    return role, await load_scope(conn, org_id, user["id"], role)


def _require_manager(scope: TeamScope, team_id: str) -> None:
    """Owner, or a lead of this team or of an ancestor (= the team is in the led subtree)."""
    if not scope.leads(team_id):
        raise forbidden()


async def _level(conn: AsyncConnection, team_id: str) -> int:
    cur = await conn.execute(_LEVEL, {"team_id": team_id, "max_depth": MAX_DEPTH})
    return (await cur.fetchone())[0]


async def _require_team_member(conn: AsyncConnection, team_id: str, user_id: str) -> tuple:
    if not is_well_formed_id(user_id):
        raise not_found()
    cur = await conn.execute(_TEAM_MEMBER, (team_id, user_id))
    row = await cur.fetchone()
    if row is None:
        raise not_found()
    return row


async def _user_team_ids(conn: AsyncConnection, org_id: str, user_id: str) -> set[str]:
    cur = await conn.execute(_USER_TEAMS, (org_id, user_id))
    return {r[0] for r in await cur.fetchall()}


# --- routes ---------------------------------------------------------------------------


async def create_team(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    async with request.app.state.pool.connection() as conn:
        await require_member(conn, org_id, user, ANY_ROLE)

    body = await read_json_object(request, CreateTeamBody)

    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(_LOCK_ORG, (org_id,))
            role, scope = await _caller(conn, org_id, user)
            parent = body.parent_team_id
            if parent is None:
                if role != OWNER:
                    raise forbidden()  # only org owners create root teams
            else:
                await require_team_in_org(conn, parent, org_id)
                _require_manager(scope, parent)
                if await _level(conn, parent) + 1 > MAX_DEPTH:
                    raise _too_deep()
            cur = await conn.execute(_INSERT_TEAM, (str(uuid.uuid4()), org_id, body.name, parent))
            row = await cur.fetchone()
    return JSONResponse({"team": team_json(row)}, status_code=201)


async def add_team_member(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    team_id = request.path_params["team_id"]
    async with request.app.state.pool.connection() as conn:
        _role, scope = await _caller(conn, org_id, user)
        await require_team_in_org(conn, team_id, org_id)
        _require_manager(scope, team_id)

    body = await read_json_object(request, AddTeamMemberBody)

    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(_LOCK_ORG, (org_id,))
            _role, scope = await _caller(conn, org_id, user)
            await require_team_in_org(conn, team_id, org_id)
            _require_manager(scope, team_id)
            # Rule 1: only org members can join a team (otherwise 404).
            if not is_well_formed_id(body.user_id):
                raise not_found()
            cur = await conn.execute(_ORG_MEMBER_USER, (org_id, body.user_id))
            target = await cur.fetchone()
            if target is None:
                raise not_found()
            if not scope.is_owner:
                # A lead may only add a user who is already in a team of their subtree: never
                # someone's first team, never someone from outside the lead's teams.
                if not (await _user_team_ids(conn, org_id, body.user_id)) & scope.led:
                    raise forbidden()
            cur = await conn.execute(_INSERT_TEAM_MEMBER, (team_id, body.user_id, org_id, body.role))
            if await cur.fetchone() is None:
                raise _already_member()  # whatever the existing role
    return JSONResponse(team_member_json(team_id, target, body.role), status_code=201)


async def remove_team_member(request: Request) -> Response:
    # No request body: anything sent is ignored, never parsed.
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    team_id = request.path_params["team_id"]
    target_id = request.path_params["user_id"]
    async with request.app.state.pool.connection() as conn:
        _role, scope = await _caller(conn, org_id, user)
        await require_team_in_org(conn, team_id, org_id)
        await _require_team_member(conn, team_id, target_id)
        _require_manager(scope, team_id)

    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(_LOCK_ORG, (org_id,))
            _role, scope = await _caller(conn, org_id, user)
            await require_team_in_org(conn, team_id, org_id)
            await _require_team_member(conn, team_id, target_id)
            _require_manager(scope, team_id)
            if not scope.is_owner and len(await _user_team_ids(conn, org_id, target_id)) <= 1:
                raise forbidden()  # only an org owner removes someone's last team (themselves too)
            await conn.execute(_DELETE_TEAM_MEMBER, (team_id, target_id))
    return Response(status_code=204)
