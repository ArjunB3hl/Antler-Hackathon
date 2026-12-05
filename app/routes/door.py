"""Every route of the door area (covers, check-in, attendees, CSV import and export, ticket
holder GET and transfer), as one list.

app.routes adds them with a single `*DOOR_ROUTES` entry.
"""

from __future__ import annotations

from starlette.routing import Route

from app.routes.attendees import export_attendees, import_attendees, list_attendees
from app.routes.checkin import check_in
from app.routes.covers import public_cover, upload_cover
from app.routes.tickets import TICKET_ROUTES

_EVENT = "/orgs/{org_id}/events/{event_id}"

DOOR_ROUTES = [
    Route(f"{_EVENT}/cover", upload_cover, methods=["PUT"]),
    Route("/events/{event_id}/cover", public_cover, methods=["GET"]),
    Route(f"{_EVENT}/check-in", check_in, methods=["POST"]),
    Route(f"{_EVENT}/attendees", list_attendees, methods=["GET"]),
    Route(f"{_EVENT}/attendees.csv", export_attendees, methods=["GET"]),
    Route(f"{_EVENT}/attendees/import", import_attendees, methods=["POST"]),
    *TICKET_ROUTES,
]
