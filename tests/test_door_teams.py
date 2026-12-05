"""Addendum A (teams) on the door routes: check-in, attendee list, CSV export, CSV import, cover.

A staff member who belongs to at least one team and does not cover an event gets the same
404 as for an unknown event, before anything else about the request is examined, and the
request changes nothing. Owners, staff in no team, and members of the event's team or of an
ancestor team keep today's behaviour. The public cover route is not affected by teams.

Run against the door stack (APP_BASE_URL is required, see tests/door_helpers.py).
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass, field

import pytest

from tests.door_helpers import (
    User,
    add_ticket_type,
    assert_error_body,
    buy_free,
    create_org,
    csv_bytes,
    file_part,
    get,
    import_csv,
    png_bytes,
    publish,
    register,
    send_multipart,
)
from tests.http_harness import LocalAPI, Request
from tests.team_fixtures import add_team_member, create_event_in_team, create_team, remove_team_member

# --- org members and events in teams (team fixtures: tests/team_fixtures.py) -------------------


def add_staff(api, owner: User, org_id: str) -> User:
    user = register(api)
    reply = api.send(Request(
        "POST", f"/api/orgs/{org_id}/members", {"email": user.email, "role": "staff"}, owner.auth,
    ))
    assert reply.status == 201
    return user


def create_team_event(owner: User, org_id: str, team_id: str | None) -> str:
    event = create_event_in_team(owner, org_id, team_id)
    assert event["team_id"] == team_id
    return event["id"]


# --- the world: Toronto > {Music, Sports}, Ottawa; one event per team plus an unassigned one -


@dataclass
class Ev:
    id: str
    tt_id: str


@dataclass
class World:
    org_id: str
    owner: User
    users: dict[str, User] = field(default_factory=dict)
    events: dict[str, Ev] = field(default_factory=dict)
    teams: dict[str, str] = field(default_factory=dict)

    def base(self, ev: str) -> str:
        return f"/api/orgs/{self.org_id}/events/{self.events[ev].id}"


@pytest.fixture(scope="module")
def api():
    return LocalAPI(os.environ["APP_BASE_URL"])


@pytest.fixture(scope="module")
def world(api) -> World:
    owner = register(api)
    org_id = create_org(api, owner)["id"]
    w = World(org_id, owner)
    toronto = create_team(owner, org_id, "Toronto")["id"]
    music = create_team(owner, org_id, "Music", toronto)["id"]
    sports = create_team(owner, org_id, "Sports", toronto)["id"]
    ottawa = create_team(owner, org_id, "Ottawa")["id"]
    w.teams = {"toronto": toronto, "music": music, "sports": sports, "ottawa": ottawa}
    for key, team in (("music", music), ("toronto", toronto), ("none", None)):
        event_id = create_team_event(owner, org_id, team)
        tt = add_ticket_type(api, owner, org_id, event_id, name="GA", price_cents=0,
                             quantity=5000, max_per_order=100)
        publish(api, owner, org_id, event_id)
        w.events[key] = Ev(event_id, tt["id"])
    w.users["owner"] = owner
    w.users["staff_none"] = add_staff(api, owner, org_id)
    for key in ("music", "toronto", "sports", "ottawa"):
        user = add_staff(api, owner, org_id)
        add_team_member(owner, org_id, w.teams[key], user.id)
        w.users[key] = user
    both = add_staff(api, owner, org_id)  # overlapping parent and child memberships
    add_team_member(owner, org_id, toronto, both.id, "lead")
    add_team_member(owner, org_id, music, both.id)
    w.users["toronto_and_music"] = both
    return w


# (user, event, visible)
MATRIX = [
    ("owner", "music", True),
    ("staff_none", "music", True),
    ("music", "music", True),              # the event's own team
    ("toronto", "music", True),            # an ancestor team covers its subtree
    ("toronto_and_music", "music", True),
    ("sports", "music", False),            # sibling: never sideways
    ("ottawa", "music", False),            # another root
    ("music", "toronto", False),           # child-only membership looking up: never up
    ("music", "none", True),               # unassigned events: every staff member
    ("sports", "none", True),
    ("owner", "toronto", True),
]
IDS = [f"{u}-on-{e}" for u, e, _ in MATRIX]


def assert_hidden(reply) -> None:
    assert_error_body(reply.status, reply.body, 404, "not_found")


def owner_items(api, w: World, ev: str) -> list[dict]:
    items, cursor = [], None
    while True:
        query = f"?limit=100&cursor={cursor}" if cursor else "?limit=100"
        reply = api.send(Request("GET", f"{w.base(ev)}/attendees{query}", headers=w.owner.auth))
        assert reply.status == 200
        body = reply.json()
        items += body["items"]
        cursor = body["next_cursor"]
        if cursor is None:
            return items


def cover_bytes(ev_id: str) -> bytes | None:
    reply = get(f"/api/events/{ev_id}/cover")
    return reply.body if reply.status == 200 else None


def scan(api, w: World, user: User, ev: str, code: str):
    return api.send(Request("POST", f"{w.base(ev)}/check-in", {"code": code}, user.auth))


def upload_cover(w: World, user: User, ev: str, data: bytes):
    return send_multipart(f"{w.base(ev)}/cover", [file_part(data)], user, method="PUT")


# --- check-in ----------------------------------------------------------------------------------


@pytest.mark.parametrize("who,ev,visible", MATRIX, ids=IDS)
def test_check_in_follows_team_coverage(api, world, who, ev, visible):
    [ticket] = buy_free(api, world.owner, world.events[ev].id, world.events[ev].tt_id)
    reply = scan(api, world, world.users[who], ev, ticket.code)
    [item] = [i for i in owner_items(api, world, ev) if i["id"] == ticket.id]
    if visible:
        assert reply.status == 200
        assert reply.json()["ticket"]["status"] == "checked_in"
        assert item["status"] == "checked_in"
    else:
        assert_hidden(reply)  # a valid code changes nothing: same 404 as an unknown event
        assert item["status"] == "valid" and item["checked_in_at"] is None


def test_hidden_check_in_is_the_same_404_as_an_unknown_event(api, world):
    [ticket] = buy_free(api, world.owner, world.events["music"].id, world.events["music"].tt_id)
    sports = world.users["sports"]
    hidden = scan(api, world, sports, "music", ticket.code)
    unknown = api.send(Request(
        "POST", f"/api/orgs/{world.org_id}/events/{uuid.uuid4()}/check-in", {"code": ticket.code},
        sports.auth,
    ))
    assert (hidden.status, hidden.body) == (unknown.status, unknown.body)
    bad_body = api.send(Request("POST", f"{world.base('music')}/check-in", {"nope": 1}, sports.auth))
    assert_hidden(bad_body)  # 404 before the 400 for the body


# --- attendee list and search ------------------------------------------------------------------


@pytest.mark.parametrize("who,ev,visible", MATRIX, ids=IDS)
def test_attendee_list_follows_team_coverage(api, world, who, ev, visible):
    user = world.users[who]
    reply = api.send(Request("GET", f"{world.base(ev)}/attendees", headers=user.auth))
    search = api.send(Request("GET", f"{world.base(ev)}/attendees?q=example", headers=user.auth))
    if visible:
        assert reply.status == 200 and search.status == 200
        assert len(reply.json()["items"]) == len({i["id"] for i in reply.json()["items"]})
    else:
        assert_hidden(reply)
        assert_hidden(search)


def test_hidden_attendee_list_is_404_before_query_cursor_and_limit_validation(api, world):
    sports = world.users["sports"]
    for query in ("?q=" + "x" * 201, "?cursor=not-a-cursor", "?limit=0", "?limit=abc"):
        assert_hidden(api.send(Request("GET", f"{world.base('music')}/attendees{query}", headers=sports.auth)))


def test_overlapping_memberships_do_not_duplicate_attendees(api, world):
    ev = world.events["music"]
    buy_free(api, world.owner, ev.id, ev.tt_id, 3)
    both = world.users["toronto_and_music"]
    items, cursor = [], None
    while True:
        query = f"?limit=2&cursor={cursor}" if cursor else "?limit=2"
        reply = api.send(Request("GET", f"{world.base('music')}/attendees{query}", headers=both.auth))
        assert reply.status == 200
        items += reply.json()["items"]
        cursor = reply.json()["next_cursor"]
        if cursor is None:
            break
    assert sorted(i["id"] for i in items) == sorted(i["id"] for i in owner_items(api, world, "music"))


# --- CSV export --------------------------------------------------------------------------------


@pytest.mark.parametrize("who,ev,visible", MATRIX, ids=IDS)
def test_export_follows_team_coverage(api, world, who, ev, visible):
    reply = get(f"{world.base(ev)}/attendees.csv", world.users[who])
    if visible:
        assert reply.status == 200
        assert reply.body.split(b"\r\n", 1)[0] == b"ticket_id,email,name,ticket_type,seat,status,checked_in_at"
    else:
        assert_hidden(reply)


# --- CSV import --------------------------------------------------------------------------------


@pytest.mark.parametrize("who,ev,visible", MATRIX, ids=IDS)
def test_import_follows_team_coverage(api, world, who, ev, visible):
    before = len(owner_items(api, world, ev))
    email = f"imp.{uuid.uuid4().hex[:12]}@example.test"
    reply = import_csv(world.org_id, world.events[ev].id, csv_bytes([(email, "Imp", "GA")]),
                       world.users[who])
    after = len(owner_items(api, world, ev))
    if visible:
        assert reply.status == 200 and reply.json() == {"imported": 1, "errors": []}
        assert after == before + 1
    else:
        assert_hidden(reply)
        assert after == before


def test_hidden_import_is_404_before_the_upload_is_examined(api, world):
    sports = world.users["sports"]
    before = len(owner_items(api, world, "music"))
    not_multipart = api.send(Request(
        "POST", f"{world.base('music')}/attendees/import", {"file": "x"}, sports.auth,
    ))
    assert_hidden(not_multipart)
    bad_csv = import_csv(world.org_id, world.events["music"].id, b"\xff\xfe nope", sports)
    assert_hidden(bad_csv)
    assert len(owner_items(api, world, "music")) == before


# --- cover upload, and the public cover --------------------------------------------------------


@pytest.mark.parametrize("who,ev,visible", MATRIX, ids=IDS)
def test_cover_upload_follows_team_coverage(api, world, who, ev, visible):
    original = png_bytes(300 + len(who))
    assert upload_cover(world, world.owner, ev, original).status == 200
    attempt = png_bytes(900 + len(who))
    reply = upload_cover(world, world.users[who], ev, attempt)
    if visible:
        assert reply.status == 200
        assert cover_bytes(world.events[ev].id) == attempt
    else:
        assert_hidden(reply)
        assert cover_bytes(world.events[ev].id) == original


def test_hidden_cover_upload_is_404_before_the_file_is_examined(api, world):
    sports = world.users["sports"]
    assert upload_cover(world, world.owner, "music", png_bytes(321)).status == 200
    for data in (b"GIF89a not an image", b"", png_bytes(6 * 1024 * 1024)):
        assert_hidden(upload_cover(world, sports, "music", data))
    assert cover_bytes(world.events["music"].id) == png_bytes(321)


def test_public_cover_is_unaffected_by_teams(api, world):
    for ev in ("music", "toronto", "none"):
        data = png_bytes(444)
        assert upload_cover(world, world.owner, ev, data).status == 200
        reply = get(f"/api/events/{world.events[ev].id}/cover")  # anonymous
        assert reply.status == 200 and reply.body == data
        signed_in = get(f"/api/events/{world.events[ev].id}/cover", world.users["sports"])
        assert signed_in.status == 200 and signed_in.body == data


# --- one staff user before their first team, in it, and after leaving their last team ----------


def _statuses(api, w: World, user: User, ev: str) -> dict[str, int | None]:
    e = w.events[ev]
    [ticket] = buy_free(api, w.owner, e.id, e.tt_id)
    email = f"life.{uuid.uuid4().hex[:12]}@example.test"
    return {
        "list": api.send(Request("GET", f"{w.base(ev)}/attendees", headers=user.auth)).status,
        "export": get(f"{w.base(ev)}/attendees.csv", user).status,
        "check-in": scan(api, w, user, ev, ticket.code).status,
        "import": import_csv(w.org_id, e.id, csv_bytes([(email, "Life", "GA")]), user).status,
        "cover": upload_cover(w, user, ev, png_bytes(555)).status,
    }


def test_staff_access_before_first_team_in_a_team_and_after_leaving_the_last_team(api, world):
    ottawa = world.teams["ottawa"]
    user = add_staff(api, world.owner, world.org_id)
    assert set(_statuses(api, world, user, "music").values()) == {200}   # rule 3: no team yet
    add_team_member(world.owner, world.org_id, ottawa, user.id)
    assert set(_statuses(api, world, user, "music").values()) == {404}   # rule 4: Ottawa only
    assert set(_statuses(api, world, user, "none").values()) == {200}    # unassigned stays visible
    remove_team_member(world.owner, world.org_id, ottawa, user.id)
    assert set(_statuses(api, world, user, "music").values()) == {200}   # last team left: rule 3 again


def test_owner_in_a_team_keeps_full_access(api):
    owner = register(api)
    org_id = create_org(api, owner)["id"]
    root = create_team(owner, org_id, "Root")["id"]
    other = create_team(owner, org_id, "Other")["id"]
    add_team_member(owner, org_id, other, owner.id, "member")
    w = World(org_id, owner)
    event_id = create_team_event(owner, org_id, root)
    tt = add_ticket_type(api, owner, org_id, event_id, name="GA", price_cents=0, quantity=50)
    publish(api, owner, org_id, event_id)
    w.events["root"] = Ev(event_id, tt["id"])
    assert set(_statuses(api, w, owner, "root").values()) == {200}

