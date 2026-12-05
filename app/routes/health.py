"""GET /api/health: reports ready only when the database answers a trivial query."""

from __future__ import annotations

import asyncio

import psycopg
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.errors import ApiError

HEALTH_TIMEOUT_SECONDS = 2.0


async def health(request: Request) -> JSONResponse:
    pool = request.app.state.pool
    try:
        async with asyncio.timeout(HEALTH_TIMEOUT_SECONDS):
            async with pool.connection() as conn:
                await conn.execute("SELECT 1")
    # psycopg_pool's PoolTimeout and PoolClosed both subclass psycopg.Error.
    except (TimeoutError, psycopg.Error):
        raise ApiError(503, "unavailable", "Database is not available") from None
    return JSONResponse({"status": "ok"})
