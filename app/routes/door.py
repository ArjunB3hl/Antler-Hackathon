"""Every route of the door area (covers; later check-in, attendees and CSV), as one list.

app.routes adds them with a single `*DOOR_ROUTES` entry.
"""

from __future__ import annotations

from starlette.routing import Route

from app.routes.covers import public_cover, upload_cover

DOOR_ROUTES = [
    Route("/orgs/{org_id}/events/{event_id}/cover", upload_cover, methods=["PUT"]),
    Route("/events/{event_id}/cover", public_cover, methods=["GET"]),
]
