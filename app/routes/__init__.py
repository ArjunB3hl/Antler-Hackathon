"""Routes mounted under /api."""

from __future__ import annotations

from starlette.routing import Route

from app.routes.health import health

api_routes = [
    Route("/health", health, methods=["GET"]),
]
