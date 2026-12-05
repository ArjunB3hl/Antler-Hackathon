"""Routes owned by the identity-events area (login/logout, org list, members, event lists,
event detail and PATCH). app.routes adds them to api_routes in one line."""

from __future__ import annotations

from starlette.routing import Route

from app.routes.auth import login, logout
from app.routes.events import (
    get_org_event,
    list_org_events,
    list_public_events,
    patch_event,
    patch_ticket_type,
    public_seat_map,
)
from app.routes.members import add_member, change_member_role, list_members, remove_member
from app.routes.orgs import list_my_orgs
from app.routes.promo_codes import create_promo_code, list_promo_codes, patch_promo_code
from app.routes.teams import (
    add_team_member,
    create_team,
    delete_team,
    list_team_members,
    list_teams,
    patch_team,
    remove_team_member,
)

IDENTITY_EVENTS_ROUTES = [
    Route("/auth/login", login, methods=["POST"]),
    Route("/auth/logout", logout, methods=["POST"]),
    Route("/orgs", list_my_orgs, methods=["GET"]),
    Route("/orgs/{org_id}/events", list_org_events, methods=["GET"]),
    Route("/orgs/{org_id}/events/{event_id}", get_org_event, methods=["GET"]),
    Route("/orgs/{org_id}/events/{event_id}", patch_event, methods=["PATCH"]),
    Route("/orgs/{org_id}/events/{event_id}/ticket-types/{tt_id}", patch_ticket_type,
          methods=["PATCH"]),
    Route("/events", list_public_events, methods=["GET"]),
    Route("/events/{event_id}/ticket-types/{tt_id}/seats", public_seat_map, methods=["GET"]),
    Route("/orgs/{org_id}/members", list_members, methods=["GET"]),
    Route("/orgs/{org_id}/members", add_member, methods=["POST"]),
    Route("/orgs/{org_id}/members/{user_id}", change_member_role, methods=["PATCH"]),
    Route("/orgs/{org_id}/members/{user_id}", remove_member, methods=["DELETE"]),
    Route("/orgs/{org_id}/teams", list_teams, methods=["GET"]),
    Route("/orgs/{org_id}/teams", create_team, methods=["POST"]),
    Route("/orgs/{org_id}/teams/{team_id}", patch_team, methods=["PATCH"]),
    Route("/orgs/{org_id}/teams/{team_id}", delete_team, methods=["DELETE"]),
    Route("/orgs/{org_id}/teams/{team_id}/members", list_team_members, methods=["GET"]),
    Route("/orgs/{org_id}/teams/{team_id}/members", add_team_member, methods=["POST"]),
    Route("/orgs/{org_id}/teams/{team_id}/members/{user_id}", remove_team_member,
          methods=["DELETE"]),
    Route("/orgs/{org_id}/events/{event_id}/promo-codes", list_promo_codes, methods=["GET"]),
    Route("/orgs/{org_id}/events/{event_id}/promo-codes", create_promo_code, methods=["POST"]),
    Route("/orgs/{org_id}/events/{event_id}/promo-codes/{promo_id}", patch_promo_code,
          methods=["PATCH"]),
]
