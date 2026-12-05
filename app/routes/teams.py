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
from psycopg.errors import ForeignKeyViolation
from pydantic import AfterValidator
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.auth import authenticate
from app.errors import ApiError
from app.http import StrictBody, format_timestamp, read_json_dict, read_json_object, validate_json_object
from app.org_reads import member_snapshot
from app.orgs import ANY_ROLE, OWNER, forbidden, not_found, require_member
from app.pagination import finish_page, read_page
from app.routes.auth import user_json
from app.teams import MAX_DEPTH, TeamScope, led_subtree_of, load_scope, require_team_in_org
from app.txretry import with_deadlock_retry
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


class PatchTeamBody(StrictBody):
    name: Label = None  # type: ignore[assignment]  # explicit null is a 400
    parent_team_id: str | None = None  # explicit null: make it a root team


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

_TEAMS_PAGE = f"""
SELECT {_TEAM_COLUMNS}, seq FROM teams WHERE org_id = %s AND seq > %s ORDER BY seq LIMIT %s
"""
_TEAM = f"SELECT {_TEAM_COLUMNS} FROM teams WHERE id = %s AND org_id = %s"
_TEAM_MEMBERS_PAGE = """
SELECT u.id, u.email, u.name, u.created_at, tm.role, tm.seq
FROM team_memberships tm JOIN users u ON u.id = tm.user_id
WHERE tm.team_id = %s AND tm.seq > %s
ORDER BY tm.seq
LIMIT %s
"""
# The team and all its descendants, with depth relative to it (the team itself is 1).
_SUBTREE = """
WITH RECURSIVE sub (id, depth) AS (
    SELECT id, 1 FROM teams WHERE id = %(team_id)s
  UNION ALL
    SELECT c.id, s.depth + 1
    FROM sub s JOIN teams c ON c.parent_team_id = s.id
    WHERE s.depth <= %(max_depth)s
)
SELECT id, depth FROM sub
"""
_UPDATE_TEAM = f"""
UPDATE teams SET name = %s, parent_team_id = %s WHERE id = %s RETURNING {_TEAM_COLUMNS}
"""
_TEAM_IS_EMPTY = """
SELECT NOT EXISTS (SELECT 1 FROM teams WHERE parent_team_id = %(id)s)
   AND NOT EXISTS (SELECT 1 FROM events WHERE team_id = %(id)s)
"""
_DELETE_TEAM = "DELETE FROM teams WHERE id = %s"
_LOCK_TEAM = "SELECT 1 FROM teams WHERE id = %s FOR UPDATE"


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


def _cycle() -> ApiError:
    return ApiError(400, "team_cycle", "A team cannot be moved under itself or one of its descendants")


def _not_empty() -> ApiError:
    return ApiError(409, "team_not_empty", "Delete or move the team's child teams and events first")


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


async def _subtree(conn: AsyncConnection, team_id: str) -> dict[str, int]:
    """{team id: depth relative to team_id} for the team and every descendant."""
    cur = await conn.execute(_SUBTREE, {"team_id": team_id, "max_depth": MAX_DEPTH})
    return {r[0]: r[1] for r in await cur.fetchall()}


async def _load_team(conn: AsyncConnection, team_id: str, org_id: str) -> tuple:
    if not is_well_formed_id(team_id):
        raise not_found()
    cur = await conn.execute(_TEAM, (team_id, org_id))
    row = await cur.fetchone()
    if row is None:
        raise not_found()
    return row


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
    pool = request.app.state.pool
    async with pool.connection() as conn:
        await require_member(conn, org_id, user, ANY_ROLE)

    # Ruling 2: a team named in the body is resolved (404) and the right to create under it
    # checked (403) before the other fields are validated (400).
    data = await read_json_dict(request)
    named_parent = data.get("parent_team_id")
    async with pool.connection() as conn:
        role, scope = await _caller(conn, org_id, user)
        if isinstance(named_parent, str):
            await require_team_in_org(conn, named_parent, org_id)
            _require_manager(scope, named_parent)
        elif named_parent is None:  # omitted or null: a root team
            if role != OWNER:
                raise forbidden()  # only org owners create root teams
        elif not scope.is_lead:
            raise forbidden()  # can never create any team; the bad parent is a 400 for others
    body = validate_json_object(data, CreateTeamBody)

    async def work(conn: AsyncConnection) -> tuple:
        async with conn.transaction():
            await conn.execute(_LOCK_ORG, (org_id,))
            role, scope = await _caller(conn, org_id, user)
            parent = body.parent_team_id
            if parent is None:
                if role != OWNER:
                    raise forbidden()
            else:
                await require_team_in_org(conn, parent, org_id)
                _require_manager(scope, parent)
                if await _level(conn, parent) + 1 > MAX_DEPTH:
                    raise _too_deep()
            cur = await conn.execute(_INSERT_TEAM, (str(uuid.uuid4()), org_id, body.name, parent))
            return await cur.fetchone()

    row = await with_deadlock_retry(pool, work)
    return JSONResponse({"team": team_json(row)}, status_code=201)


async def add_team_member(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    team_id = request.path_params["team_id"]
    pool = request.app.state.pool
    async with pool.connection() as conn:
        _role, scope = await _caller(conn, org_id, user)
        await require_team_in_org(conn, team_id, org_id)
        _require_manager(scope, team_id)

    body = await read_json_object(request, AddTeamMemberBody)

    async def work(conn: AsyncConnection) -> tuple:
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
                # "That subtree" is the one the lead manages THIS team through, not every
                # subtree the lead happens to lead (security audit, finding 4).
                subtree = await led_subtree_of(conn, org_id, user["id"], team_id)
                if not (await _user_team_ids(conn, org_id, body.user_id)) & subtree:
                    raise forbidden()
            cur = await conn.execute(_INSERT_TEAM_MEMBER, (team_id, body.user_id, org_id, body.role))
            if await cur.fetchone() is None:
                raise _already_member()  # whatever the existing role
            return target

    target = await with_deadlock_retry(pool, work)
    return JSONResponse(team_member_json(team_id, target, body.role), status_code=201)


async def remove_team_member(request: Request) -> Response:
    # No request body: anything sent is ignored, never parsed.
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    team_id = request.path_params["team_id"]
    target_id = request.path_params["user_id"]
    pool = request.app.state.pool
    async with pool.connection() as conn:
        _role, scope = await _caller(conn, org_id, user)
        await require_team_in_org(conn, team_id, org_id)
        await _require_team_member(conn, team_id, target_id)
        _require_manager(scope, team_id)

    async def work(conn: AsyncConnection) -> None:
        async with conn.transaction():
            await conn.execute(_LOCK_ORG, (org_id,))
            _role, scope = await _caller(conn, org_id, user)
            await require_team_in_org(conn, team_id, org_id)
            await _require_team_member(conn, team_id, target_id)
            _require_manager(scope, team_id)
            # Counted under the org lock: two individually allowed removals cannot together
            # take someone's last team.
            if not scope.is_owner and len(await _user_team_ids(conn, org_id, target_id)) <= 1:
                raise forbidden()  # only an org owner removes someone's last team (themselves too)
            await conn.execute(_DELETE_TEAM_MEMBER, (team_id, target_id))

    await with_deadlock_retry(pool, work)
    return Response(status_code=204)


async def list_teams(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    async with member_snapshot(request, org_id, user) as (conn, _role):
        scope = f"org-teams:{org_id}"
        page = read_page(request, scope)
        cur = await conn.execute(_TEAMS_PAGE, (org_id, page.after, page.limit + 1))
        rows = await cur.fetchall()
    return JSONResponse(finish_page(request, scope, page, rows, seq_of=lambda r: r[-1], to_json=team_json))


async def list_team_members(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    team_id = request.path_params["team_id"]
    async with member_snapshot(request, org_id, user) as (conn, _role):
        await require_team_in_org(conn, team_id, org_id)
        scope = f"team-members:{team_id}"
        page = read_page(request, scope)
        cur = await conn.execute(_TEAM_MEMBERS_PAGE, (team_id, page.after, page.limit + 1))
        rows = await cur.fetchall()
    return JSONResponse(finish_page(
        request, scope, page, rows, seq_of=lambda r: r[5],
        to_json=lambda r: {"user": user_json(dict(zip(_USER_KEYS, r[:4]))), "role": r[4]},
    ))


async def patch_team(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    team_id = request.path_params["team_id"]
    pool = request.app.state.pool
    async with pool.connection() as conn:
        role = await require_member(conn, org_id, user, ANY_ROLE)
        await _load_team(conn, team_id, org_id)
        if role != OWNER:
            raise forbidden()

    # Ruling 2: a parent named in the body is resolved (404) before the other fields (400).
    data = await read_json_dict(request)
    if isinstance(data.get("parent_team_id"), str):
        async with pool.connection() as conn:
            await require_team_in_org(conn, data["parent_team_id"], org_id)
    body = validate_json_object(data, PatchTeamBody)
    sent = body.model_fields_set

    async def work(conn: AsyncConnection) -> tuple:
        async with conn.transaction():
            await conn.execute(_LOCK_ORG, (org_id,))
            role = await require_member(conn, org_id, user, ANY_ROLE)
            team = await _load_team(conn, team_id, org_id)
            if role != OWNER:
                raise forbidden()
            current = dict(zip(_TEAM_KEYS, team))
            name = body.name if "name" in sent else current["name"]
            parent = body.parent_team_id if "parent_team_id" in sent else current["parent_team_id"]
            if parent != current["parent_team_id"]:
                if parent is not None:
                    await require_team_in_org(conn, parent, org_id)
                subtree = await _subtree(conn, team_id)
                if parent is not None and parent in subtree:
                    raise _cycle()  # the team itself or one of its descendants
                # The deepest descendant after the move: parent's level + the subtree's height.
                base = await _level(conn, parent) if parent is not None else 0
                if base + max(subtree.values()) > MAX_DEPTH:
                    raise _too_deep()
            if name == current["name"] and parent == current["parent_team_id"]:
                return team  # unchanged
            cur = await conn.execute(_UPDATE_TEAM, (name, parent, team_id))
            return await cur.fetchone()

    row = await with_deadlock_retry(pool, work)
    return JSONResponse({"team": team_json(row)})


async def delete_team(request: Request) -> Response:
    # No request body: anything sent is ignored, never parsed.
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    team_id = request.path_params["team_id"]
    pool = request.app.state.pool
    async with pool.connection() as conn:
        role = await require_member(conn, org_id, user, ANY_ROLE)
        await _load_team(conn, team_id, org_id)
        if role != OWNER:
            raise forbidden()

    async def work(conn: AsyncConnection) -> None:
        async with conn.transaction():
            await conn.execute(_LOCK_ORG, (org_id,))
            role = await require_member(conn, org_id, user, ANY_ROLE)
            await _load_team(conn, team_id, org_id)
            if role != OWNER:
                raise forbidden()
            # Lock order: organization -> team row (never an event lock). Taken BEFORE the
            # emptiness check: an event create / move holding the row FOR KEY SHARE commits
            # first and is then seen here (409).
            await conn.execute(_LOCK_TEAM, (team_id,))
            cur = await conn.execute(_TEAM_IS_EMPTY, {"id": team_id})
            if not (await cur.fetchone())[0]:
                raise _not_empty()
            # Memberships go with the team (ON DELETE CASCADE); they never block deletion.
            await conn.execute(_DELETE_TEAM, (team_id,))

    try:
        await with_deadlock_retry(pool, work)
    except ForeignKeyViolation:
        # Backstop only (the team row lock above should make this unreachable).
        raise _not_empty() from None
    return Response(status_code=204)
