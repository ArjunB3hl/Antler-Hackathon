"""Routes owned by the identity-events area (login/logout, org list, members, event lists,
event detail and PATCH). app.routes adds them to api_routes in one line."""

from __future__ import annotations

from starlette.routing import Route

from app.routes.auth import login, logout
from app.routes.orgs import list_my_orgs

IDENTITY_EVENTS_ROUTES = [
    Route("/auth/login", login, methods=["POST"]),
    Route("/auth/logout", logout, methods=["POST"]),
    Route("/orgs", list_my_orgs, methods=["GET"]),
]
