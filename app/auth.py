"""Bearer-token authentication: the first check in every authenticated handler."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from starlette.requests import Request

from app.errors import ApiError
from app.security import token_digest

MAX_TOKEN_LENGTH = 512
# RFC 6750 token68 characters. Anything else cannot be a token we issued.
_TOKEN68 = re.compile(r"[A-Za-z0-9\-._~+/]+=*")

_SESSION_USER = """
SELECT u.id, u.email, u.name, u.created_at
FROM sessions s
JOIN users u ON u.id = s.user_id
WHERE s.token_hash = %s
  AND s.expires_at > now()
  AND s.revoked_at IS NULL
"""


def unauthenticated() -> ApiError:
    """The single 401 used for every authentication failure, whatever the cause."""
    return ApiError(
        401,
        "unauthenticated",
        "Missing, invalid or expired token",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _bearer_token(request: Request) -> str:
    values = request.headers.getlist("authorization")
    if len(values) != 1:
        raise unauthenticated()
    parts = values[0].split(" ")
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise unauthenticated()
    token = parts[1]
    if not 1 <= len(token) <= MAX_TOKEN_LENGTH or not _TOKEN68.fullmatch(token):
        raise unauthenticated()
    return token


@dataclass(frozen=True)
class Session:
    """The authenticated caller and the digest of the session that authenticated them."""

    user: dict[str, Any]
    token_digest: bytes = field(repr=False)


async def authenticate_session(request: Request) -> Session:
    """Return the caller and their session digest, or raise 401."""
    digest = token_digest(_bearer_token(request))
    async with request.app.state.pool.connection() as conn:
        cur = await conn.execute(_SESSION_USER, (digest,))
        row = await cur.fetchone()
    if row is None:
        raise unauthenticated()
    user_id, email, name, created_at = row
    user = {"id": user_id, "email": email, "name": name, "created_at": created_at}
    return Session(user=user, token_digest=digest)


async def authenticate(request: Request) -> dict[str, Any]:
    """Return the caller's user row (id, email, name, created_at), or raise 401."""
    return (await authenticate_session(request)).user
