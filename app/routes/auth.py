"""POST /api/auth/register, POST /api/auth/login, POST /api/auth/logout and GET /api/me.

Every handler follows the same order, top to bottom: authenticate, load the
resource, check permission, parse and validate the body, then detect state
conflicts. That is the spec's precedence 401, 404, 403, 400, 409.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Annotated, Any

from pydantic import AfterValidator
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.auth import authenticate, authenticate_session, unauthenticated
from app.errors import ApiError
from app.http import StrictBody, discard_body, format_timestamp, read_json_object
from app.identity import email_key
from app.login_limit import LOGIN_WINDOW_SECONDS, is_blocked, retry_after_seconds
from app.security import hash_password, new_session_token, verify_password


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


# --- login and logout -------------------------------------------------------

MAX_EMAIL_LENGTH = 254
MAX_PASSWORD_LENGTH = 1024


class LoginBody(StrictBody):
    # Any two strings: registration's shape rules are not applied, so a short
    # password or malformed email is a failed login (401), never a 400.
    email: str
    password: str


_RESERVE_LOCK = "SELECT pg_advisory_xact_lock(%s)"
_PRUNE_ATTEMPTS = """
DELETE FROM login_attempts
WHERE email_key = %s AND attempted_at <= now() - make_interval(secs => %s)
"""
_ATTEMPTS_IN_WINDOW = """
SELECT extract(epoch FROM attempted_at + make_interval(secs => %s) - now())::float8
FROM login_attempts
WHERE email_key = %s AND attempted_at > now() - make_interval(secs => %s)
ORDER BY attempted_at
"""
_RESERVE_ATTEMPT = "INSERT INTO login_attempts (email_key) VALUES (%s) RETURNING id"
_USER_BY_KEY = """
SELECT id, email, name, created_at, password_hash FROM users WHERE email_normalized = %s
"""
_RELEASE_ATTEMPT = "DELETE FROM login_attempts WHERE id = %s"
_REVOKE_SESSION = """
UPDATE sessions SET revoked_at = now() WHERE token_hash = %s AND revoked_at IS NULL
"""


def _lock_id(key: str) -> int:
    """A signed 64-bit advisory-lock id for one email key."""
    digest = hashlib.sha256(b"gatehouse-login:" + key.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


async def _reserve_attempt(conn, key: str) -> tuple[int, Any]:
    """Under a per-key lock: refuse with 429 if blocked, else record this attempt.

    Returns (reservation id, user row or None). The reservation is the record of a
    failed login unless the password check succeeds and removes it.
    """
    async with conn.transaction():
        # The lock is the transaction's first statement, so the count below sees
        # every attempt committed before it: concurrent attempts cannot slip past.
        await conn.execute(_RESERVE_LOCK, (_lock_id(key),))
        await conn.execute(_PRUNE_ATTEMPTS, (key, LOGIN_WINDOW_SECONDS))
        cur = await conn.execute(
            _ATTEMPTS_IN_WINDOW, (LOGIN_WINDOW_SECONDS, key, LOGIN_WINDOW_SECONDS)
        )
        remaining = [row[0] for row in await cur.fetchall()]
        if is_blocked(len(remaining)):
            raise ApiError(
                429,
                "rate_limited",
                "Too many failed logins for this email; try again later",
                headers={"Retry-After": str(retry_after_seconds(remaining))},
            )
        cur = await conn.execute(_RESERVE_ATTEMPT, (key,))
        (reservation_id,) = await cur.fetchone()
        cur = await conn.execute(_USER_BY_KEY, (key,))
        user_row = await cur.fetchone()
    return reservation_id, user_row


async def login(request: Request) -> JSONResponse:
    # Order: body (400), rate limit (429), credentials (401).
    body = await read_json_object(request, LoginBody)

    # No account can have such an email, and Postgres cannot store NUL or index
    # arbitrarily long keys: fail without touching the database.
    if len(body.email) > MAX_EMAIL_LENGTH or "\x00" in body.email:
        raise unauthenticated()

    key = email_key(body.email)
    pool = request.app.state.pool
    async with pool.connection() as conn:
        reservation_id, user_row = await _reserve_attempt(conn, key)

    # Exactly one argon2 verification, with or without an account, and no pooled
    # connection held while it runs. Oversized passwords cannot match: not hashed.
    limiter = request.app.state.hash_limiter
    if len(body.password) > MAX_PASSWORD_LENGTH:
        raise unauthenticated()
    if user_row is None:
        await verify_password(request.app.state.dummy_password_hash, body.password, limiter)
        raise unauthenticated()
    user_id, email, name, created_at, password_hash = user_row
    if not await verify_password(password_hash, body.password, limiter):
        raise unauthenticated()

    token, digest = new_session_token()
    async with pool.connection() as conn:
        async with conn.transaction():
            # A successful login is not a failed login: drop its reservation.
            await conn.execute(_RELEASE_ATTEMPT, (reservation_id,))
            await conn.execute(_INSERT_SESSION, (digest, user_id))

    user = {"id": user_id, "email": email, "name": name, "created_at": created_at}
    return JSONResponse({"user": user_json(user), "token": token})


async def logout(request: Request) -> Response:
    session = await authenticate_session(request)
    # Any body is ignored, but read and dropped first so a client still writing
    # it receives the response instead of a reset (see finding T1).
    await discard_body(request)
    async with request.app.state.pool.connection() as conn:
        cur = await conn.execute(_REVOKE_SESSION, (session.token_digest,))
        revoked = cur.rowcount
    if revoked != 1:
        # Revoked by a concurrent logout between authentication and this update.
        raise unauthenticated()
    return Response(status_code=204)
