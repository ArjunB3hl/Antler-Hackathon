"""TEMP: stand-in for app.pagination until the identity-events writer's module is merged.

Implements exactly the shared contract (read_page / finish_page / Page), so the
attendee list switches to the real module by import alone (see app.routes.attendees)
and this file is then deleted. Cursors are opaque and HMAC-signed and bind a position
to a scope. The key is derived from the database password file, which every worker
can read and which never leaves the stack; the real module keeps its own key in the
database (migration 0006).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from functools import lru_cache

from starlette.requests import Request

from app.config import load_settings
from app.errors import ApiError

DEFAULT_LIMIT = 50
MAX_LIMIT = 100
_INTEGER = re.compile(r"-?[0-9]{1,12}")


@dataclass(frozen=True)
class Page:
    limit: int
    after: int


def _invalid(message: str) -> ApiError:
    return ApiError(400, "validation_error", message)


@lru_cache(maxsize=1)
def _key() -> bytes:
    secret = load_settings().database.read_password().encode("utf-8")
    return hashlib.sha256(b"gatehouse-door-temp-cursor\x00" + secret).digest()


def _sign(payload: bytes) -> str:
    return hmac.new(_key(), payload, hashlib.sha256).hexdigest()[:32]


def _encode(scope: str, after: int) -> str:
    payload = json.dumps({"s": scope, "a": after}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=") + "." + _sign(payload)


def _decode(scope: str, cursor: str) -> int:
    body, dot, signature = cursor.partition(".")
    if not dot or len(cursor) > 512:
        raise _invalid("cursor is not valid")
    try:
        payload = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
    except (binascii.Error, ValueError):
        raise _invalid("cursor is not valid") from None
    if not hmac.compare_digest(_sign(payload), signature):
        raise _invalid("cursor is not valid")
    data = json.loads(payload)
    if data.get("s") != scope or not isinstance(data.get("a"), int):
        raise _invalid("cursor is not valid")
    return data["a"]


def read_page(request: Request, scope: str) -> Page:
    raw_limit = request.query_params.get("limit")
    if raw_limit is None:
        limit = DEFAULT_LIMIT
    else:
        if not _INTEGER.fullmatch(raw_limit):
            raise _invalid("limit must be an integer")
        limit = int(raw_limit)
        if limit < 1:
            raise _invalid("limit must be at least 1")
        limit = min(limit, MAX_LIMIT)
    cursor = request.query_params.get("cursor")
    after = 0 if cursor is None else _decode(scope, cursor)
    return Page(limit, after)


def finish_page(request: Request, scope: str, page: Page, rows: list, seq_of, to_json) -> dict:
    has_more = len(rows) > page.limit
    rows = rows[: page.limit]
    next_cursor = _encode(scope, seq_of(rows[-1])) if has_more and rows else None
    return {"items": [to_json(row) for row in rows], "next_cursor": next_cursor}
