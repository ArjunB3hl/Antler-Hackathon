"""Routes owned by the identity-events area (login/logout, org list, members, event lists,
event detail and PATCH). app.routes adds them to api_routes in one line."""

from __future__ import annotations

from starlette.routing import Route

from app.routes.orgs import list_my_orgs

IDENTITY_EVENTS_ROUTES = [
    Route("/orgs", list_my_orgs, methods=["GET"]),
]
