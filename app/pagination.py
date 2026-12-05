"""Cursor pagination shared by every list endpoint (spec: "Pagination").

Usage in a list handler, AFTER its 401/404/403 checks (read_page raises 400):

    page = read_page(request, f"org-events:{org_id}")
    rows = await (await conn.execute(
        "SELECT ... FROM events WHERE org_id = %s AND seq > %s ORDER BY seq LIMIT %s",
        (org_id, page.after, page.limit + 1),
    )).fetchall()
    return JSONResponse(finish_page(request, f"org-events:{org_id}", page, rows,
                                    seq_of=lambda r: r[SEQ], to_json=event_json))

Rules: `limit` defaults to 50; over 100 is treated as 100; under 1, empty, repeated or
not a plain base-10 integer is 400 `validation_error`. `cursor` must be one this server
issued for this same `scope` (the list and its owner), otherwise 400.

A cursor is URL-safe base64 (no padding) of
    version (1 byte) | sha256(scope)[:8] | last seq (8 bytes, big-endian) | tag (16 bytes)
where tag = HMAC-SHA256(key, everything before it)[:16]. Items come oldest first by the
internal `seq` column, which never leaves the server except inside this signed cursor.

The key is the `cursor_key` row of app_secrets (migration 0006), generated in the
database. Each worker loads it at startup (`load_cursor_key`, one lifespan line). If that
failed, a request that needs the key (to verify a cursor or issue the next one) starts ONE
background reload through the async pool (single-flight per worker) and answers 503
`unavailable` until it succeeds. No blocking I/O ever runs on the event loop, and first
pages that need no cursor are served without the key.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import re
import struct
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import psycopg
from starlette.requests import Request

from app.errors import ApiError

DEFAULT_LIMIT = 50
MAX_LIMIT = 100

_VERSION = 1
_SCOPE_BYTES = 8
_TAG_BYTES = 16
_PAYLOAD = struct.Struct(">B8sQ")  # version, scope digest, last seq
_RAW_LEN = _PAYLOAD.size + _TAG_BYTES  # 33 bytes
_CURSOR_LEN = len(base64.urlsafe_b64encode(b"\0" * _RAW_LEN).rstrip(b"="))  # 44 characters
_MAX_SEQ = 2**63 - 1  # bigint identity columns
_CURSOR_CHARS = re.compile(r"[A-Za-z0-9_-]+")
_LIMIT_CHARS = re.compile(r"-?[0-9]+")

_SELECT_KEY = "SELECT value FROM app_secrets WHERE name = 'cursor_key'"
_STARTUP_TIMEOUT_SECONDS = 3.0


@dataclass(frozen=True)
class Page:
    limit: int
    after: int  # seq of the last row already returned; 0 for the first page


def _invalid(message: str) -> ApiError:
    return ApiError(400, "validation_error", message)


# --- pure core (unit-tested without a database) -----------------------------------------


def _scope_digest(scope: str) -> bytes:
    return hashlib.sha256(scope.encode("utf-8")).digest()[:_SCOPE_BYTES]


def _tag(key: bytes, payload: bytes) -> bytes:
    return hmac.new(key, payload, hashlib.sha256).digest()[:_TAG_BYTES]


def encode_cursor(key: bytes, scope: str, seq: int) -> str:
    if not 1 <= seq <= _MAX_SEQ:
        raise ValueError("seq out of range")
    payload = _PAYLOAD.pack(_VERSION, _scope_digest(scope), seq)
    return base64.urlsafe_b64encode(payload + _tag(key, payload)).rstrip(b"=").decode("ascii")


def decode_cursor(key: bytes, scope: str, text: str) -> int:
    """Return the seq inside a cursor issued for `scope`, or raise 400. Never anything else."""
    if len(text) != _CURSOR_LEN or not text.isascii() or not _CURSOR_CHARS.fullmatch(text):
        raise _invalid("cursor is not valid for this list")
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, TypeError):
        raise _invalid("cursor is not valid for this list") from None
    if len(raw) != _RAW_LEN:
        raise _invalid("cursor is not valid for this list")
    payload, tag = raw[: _PAYLOAD.size], raw[_PAYLOAD.size :]
    if not hmac.compare_digest(tag, _tag(key, payload)):
        raise _invalid("cursor is not valid for this list")
    version, digest, seq = _PAYLOAD.unpack(payload)
    if version != _VERSION or not hmac.compare_digest(digest, _scope_digest(scope)):
        raise _invalid("cursor is not valid for this list")
    if not 1 <= seq <= _MAX_SEQ:
        raise _invalid("cursor is not valid for this list")
    # Base64 has several spellings of the same bytes (unused trailing bits): accept only ours.
    if encode_cursor(key, scope, seq) != text:
        raise _invalid("cursor is not valid for this list")
    return seq


def parse_limit(values: Sequence[str]) -> int:
    """`limit` query values (as sent, possibly repeated) -> 1..100, or raise 400."""
    if not values:
        return DEFAULT_LIMIT
    if len(values) != 1:
        raise _invalid("limit must be given at most once")
    text = values[0]
    # ASCII digits only: int() would also accept " 5", "+5", "1_0" and non-ASCII digits.
    if not text.isascii() or not _LIMIT_CHARS.fullmatch(text):
        raise _invalid("limit must be an integer from 1; values over 100 are treated as 100")
    if text.startswith("-"):
        raise _invalid("limit must be an integer from 1; values over 100 are treated as 100")
    digits = text.lstrip("0")
    if not digits:
        raise _invalid("limit must be an integer from 1; values over 100 are treated as 100")
    if len(digits) > 3:
        return MAX_LIMIT
    return min(int(digits), MAX_LIMIT)


def parse_page(key_source: Callable[[], bytes], scope: str,
               limit_values: Sequence[str], cursor_values: Sequence[str]) -> Page:
    limit = parse_limit(limit_values)
    if not cursor_values:
        return Page(limit=limit, after=0)
    if len(cursor_values) != 1:
        raise _invalid("cursor must be given at most once")
    if cursor_values[0] == "":
        raise _invalid("cursor is not valid for this list")
    return Page(limit=limit, after=decode_cursor(key_source(), scope, cursor_values[0]))


def build_page(key_source: Callable[[], bytes], scope: str, page: Page, rows: Sequence[Any],
               seq_of: Callable[[Any], int], to_json: Callable[[Any], Any]) -> dict[str, Any]:
    visible = list(rows[: page.limit])
    next_cursor = None
    if len(rows) > page.limit and visible:
        next_cursor = encode_cursor(key_source(), scope, int(seq_of(visible[-1])))
    return {"items": [to_json(row) for row in visible], "next_cursor": next_cursor}


# --- key loading -------------------------------------------------------------------------


def _as_key(value: str) -> bytes:
    key = value.encode("utf-8")
    if len(key) < 32:
        raise ValueError("cursor key too short")
    return key


async def load_cursor_key(pool: Any) -> bytes | None:
    """Startup: read the key through the pool, or return None (never raise, never stall long)."""
    try:
        async with asyncio.timeout(_STARTUP_TIMEOUT_SECONDS):
            async with pool.connection() as conn:
                cur = await conn.execute(_SELECT_KEY)
                row = await cur.fetchone()
        return _as_key(row[0]) if row else None
    except (TimeoutError, psycopg.Error, ValueError):
        return None


_RELOAD_ATTR = "cursor_key_reload"


async def _reload_key(state: Any) -> None:
    key = await load_cursor_key(state.pool)
    if key is not None:
        state.cursor_key = key


def _unavailable() -> ApiError:
    return ApiError(503, "unavailable", "Service is starting; retry shortly",
                    headers={"Retry-After": "1"})


def _key_for(request: Request) -> Callable[[], bytes]:
    state = request.app.state

    def source() -> bytes:
        key = getattr(state, "cursor_key", None)
        if key is not None:
            return key
        task = getattr(state, _RELOAD_ATTR, None)
        if task is None or task.done():
            # Single-flight: at most one reload per worker at a time. The task holds a
            # pooled connection only for one indexed read.
            setattr(state, _RELOAD_ATTR, asyncio.get_running_loop().create_task(_reload_key(state)))
        raise _unavailable()

    return source


# --- the contract used by every list handler ---------------------------------------------


def read_page(request: Request, scope: str) -> Page:
    """Parse `?limit=` and `?cursor=` for the list bound to `scope`, or raise 400."""
    params = request.query_params
    return parse_page(_key_for(request), scope, params.getlist("limit"), params.getlist("cursor"))


def finish_page(request: Request, scope: str, page: Page, rows: Sequence[Any],
                seq_of: Callable[[Any], int], to_json: Callable[[Any], Any]) -> dict[str, Any]:
    """Given up to page.limit + 1 rows in seq order, return {"items", "next_cursor"}."""
    return build_page(_key_for(request), scope, page, rows, seq_of, to_json)
