"""Routes owned by the refunds-waitlist area (refunds, waitlist, event cancellation).
app.routes adds them to api_routes in one line."""

from __future__ import annotations

from starlette.routing import Route

from app.routes.refunds import create_refund

REFUNDS_WAITLIST_ROUTES = [
    Route("/orgs/{org_id}/orders/{order_id}/refunds", create_refund, methods=["POST"]),
]
