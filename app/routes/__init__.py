"""Routes mounted under /api.

Exact paths only: a trailing-slash variant is a 404, never a redirect (see app.main).
"""

from __future__ import annotations

from starlette.routing import Route

from app.routes.auth import me, register
from app.routes.health import health

api_routes = [
    Route("/health", health, methods=["GET"]),
    Route("/auth/register", register, methods=["POST"]),
    Route("/me", me, methods=["GET"]),
]
