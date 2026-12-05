"""Team fixtures (Addendum A) for every area's tests: plain functions over the public API.

    from tests.team_fixtures import create_team, add_team_member, remove_team_member, \
        create_event_in_team

    toronto = create_team(owner, org_id, "Toronto")
    music = create_team(owner, org_id, "Music", parent_team_id=toronto["id"])
    add_team_member(owner, org_id, music["id"], staff_user_id, "member")   # user must be an org member
    event = create_event_in_team(owner, org_id, music["id"])                # event["team_id"] == music["id"]

`actor` / `owner` is anything that carries credentials: an object with an `.auth` headers dict
(the User classes of the existing test helpers), a headers dict, or a bare token string.
Each helper asserts its success status and returns the parsed object. For negative cases pass
`expect=None` to get the raw harness Reply back instead (status and body unchecked).

The client is the harness LocalAPI built from APP_BASE_URL, read when a helper is first called;
there is no default URL, so these never reach the frozen stack on :8080. Credentials are passed
in headers only and never printed.
"""

from __future__ import annotations

import os
from typing import Any

from tests.http_harness import LocalAPI, Request

_client: LocalAPI | None = None


def _api() -> LocalAPI:
    global _client
    if _client is None:
        base = os.environ.get("APP_BASE_URL")
        if not base:
            raise RuntimeError("team fixtures need APP_BASE_URL set explicitly")
        # Fixture setup is many small writes; on a loaded host 5 s (the harness default) is not
        # enough. This bounds nothing a test asserts.
        _client = LocalAPI(base, timeout=30.0)
    return _client


def _headers(actor: Any) -> dict[str, str]:
    if isinstance(actor, str):
        return {"Authorization": f"Bearer {actor}"}
    if isinstance(actor, dict):
        return actor
    return actor.auth


def _send(method: str, path: str, body: dict | None, actor: Any, expect: int | None):
    reply = _api().send(Request(method, path, body, _headers(actor)))
    if expect is None:
        return reply
    assert reply.status == expect, f"{method} {path.split('?')[0]} answered {reply.status}, wanted {expect}"
    return reply


def create_team(owner: Any, org_id: str, name: str, parent_team_id: str | None = None, *,
                expect: int | None = 201):
    """POST /api/orgs/{org_id}/teams -> the team {id, org_id, name, parent_team_id, created_at}."""
    body: dict[str, Any] = {"name": name}
    if parent_team_id is not None:
        body["parent_team_id"] = parent_team_id
    reply = _send("POST", f"/api/orgs/{org_id}/teams", body, owner, expect)
    return reply if expect is None else reply.json()["team"]


def add_team_member(actor: Any, org_id: str, team_id: str, user_id: str, role: str = "member", *,
                    expect: int | None = 201):
    """POST /api/orgs/{org_id}/teams/{team_id}/members -> {team_id, user, role}."""
    reply = _send("POST", f"/api/orgs/{org_id}/teams/{team_id}/members",
                  {"user_id": user_id, "role": role}, actor, expect)
    return reply if expect is None else reply.json()


def remove_team_member(actor: Any, org_id: str, team_id: str, user_id: str, *,
                       expect: int | None = 204):
    """DELETE /api/orgs/{org_id}/teams/{team_id}/members/{user_id} -> None (204)."""
    reply = _send("DELETE", f"/api/orgs/{org_id}/teams/{team_id}/members/{user_id}", None, actor,
                  expect)
    return reply if expect is None else None


def event_body(team_id: str | None = None, **overrides) -> dict:
    """A valid event-create body; `team_id` is included only when given (None = no team)."""
    body: dict[str, Any] = {
        "title": "Team Night",
        "description": "",
        "timezone": "America/Toronto",
        "starts_at_local": "2027-06-01T19:00",
        "ends_at_local": "2027-06-01T23:00",
    }
    if team_id is not None:
        body["team_id"] = team_id
    body.update(overrides)
    return body


def create_event_in_team(actor: Any, org_id: str, team_id: str | None, *,
                         expect: int | None = 201, **overrides):
    """POST /api/orgs/{org_id}/events with `team_id` -> the event object (carries team_id)."""
    reply = _send("POST", f"/api/orgs/{org_id}/events", event_body(team_id, **overrides), actor,
                  expect)
    return reply if expect is None else reply.json()["event"]
