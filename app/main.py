"""Gatehouse ASGI application.

Run as: python -m app.serve (uvicorn with Gatehouse's logging configuration).
Migrations are applied first by `python -m app.migrate` (see the Dockerfile).

Outermost first, every HTTP request passes through: AccessLog (resolves the route
template once, then writes one sanitized access line), SecurityHeaders (also on the fallback
500), ContainUnhandled (an exception is logged once, never re-raised to uvicorn), then
Starlette with its routes and error handlers.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Sequence

from starlette.applications import Starlette
from starlette.routing import BaseRoute, Mount, Router
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import load_settings
from app.db import conninfo_for, create_pool
from app.errors import EXCEPTION_HANDLERS, error_response
from app.expiry import start_expiry_sweep
from app.logging_setup import access_line, new_error_id, safe_method
from app.pagination import load_cursor_key
from app.route_labels import SCOPE_KEY, resolve_route_template, route_label
from app.routes import api_routes
from app.security import create_dummy_hash, create_hash_limiter
from app.webhooks.delivery import start_delivery_worker

access_log = logging.getLogger("gatehouse.access")
error_log = logging.getLogger("gatehouse.errors")

SETTINGS = load_settings()


@contextlib.asynccontextmanager
async def lifespan(app: Starlette) -> AsyncIterator[None]:
    # Each uvicorn worker owns its own pool. The pool opens without waiting, so
    # a worker stays up and reports 503 while the database is unreachable.
    pool = create_pool(conninfo_for(SETTINGS.database))
    await pool.open(wait=False)
    app.state.pool = pool
    app.state.settings = SETTINGS
    app.state.hash_limiter = create_hash_limiter()
    app.state.cursor_key = await load_cursor_key(pool)  # None -> loaded on first use
    app.state.dummy_password_hash = await create_dummy_hash(app.state.hash_limiter)
    app.state.expiry_sweep = start_expiry_sweep(pool)  # stops by itself once the pool closes
    app.state.webhook_worker = start_delivery_worker()  # own pool; cancelled at shutdown
    try:
        yield
    finally:
        # Stop this worker's background tasks before closing the pool they use.
        # gather(return_exceptions=True) waits for both even if one already died
        # with another exception, and the pool closes whatever happens.
        tasks = (app.state.webhook_worker, app.state.expiry_sweep)
        try:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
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


# Slash redirects are off in both routers: `/api/me/`, `/api` and `/api/` answer
# with the 404 envelope instead of a 307 to another path.
class ContainUnhandled:
    """Stops an exception from reaching uvicorn, which would log it a second time, raw.

    Starlette's ServerErrorMiddleware has already logged it (sanitized, see
    app.errors) and sent the fixed 500 by the time it re-raises, so here it is
    dropped. An exception raised before any response started did not pass through
    Starlette's handler: it is logged here in the same form and answered with 500.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, tracking_send)
        except Exception as exc:
            if started:
                return
            error_log.error(
                "unhandled error on %s %s",
                safe_method(scope.get("method", "")),
                route_label(scope),
                exc_info=exc,
                extra={"error_id": new_error_id()},
            )
            response = error_response(500, "internal_error", "Internal server error")
            await response(scope, receive, send)


class AccessLog:
    """One access line per request: method, route template or <unmatched>, status, duration.

    The template is resolved here, once, from the application's own route table
    (app.route_labels) and stored in the scope, so the error handlers of the same
    request log the same label. The path as sent is never logged.
    """

    def __init__(self, app: ASGIApp, routes: Sequence[BaseRoute]) -> None:
        self.app = app
        self.routes = routes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        scope[SCOPE_KEY] = resolve_route_template(self.routes, scope)
        started_at = time.perf_counter()
        status: int | None = None

        async def recording_send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, recording_send)
        finally:
            access_log.info(
                "%s",
                access_line(
                    scope.get("method", ""),
                    route_label(scope),
                    status,
                    (time.perf_counter() - started_at) * 1000,
                ),
            )


_application = Starlette(
    debug=False,
    routes=[Mount("/api", app=Router(routes=api_routes, redirect_slashes=False))],
    exception_handlers=EXCEPTION_HANDLERS,
    lifespan=lifespan,
)
_application.router.redirect_slashes = False

# SecurityHeaders sits outside ContainUnhandled so its fallback 500 gets the headers too (audit 26).
app: ASGIApp = AccessLog(
    SecurityHeaders(ContainUnhandled(_application)), routes=_application.router.routes
)
