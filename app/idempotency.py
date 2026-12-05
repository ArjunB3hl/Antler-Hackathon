"""Per-user idempotency keys for routes that take an `Idempotency-Key` header.

- `lookup` (no lock, before any other check) returns the stored record for (user, key).
  A record with the same fingerprint is replayed verbatim: stored status, stored bytes.
- Inside the write transaction, `lock` takes a transaction-scoped advisory lock on a
  64-bit hash of (user, key), so concurrent requests with one key run one after another;
  the caller then calls `lookup` again under the lock.
- `store` writes the record for a 201 in the same transaction as the effect. A failed
  request stores nothing, so it does not use up its key.
- Records are kept indefinitely (the spec requires at least 24 hours).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from psycopg import AsyncConnection
from starlette.requests import Request
from starlette.responses import Response

from app.errors import ApiError

HEADER = "idempotency-key"
MAX_KEY_LENGTH = 255


def parse_key(request: Request) -> str:
    """The Idempotency-Key header: exactly one, 1 to 255 printable ASCII (0x20-0x7E), else 400."""
    values = request.headers.getlist(HEADER)
    if len(values) != 1:
        raise ApiError(400, "validation_error", "Exactly one Idempotency-Key header is required")
    key = values[0]
    if not 1 <= len(key) <= MAX_KEY_LENGTH or any(not 0x20 <= ord(ch) <= 0x7E for ch in key):
        raise ApiError(
            400, "validation_error", "Idempotency-Key must be 1 to 255 printable ASCII characters"
        )
    return key


def fingerprint(canonical: Any) -> bytes:
    """SHA-256 of a canonical JSON rendering of the already-normalized request."""
    text = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).digest()


@dataclass(frozen=True)
class Stored:
    fingerprint: bytes
    status_code: int
    body: str

    def response(self) -> Response:
        return Response(self.body.encode("utf-8"), self.status_code, media_type="application/json")


_LOOKUP = (
    "SELECT fingerprint, status_code, response_body FROM idempotency_keys "
    "WHERE user_id = %s AND key = %s"
)
# User ids are fixed-format UUIDs (no ':'), so "user:key" is unambiguous.
_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))"
_STORE = """
INSERT INTO idempotency_keys (user_id, key, fingerprint, status_code, response_body, order_id)
VALUES (%s, %s, %s, %s, %s, %s)
"""


async def lookup(conn: AsyncConnection, user_id: str, key: str) -> Stored | None:
    cur = await conn.execute(_LOOKUP, (user_id, key))
    row = await cur.fetchone()
    if row is None:
        return None
    return Stored(bytes(row[0]), row[1], row[2])


async def lock(conn: AsyncConnection, user_id: str, key: str) -> None:
    """Inside a transaction: serialize every request of this user with this key."""
    await conn.execute(_LOCK, (f"{user_id}:{key}",))


async def store(
    conn: AsyncConnection,
    user_id: str,
    key: str,
    request_fingerprint: bytes,
    status_code: int,
    body: str,
    order_id: str | None,
) -> None:
    await conn.execute(_STORE, (user_id, key, request_fingerprint, status_code, body, order_id))


def conflict() -> ApiError:
    return ApiError(
        409, "idempotency_conflict", "This Idempotency-Key was already used for a different request"
    )
