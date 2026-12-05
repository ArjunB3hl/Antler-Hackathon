"""Pagination for the webhooks lists: the shared contract (app.pagination) once it is merged.

Until the shared foundation (`app/pagination.py`, identity-events area) is on this branch,
an INTERIM implementation with the same interface is used: `read_page(request, scope)` and
`finish_page(request, scope, page, rows, seq_of, to_json)`. Its cursors are HMAC-signed
(the key is derived from the database password, so all workers agree) and bound to the
scope; anything else is a 400. Delete the fallback once app.pagination is present.
"""

from __future__ import annotations

try:  # the shared contract wins whenever it exists
    from app.pagination import Page, finish_page, read_page  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - exercised only until the foundation is merged
    import base64
    import functools
    import hashlib
    import hmac
    import re
    import struct
    from collections.abc import Callable, Sequence
    from dataclasses import dataclass
    from typing import Any

    from starlette.requests import Request

    from app.config import load_settings
    from app.errors import ApiError

    _PAYLOAD = struct.Struct(">8sQ")
    _CURSOR = re.compile(r"[A-Za-z0-9_-]{1,64}")
    _LIMIT = re.compile(r"[0-9]{1,12}")

    @dataclass(frozen=True)
    class Page:  # type: ignore[no-redef]
        limit: int
        after: int

    def _invalid(message: str) -> ApiError:
        return ApiError(400, "validation_error", message)

    @functools.lru_cache(maxsize=1)
    def _key() -> bytes:
        secret = load_settings().database.read_password().encode("utf-8")
        return hashlib.sha256(b"gatehouse-webhooks-interim-cursor:" + secret).digest()

    def _sign(scope: str, seq: int) -> str:
        payload = _PAYLOAD.pack(hashlib.sha256(scope.encode()).digest()[:8], seq)
        tag = hmac.new(_key(), payload, hashlib.sha256).digest()[:16]
        return base64.urlsafe_b64encode(payload + tag).rstrip(b"=").decode("ascii")

    def read_page(request: Request, scope: str) -> Page:  # type: ignore[no-redef]
        limits = request.query_params.getlist("limit")
        cursors = request.query_params.getlist("cursor")
        if len(limits) > 1 or len(cursors) > 1:
            raise _invalid("limit and cursor may each be given at most once")
        limit = 50
        if limits:
            if not _LIMIT.fullmatch(limits[0]) or int(limits[0]) < 1:
                raise _invalid("limit must be an integer from 1; values over 100 are treated as 100")
            limit = min(int(limits[0]), 100)
        if not cursors:
            return Page(limit=limit, after=0)
        text = cursors[0]
        if not _CURSOR.fullmatch(text):
            raise _invalid("cursor is not valid for this list")
        try:
            raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
        except ValueError:
            raise _invalid("cursor is not valid for this list") from None
        if len(raw) != _PAYLOAD.size + 16:
            raise _invalid("cursor is not valid for this list")
        _digest, seq = _PAYLOAD.unpack(raw[: _PAYLOAD.size])
        if not 1 <= seq < 2**63 or not hmac.compare_digest(_sign(scope, seq), text):
            raise _invalid("cursor is not valid for this list")
        return Page(limit=limit, after=seq)

    def finish_page(  # type: ignore[no-redef]
        request: Request, scope: str, page: Page, rows: Sequence[Any],
        seq_of: Callable[[Any], int], to_json: Callable[[Any], Any],
    ) -> dict[str, Any]:
        visible = list(rows[: page.limit])
        next_cursor = _sign(scope, int(seq_of(visible[-1]))) if len(rows) > page.limit and visible else None
        return {"items": [to_json(r) for r in visible], "next_cursor": next_cursor}

__all__ = ["Page", "finish_page", "read_page"]
