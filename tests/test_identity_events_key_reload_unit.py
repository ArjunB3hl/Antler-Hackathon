"""Astra CURSOR-IO and LOGIN-VERIFY, without a running stack.

- A cursor-key cache miss never blocks the event loop: the request gets 503 at once, ONE
  background reload runs through the (async) pool, and other coroutines keep running.
- verify_password: only a mismatch is False; an invalid stored hash raises (500 path).
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("starlette")
pytest.importorskip("argon2")

import anyio  # noqa: E402
from starlette.requests import Request  # noqa: E402

from app.errors import ApiError  # noqa: E402
from app.pagination import Page, encode_cursor, finish_page, read_page  # noqa: E402
from app.security import hash_password, verify_password  # noqa: E402

KEY_TEXT = "k" * 72
SCOPE = "org-events:abc"


class SlowPool:
    """Async pool stand-in whose key read takes `delay` seconds (awaited, not blocking)."""

    def __init__(self, delay: float) -> None:
        self.delay = delay
        self.reads = 0

    @contextlib.asynccontextmanager
    async def connection(self):
        pool = self

        class Conn:
            async def execute(self, sql):
                pool.reads += 1
                await asyncio.sleep(pool.delay)

                class Cur:
                    async def fetchone(self):
                        return (KEY_TEXT,)

                return Cur()

        yield Conn()


def request_for(app, query: bytes) -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "query_string": query,
                    "headers": [], "app": app})


def test_cache_miss_answers_503_at_once_and_reloads_once_in_background():
    async def scenario():
        app = SimpleNamespace(state=SimpleNamespace(pool=SlowPool(0.5), cursor_key=None))
        cursor = encode_cursor(KEY_TEXT.encode(), SCOPE, 7)
        ticks = 0

        async def ticker():  # stands in for concurrent GET /api/health
            nonlocal ticks
            for _ in range(20):
                await asyncio.sleep(0.02)
                ticks += 1

        tick_task = asyncio.create_task(ticker())
        started = time.perf_counter()
        for _ in range(25):
            with pytest.raises(ApiError) as info:
                read_page(request_for(app, f"cursor={cursor}".encode()), SCOPE)
            assert info.value.status_code == 503
        assert time.perf_counter() - started < 0.1  # never waited for the database
        # First pages need no key at all.
        assert read_page(request_for(app, b"limit=5"), SCOPE) == Page(limit=5, after=0)
        await tick_task
        assert ticks == 20  # the loop kept running while the reload was in flight
        await asyncio.sleep(0.6)
        assert app.state.pool.reads == 1  # single-flight
        assert app.state.cursor_key == KEY_TEXT.encode()
        assert read_page(request_for(app, f"cursor={cursor}".encode()), SCOPE) == Page(limit=50, after=7)
        out = finish_page(request_for(app, b""), SCOPE, Page(limit=1, after=0), [(1,), (2,)],
                          seq_of=lambda r: r[0], to_json=lambda r: r[0])
        assert out["items"] == [1] and out["next_cursor"]

    asyncio.run(scenario())


def test_failed_reload_is_retried_by_a_later_request():
    async def scenario():
        class DownPool:
            reads = 0

            @contextlib.asynccontextmanager
            async def connection(self):
                DownPool.reads += 1
                raise __import__("psycopg").OperationalError("down")
                yield  # pragma: no cover

        app = SimpleNamespace(state=SimpleNamespace(pool=DownPool(), cursor_key=None))
        cursor = encode_cursor(KEY_TEXT.encode(), SCOPE, 3)
        for _ in range(2):
            with pytest.raises(ApiError) as info:
                read_page(request_for(app, f"cursor={cursor}".encode()), SCOPE)
            assert info.value.status_code == 503
            await asyncio.sleep(0.05)
        assert DownPool.reads == 2 and app.state.cursor_key is None

    asyncio.run(scenario())


def test_verify_password_only_mismatch_is_false():
    async def scenario():
        limiter = anyio.CapacityLimiter(1)
        stored = await hash_password("correct horse battery", limiter)
        assert await verify_password(stored, "correct horse battery", limiter) is True
        assert await verify_password(stored, "wrong password here", limiter) is False
        for broken in ("not-a-hash", "$argon2id$v=19$m=1,t=1,p=1$bad$bad", ""):
            with pytest.raises(Exception):
                await verify_password(broken, "correct horse battery", limiter)

    asyncio.run(scenario())


def test_first_page_that_needs_a_next_cursor_is_503_on_a_key_miss():
    """Only a first page with no continuation may be served without the key."""
    async def scenario():
        app = SimpleNamespace(state=SimpleNamespace(pool=SlowPool(0.01), cursor_key=None))
        page = read_page(request_for(app, b"limit=1"), SCOPE)
        # Fits in one response: no key needed.
        out = finish_page(request_for(app, b""), SCOPE, page, [(1,)],
                          seq_of=lambda r: r[0], to_json=lambda r: r[0])
        assert out == {"items": [1], "next_cursor": None}
        # Needs a continuation: 503, never a page without its cursor.
        with pytest.raises(ApiError) as info:
            finish_page(request_for(app, b""), SCOPE, page, [(1,), (2,)],
                        seq_of=lambda r: r[0], to_json=lambda r: r[0])
        assert info.value.status_code == 503
        await asyncio.sleep(0.05)

    asyncio.run(scenario())
