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


_EMAIL_TAKEN = "SELECT 1 FROM users WHERE email_normalized = %s"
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

    # A taken email is refused before hashing (audit 12): one cheap read, no argon2 spent.
    # The unique constraint below still decides a concurrent race.
    async with request.app.state.pool.connection() as conn:
        cur = await conn.execute(_EMAIL_TAKEN, (email_key(body.email),))
        if await cur.fetchone() is not None:
            raise ApiError(409, "email_taken", "An account with this email already exists")

    # Hash without holding a connection, so a slow hash never holds a pooled connection.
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


_KEY_LOCK = "SELECT pg_advisory_xact_lock(%s)"
# Read AFTER the lock is held: clock_timestamp() is the real current time, unlike now(),
# which is the transaction start and may predate the wait for the lock. The CTE holds a
# volatile function, so Postgres evaluates it exactly once.
_WINDOW = """
WITH clock AS (SELECT clock_timestamp() AS t)
SELECT clock.t,
       extract(epoch FROM a.attempted_at + make_interval(secs => %(window)s) - clock.t)::float8
FROM clock
LEFT JOIN login_attempts a
       ON a.email_key = %(key)s AND a.attempted_at > clock.t - make_interval(secs => %(window)s)
ORDER BY a.attempted_at NULLS FIRST
"""
_PRUNE_ATTEMPTS = """
DELETE FROM login_attempts
WHERE email_key = %s AND attempted_at <= %s - make_interval(secs => %s)
"""
# Expired rows of any key, a bounded batch per recorded failure (audit 11): keys that are never
# tried again cannot grow the table without bound. SKIP LOCKED: concurrent sweeps never wait.
_PRUNE_ANY_EXPIRED = """
DELETE FROM login_attempts WHERE id IN (
    SELECT id FROM login_attempts WHERE attempted_at <= %s - make_interval(secs => %s)
    LIMIT 200 FOR UPDATE SKIP LOCKED)
"""
_RECORD_FAILURE = "INSERT INTO login_attempts (email_key, attempted_at) VALUES (%s, %s)"
_USER_BY_KEY = """
SELECT id, email, name, created_at, password_hash FROM users WHERE email_normalized = %s
"""
_REVOKE_SESSION = """
UPDATE sessions SET revoked_at = now() WHERE token_hash = %s AND revoked_at IS NULL
"""


def _lock_id(key: str) -> int:
    """A signed 64-bit advisory-lock id for one email key."""
    digest = hashlib.sha256(b"gatehouse-login:" + key.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def _rate_limited(seconds_until_expiry: list[float]) -> ApiError:
    return ApiError(
        429,
        "rate_limited",
        "Too many failed logins for this email; try again later",
        headers={"Retry-After": str(retry_after_seconds(seconds_until_expiry))},
    )


async def _locked_window(conn, key: str) -> tuple[Any, list[float]]:
    """Inside a transaction: take the per-key lock, then read the clock and the key's
    failures in the trailing window. Returns (clock, seconds each failure has left, oldest first)."""
    await conn.execute(_KEY_LOCK, (_lock_id(key),))
    cur = await conn.execute(_WINDOW, {"window": LOGIN_WINDOW_SECONDS, "key": key})
    rows = await cur.fetchall()
    clock = rows[0][0]
    return clock, [left for _, left in rows if left is not None]


async def _precheck(conn, key: str) -> Any:
    """Short transaction: 429 if the key is blocked (nothing written), else the user row or None."""
    async with conn.transaction():
        _, remaining = await _locked_window(conn, key)
        if is_blocked(len(remaining)):
            raise _rate_limited(remaining)
        cur = await conn.execute(_USER_BY_KEY, (key,))
        return await cur.fetchone()


async def _record_mismatch(conn, key: str) -> ApiError:
    """The only writer of login_attempts: one completed credential mismatch.

    Under the lock, prune the key's expired rows, re-count (attempts that completed while
    this one was verifying count too), and either refuse with 429 (nothing recorded) or
    record one failure stamped with the clock read under the lock and answer 401. A key
    therefore never holds more than LOGIN_FAILURE_LIMIT rows inside the window.
    """
    async with conn.transaction():
        clock, remaining = await _locked_window(conn, key)
        await conn.execute(_PRUNE_ATTEMPTS, (key, clock, LOGIN_WINDOW_SECONDS))
        if is_blocked(len(remaining)):
            return _rate_limited(remaining)
        await conn.execute(_RECORD_FAILURE, (key, clock))
        await conn.execute(_PRUNE_ANY_EXPIRED, (clock, LOGIN_WINDOW_SECONDS))
    return unauthenticated()


async def login(request: Request) -> JSONResponse:
    # Order: body (400), rate limit (429), credentials (401).
    body = await read_json_object(request, LoginBody)

    # No account can have such an email, and Postgres cannot store NUL or index
    # arbitrarily long keys: fail without touching the database, never counted (O2 open).
    if len(body.email) > MAX_EMAIL_LENGTH or "\x00" in body.email:
        raise unauthenticated()

    key = email_key(body.email)
    pool = request.app.state.pool
    async with pool.connection() as conn:
        user_row = await _precheck(conn, key)

    # An oversized password cannot match any stored hash: the same 401, without hashing and
    # without recording an attempt, so it can never contribute to a block (audit 11).
    if len(body.password) > MAX_PASSWORD_LENGTH:
        raise unauthenticated()

    # Exactly one argon2 verification per attempt, with or without an account, outside any
    # transaction and without a pooled connection.
    limiter = request.app.state.hash_limiter
    if user_row is None:
        await verify_password(request.app.state.dummy_password_hash, body.password, limiter)
        matched = False
    else:
        matched = await verify_password(user_row[4], body.password, limiter)

    if not matched:
        async with pool.connection() as conn:
            raise await _record_mismatch(conn, key)

    # Success re-checks the block under the per-email lock, by the database clock: ten
    # mismatches that completed while this attempt was verifying make it 429 too (F3). It
    # never writes login_attempts: a refusal or a failed session insert rolls back and
    # leaves no failed login.
    user_id, email, name, created_at, _ = user_row
    token, digest = new_session_token()
    async with pool.connection() as conn:
        async with conn.transaction():
            _, remaining = await _locked_window(conn, key)
            if is_blocked(len(remaining)):
                raise _rate_limited(remaining)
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
