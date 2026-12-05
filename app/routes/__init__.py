"""Routes mounted under /api.

Exact paths only: a trailing-slash variant is a 404, never a redirect (see app.main).
"""

from __future__ import annotations

from starlette.routing import Route

from app.routes.auth import me, register
from app.routes.door import DOOR_ROUTES
from app.routes.events import create_event, create_ticket_type, public_event, publish_event
from app.routes.health import health
from app.routes.orders import create_order, get_order
from app.routes.orgs import create_org, get_org

api_routes = [
    Route("/health", health, methods=["GET"]),
    Route("/auth/register", register, methods=["POST"]),
    Route("/me", me, methods=["GET"]),
    Route("/orgs", create_org, methods=["POST"]),
    Route("/orgs/{org_id}", get_org, methods=["GET"]),
    Route("/orgs/{org_id}/events", create_event, methods=["POST"]),
    Route("/orgs/{org_id}/events/{event_id}/ticket-types", create_ticket_type, methods=["POST"]),
    Route("/orgs/{org_id}/events/{event_id}/publish", publish_event, methods=["POST"]),
    Route("/events/{event_id}", public_event, methods=["GET"]),
    Route("/events/{event_id}/orders", create_order, methods=["POST"]),
    Route("/orders/{order_id}", get_order, methods=["GET"]),
    *DOOR_ROUTES,
]
