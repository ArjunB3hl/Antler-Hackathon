"""Gatehouse ASGI application.

Run as: uvicorn app.main:app --host 0.0.0.0 --port 8080
Migrations are applied first by `python -m app.migrate` (see the Dockerfile).
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator

from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import load_settings
from app.db import conninfo_for, create_pool
from app.errors import EXCEPTION_HANDLERS
from app.routes import api_routes

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

SETTINGS = load_settings()


@contextlib.asynccontextmanager
async def lifespan(app: Starlette) -> AsyncIterator[None]:
    # Each uvicorn worker owns its own pool. The pool opens without waiting, so
    # a worker stays up and reports 503 while the database is unreachable.
    pool = create_pool(conninfo_for(SETTINGS.database))
    await pool.open(wait=False)
    app.state.pool = pool
    try:
        yield
    finally:
        await pool.close()


class SecurityHeaders:
    """Pure ASGI wrapper that sets fixed headers on every HTTP response.

    It wraps the whole Starlette app. The 500 response is written outside
    Starlette's user middleware, so a middleware entry would miss it.
    """

    _FIXED = (
        (b"cache-control", b"no-store"),
        (b"x-content-type-options", b"nosniff"),
    )

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        fixed_names = {name for name, _ in self._FIXED}

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() not in fixed_names
                ]
                headers.extend(self._FIXED)
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


_application = Starlette(
    debug=False,
    routes=[Mount("/api", routes=api_routes)],
    exception_handlers=EXCEPTION_HANDLERS,
    lifespan=lifespan,
)

app: ASGIApp = SecurityHeaders(_application)
