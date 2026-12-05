"""POST /api/auth/register and GET /api/me.

Every handler follows the same order, top to bottom: authenticate, load the
resource, check permission, parse and validate the body, then detect state
conflicts. That is the spec's precedence 401, 404, 403, 400, 409.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from pydantic import AfterValidator
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.auth import authenticate
from app.errors import ApiError
from app.http import StrictBody, format_timestamp, read_json_object
from app.identity import email_key
from app.security import hash_password, new_session_token


def _has_control(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _check_email(value: str) -> str:
    if not 3 <= len(value) <= 254:
        raise ValueError("must be 3 to 254 characters")
    if any(ch.isspace() for ch in value) or _has_control(value):
        raise ValueError("must not contain whitespace or control characters")
    local, at, domain = value.partition("@")
    if not at or not local or not domain or "@" in domain:
        raise ValueError("must contain exactly one @ with text on both sides")
    return value


def _check_password(value: str) -> str:
    # Counted in Unicode code points; nothing is trimmed.
    if not 10 <= len(value) <= 1024:
        raise ValueError("must be 10 to 1,024 characters")
    return value


def _check_name(value: str) -> str:
    if not 1 <= len(value) <= 200:
        raise ValueError("must be 1 to 200 characters")
    if value.isspace():
        raise ValueError("must contain a non-whitespace character")
    if _has_control(value):
        raise ValueError("must not contain control characters")
    return value


Email = Annotated[str, AfterValidator(_check_email)]
Password = Annotated[str, AfterValidator(_check_password)]
Name = Annotated[str, AfterValidator(_check_name)]


class RegisterBody(StrictBody):
    email: Email
    password: Password
    name: Name


def user_json(user: dict[str, Any]) -> dict[str, str]:
    """The only serializer for users. Never includes a password hash or token."""
    return {
        "id": user["id"],
        "email": user["email"],
        "name": user["name"],
        "created_at": format_timestamp(user["created_at"]),
    }


_INSERT_USER = """
INSERT INTO users (id, email, email_normalized, name, password_hash)
VALUES (%s, %s, %s, %s, %s)
ON CONFLICT (email_normalized) DO NOTHING
RETURNING id, email, name, created_at
"""

_INSERT_SESSION = """
INSERT INTO sessions (token_hash, user_id, expires_at)
VALUES (%s, %s, now() + interval '24 hours')
"""


async def register(request: Request) -> JSONResponse:
    # No authentication, resource or permission check: anyone may register.
    body = await read_json_object(request, RegisterBody)

    # Hash before taking a connection, so a slow hash never holds a pooled connection.
    password_hash = await hash_password(body.password, request.app.state.hash_limiter)
    token, digest = new_session_token()

    # The user and their first session commit together or not at all.
    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            cur = await conn.execute(
                _INSERT_USER,
                (str(uuid.uuid4()), body.email, email_key(body.email), body.name, password_hash),
            )
            row = await cur.fetchone()
            if row is None:
                raise ApiError(409, "email_taken", "An account with this email already exists")
            user_id, email, name, created_at = row
            await conn.execute(_INSERT_SESSION, (digest, user_id))

    user = {"id": user_id, "email": email, "name": name, "created_at": created_at}
    return JSONResponse({"user": user_json(user), "token": token}, status_code=201)


async def me(request: Request) -> JSONResponse:
    user = await authenticate(request)
    return JSONResponse({"user": user_json(user)})
