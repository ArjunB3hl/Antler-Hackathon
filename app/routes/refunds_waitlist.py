"""Routes owned by the refunds-waitlist area (refunds, waitlist, event cancellation).
app.routes adds them to api_routes in one line."""

from __future__ import annotations

from starlette.routing import Route

from app.routes.event_cancel import cancel_event
from app.routes.refunds import create_refund
from app.routes.waitlist import join_waitlist, leave_waitlist, my_position

_WAITLIST = "/events/{event_id}/ticket-types/{tt_id}/waitlist"

REFUNDS_WAITLIST_ROUTES = [
    Route("/orgs/{org_id}/orders/{order_id}/refunds", create_refund, methods=["POST"]),
    Route(_WAITLIST, join_waitlist, methods=["POST"]),
    Route(_WAITLIST, leave_waitlist, methods=["DELETE"]),
    Route(_WAITLIST + "/me", my_position, methods=["GET"]),
    Route("/orgs/{org_id}/events/{event_id}/cancel", cancel_event, methods=["POST"]),
]
