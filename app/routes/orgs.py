"""POST /api/orgs and GET /api/orgs/{orgId}.

Handler order, top to bottom: authenticate (401), load the resource (404), check
permission (403), parse the body (400), detect state conflicts (409).
"""

from __future__ import annotations

import uuid
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from app.auth import authenticate
from app.errors import ApiError
from app.http import StrictBody, format_timestamp, read_json_object
from app.orgs import ANY_ROLE, OWNER, require_member
from app.validation import Label, Slug


class CreateOrgBody(StrictBody):
    name: Label
    slug: Slug


def org_json(org: dict[str, Any], role: str) -> dict[str, str]:
    """The only serializer for organizations. `role` is the caller's role in it."""
    return {
        "id": org["id"],
        "name": org["name"],
        "slug": org["slug"],
        "created_at": format_timestamp(org["created_at"]),
        "role": role,
    }


_INSERT_ORG = """
INSERT INTO organizations (id, name, slug)
VALUES (%s, %s, %s)
ON CONFLICT (slug) DO NOTHING
RETURNING id, name, slug, created_at
"""

_INSERT_MEMBERSHIP = "INSERT INTO memberships (org_id, user_id, role) VALUES (%s, %s, %s)"

_SELECT_ORG = "SELECT id, name, slug, created_at FROM organizations WHERE id = %s"


async def create_org(request: Request) -> JSONResponse:
    user = await authenticate(request)
    body = await read_json_object(request, CreateOrgBody)

    # The org and its owner membership commit together. The unique index on slug
    # decides duplicates, also when two creations race.
    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            cur = await conn.execute(_INSERT_ORG, (str(uuid.uuid4()), body.name, body.slug))
            row = await cur.fetchone()
            if row is None:
                raise ApiError(409, "slug_taken", "An organization with this slug already exists")
            org = dict(zip(("id", "name", "slug", "created_at"), row))
            await conn.execute(_INSERT_MEMBERSHIP, (org["id"], user["id"], OWNER))

    return JSONResponse({"org": org_json(org, OWNER)}, status_code=201)


async def get_org(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    async with request.app.state.pool.connection() as conn:
        role = await require_member(conn, org_id, user, ANY_ROLE)
        cur = await conn.execute(_SELECT_ORG, (org_id,))
        row = await cur.fetchone()
    org = dict(zip(("id", "name", "slug", "created_at"), row))
    return JSONResponse({"org": org_json(org, role)})
