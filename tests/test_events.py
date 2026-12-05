"""Slice 2, step 1: orgs (create, read), events, ticket types, publish and the public event read.

Run against a running stack:
    APP_BASE_URL=http://127.0.0.1:8080 .venv/bin/python -m pytest -q tests/test_events.py

Every run uses fresh users, slugs and events, so no database reset is needed.
Tokens live in objects whose repr hides them, so a failing assert cannot print one.

Database-assisted tests (named `test_db_assisted_*`) write directly to Postgres through
`docker compose exec db psql`, for states the API cannot reach yet in this step
(a staff membership, a cancelled event). The compose command comes from the
GATEHOUSE_COMPOSE environment variable (for example
`docker compose -p gatehouse-s2 -f docker-compose.yml -f override.yml`). When
GATEHOUSE_COMPOSE is unset, plain `docker compose` is used only if APP_BASE_URL is
also unset (the default stack on port 8080); otherwise those tests are skipped,
so they can never write into a stack other than the one under test.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from tests.http_harness import Request

PASSWORD = "correct horse battery"
REPO_ROOT = Path(__file__).resolve().parents[1]
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

EVENT_KEYS = {
    "id", "org_id", "title", "description", "timezone", "starts_at_local", "ends_at_local",
    "starts_at", "ends_at", "status", "cover_url", "created_at",
}
TICKET_TYPE_KEYS = {
    "id", "event_id", "name", "price_cents", "quantity", "max_per_order",
    "sales_start", "sales_end", "remaining", "created_at",
}
ORG_KEYS = {"id", "name", "slug", "created_at", "role"}


# --- helpers ------------------------------------------------------------------------


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def assert_error(reply, status: int, code: str) -> None:
    assert reply.status == status
    body = reply.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message"}
    assert isinstance(body["error"]["message"], str)
    assert body["error"]["code"] == code


def unique_slug(prefix: str = "org") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def event_body(**overrides) -> dict:
    body = {
        "title": "Launch Night",
        "description": "Doors at 7",
        "timezone": "America/Toronto",
        "starts_at_local": "2027-06-01T19:00",
        "ends_at_local": "2027-06-01T23:00",
    }
    body.update(overrides)
    return body


def ticket_type_body(**overrides) -> dict:
    body = {"name": "General admission", "price_cents": 2500, "quantity": 100}
    body.update(overrides)
    return body


@dataclass(frozen=True)
class User:
    """A registered user. The repr shows only the id, never the token."""

    id: str
    token: str = field(repr=False)

    @property
    def auth(self) -> dict[str, str]:
        return bearer(self.token)


def register(api) -> User:
    body = {"email": f"ev.{uuid.uuid4().hex}@example.test", "password": PASSWORD, "name": "Ev"}
    reply = api.send(Request("POST", "/api/auth/register", body))
    assert reply.status == 201
    data = reply.json()
    return User(data["user"]["id"], data["token"])


def create_org(api, user: User, slug: str | None = None) -> dict:
    reply = api.send(
        Request("POST", "/api/orgs", {"name": "Test Org", "slug": slug or unique_slug()}, user.auth)
    )
    assert reply.status == 201
    return reply.json()["org"]


def create_event(api, user: User, org_id: str, **overrides) -> dict:
    reply = api.send(Request("POST", f"/api/orgs/{org_id}/events", event_body(**overrides), user.auth))
    assert reply.status == 201
    return reply.json()["event"]


def add_ticket_type(api, user: User, org_id: str, event_id: str, **overrides) -> dict:
    reply = api.send(
        Request(
            "POST",
            f"/api/orgs/{org_id}/events/{event_id}/ticket-types",
            ticket_type_body(**overrides),
            user.auth,
        )
    )
    assert reply.status == 201
    return reply.json()["ticket_type"]


def publish(api, user: User, org_id: str, event_id: str):
    return api.send(Request("POST", f"/api/orgs/{org_id}/events/{event_id}/publish", headers=user.auth))


@dataclass(frozen=True)
class Setup:
    owner: User
    org: dict
    event: dict


@pytest.fixture
def owner(local_api) -> User:
    return register(local_api)


@pytest.fixture
def setup(local_api, owner) -> Setup:
    org = create_org(local_api, owner)
    return Setup(owner, org, create_event(local_api, owner, org["id"]))


# --- database-assisted fixtures -------------------------------------------------------


def _compose_prefix() -> list[str] | None:
    raw = os.environ.get("GATEHOUSE_COMPOSE", "").strip()
    if raw:
        return shlex.split(raw)
    if "APP_BASE_URL" not in os.environ:
        return ["docker", "compose"]
    return None


@pytest.fixture
def db_sql():
    """Run one SQL statement in the stack's database. Only ids matching UUID_RE are interpolated."""
    prefix = _compose_prefix()
    if prefix is None:
        pytest.skip("database-assisted: set GATEHOUSE_COMPOSE to the compose command of the stack under test")

    def run(sql: str) -> str:
        result = subprocess.run(
            [*prefix, "exec", "-T", "db", "psql", "-U", "gatehouse", "-d", "gatehouse",
             "-v", "ON_ERROR_STOP=1", "-qAt", "-c", sql],
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, "psql failed"
        return result.stdout.strip()

    return run


def _checked(value: str) -> str:
    assert UUID_RE.fullmatch(value)
    return value


@pytest.fixture
def make_staff(db_sql):
    """Database-assisted: insert a staff membership (the member routes are not built yet)."""

    def make(org_id: str, user: User) -> None:
        db_sql(
            "INSERT INTO memberships (org_id, user_id, role) "
            f"VALUES ('{_checked(org_id)}', '{_checked(user.id)}', 'staff')"
        )

    return make


@pytest.fixture
def cancel_in_db(db_sql):
    """Database-assisted: mark an event cancelled (the cancel route is not built yet)."""

    def cancel(event_id: str) -> None:
        db_sql(f"UPDATE events SET status = 'cancelled' WHERE id = '{_checked(event_id)}'")

    return cancel


# --- acceptance sequence ----------------------------------------------------------------


def test_acceptance_draft_is_hidden_until_published_with_a_ticket_type(local_api):
    owner = register(local_api)
    org = create_org(local_api, owner)
    event = create_event(local_api, owner, org["id"])
    assert event["status"] == "draft"

    assert_error(local_api.send(Request("GET", f"/api/events/{event['id']}")), 404, "not_found")

    tt = add_ticket_type(local_api, owner, org["id"], event["id"], quantity=40)
    reply = publish(local_api, owner, org["id"], event["id"])
    assert reply.status == 200
    assert reply.json()["event"]["status"] == "published"

    reply = local_api.send(Request("GET", f"/api/events/{event['id']}"))
    assert reply.status == 200
    data = reply.json()
    assert set(data) == {"event", "ticket_types"}
    assert set(data["event"]) == EVENT_KEYS
    assert data["event"]["id"] == event["id"]
    assert data["event"]["status"] == "published"
    assert len(data["ticket_types"]) == 1
    public_tt = data["ticket_types"][0]
    assert set(public_tt) == TICKET_TYPE_KEYS
    assert public_tt["id"] == tt["id"]
    assert public_tt["remaining"] == public_tt["quantity"] == 40


# --- orgs -------------------------------------------------------------------------------


def test_create_org_returns_org_with_owner_role(local_api, owner):
    slug = unique_slug()
    reply = local_api.send(Request("POST", "/api/orgs", {"name": "Acme Events", "slug": slug}, owner.auth))
    assert reply.status == 201
    org = reply.json()["org"]
    assert set(reply.json()) == {"org"}
    assert set(org) == ORG_KEYS
    assert org["name"] == "Acme Events" and org["slug"] == slug and org["role"] == "owner"
    assert UUID_RE.fullmatch(org["id"])
    assert org["created_at"].endswith("Z")

    reply = local_api.send(Request("GET", f"/api/orgs/{org['id']}", headers=owner.auth))
    assert reply.status == 200
    assert reply.json() == {"org": org}


@pytest.mark.parametrize(
    "slug",
    ["ab", "x" * 41, "Upper-case", "under_score", "has space", "dot.dot", "ümlaut", "", "abc\n"],
    ids=["too-short", "too-long", "uppercase", "underscore", "space", "dot", "non-ascii", "empty", "newline"],
)
def test_bad_slug_is_rejected(local_api, owner, slug):
    reply = local_api.send(Request("POST", "/api/orgs", {"name": "Org", "slug": slug}, owner.auth))
    assert_error(reply, 400, "validation_error")


def test_slug_bounds_are_accepted(local_api, owner):
    for slug in [
        ("a" + uuid.uuid4().hex + uuid.uuid4().hex)[:40],  # 40 characters
        "-" + uuid.uuid4().hex[:10] + "-",  # hyphens anywhere
    ]:
        reply = local_api.send(Request("POST", "/api/orgs", {"name": "Org", "slug": slug}, owner.auth))
        assert reply.status == 201
        assert reply.json()["org"]["slug"] == slug
    # Three characters: an earlier run may own a given short slug, so try a few.
    for _ in range(10):
        slug = uuid.uuid4().hex[:3]
        reply = local_api.send(Request("POST", "/api/orgs", {"name": "Org", "slug": slug}, owner.auth))
        if reply.status == 201:
            break
        assert_error(reply, 409, "slug_taken")
    assert reply.status == 201


@pytest.mark.parametrize(
    "name", ["", "   ", "x" * 201, "bad\x00name", "tab\tname"],
    ids=["empty", "blank", "too-long", "nul", "control"],
)
def test_bad_org_name_is_rejected(local_api, owner, name):
    reply = local_api.send(Request("POST", "/api/orgs", {"name": name, "slug": unique_slug()}, owner.auth))
    assert_error(reply, 400, "validation_error")


def test_duplicate_slug_is_taken(local_api, owner):
    slug = unique_slug()
    create_org(local_api, owner, slug)
    other = register(local_api)
    reply = local_api.send(Request("POST", "/api/orgs", {"name": "Other", "slug": slug}, other.auth))
    assert_error(reply, 409, "slug_taken")


def test_concurrent_creation_of_one_slug_yields_one_org(local_api, send_together):
    first, second = register(local_api), register(local_api)
    slug = unique_slug()
    left, right = send_together(
        Request("POST", "/api/orgs", {"name": "A", "slug": slug}, first.auth),
        Request("POST", "/api/orgs", {"name": "B", "slug": slug}, second.auth),
    )
    assert sorted([left.status, right.status]) == [201, 409]
    loser = left if left.status == 409 else right
    assert_error(loser, 409, "slug_taken")


def test_create_org_requires_a_token(local_api):
    reply = local_api.send(Request("POST", "/api/orgs", {"name": "Org", "slug": unique_slug()}))
    assert_error(reply, 401, "unauthenticated")
    # Precedence: no token AND an invalid body is still 401.
    reply = local_api.send(Request("POST", "/api/orgs", {"slug": "X"}))
    assert_error(reply, 401, "unauthenticated")


def test_create_org_rejects_unexpected_field(local_api, owner):
    body = {"name": "Org", "slug": unique_slug(), "role": "owner"}
    assert_error(local_api.send(Request("POST", "/api/orgs", body, owner.auth)), 400, "validation_error")


def test_get_org_is_404_for_non_member_and_unknown_id(local_api, setup):
    stranger = register(local_api)
    assert_error(
        local_api.send(Request("GET", f"/api/orgs/{setup.org['id']}", headers=stranger.auth)),
        404, "not_found",
    )
    assert_error(
        local_api.send(Request("GET", f"/api/orgs/{uuid.uuid4()}", headers=setup.owner.auth)),
        404, "not_found",
    )


# --- org routes: 401 without a token, 404 for a non-member ---------------------------------


def _org_routes(setup: Setup) -> list[tuple[str, str, object]]:
    org_id, event_id = setup.org["id"], setup.event["id"]
    return [
        ("GET", f"/api/orgs/{org_id}", None),
        ("POST", f"/api/orgs/{org_id}/events", event_body()),
        ("POST", f"/api/orgs/{org_id}/events/{event_id}/ticket-types", ticket_type_body()),
        ("POST", f"/api/orgs/{org_id}/events/{event_id}/publish", None),
    ]


def _request(method: str, path: str, payload, headers=None) -> Request:
    if payload is None:
        return Request(method, path, headers=headers or {})
    return Request(method, path, payload, headers or {})


def test_every_org_route_needs_a_token(local_api, setup):
    for method, path, payload in _org_routes(setup):
        assert_error(local_api.send(_request(method, path, payload)), 401, "unauthenticated")
        bad = {"Authorization": "Bearer not-a-real-token"}
        assert_error(local_api.send(_request(method, path, payload, bad)), 401, "unauthenticated")


def test_every_org_route_is_404_for_a_non_member(local_api, setup):
    stranger = register(local_api)
    for method, path, payload in _org_routes(setup):
        assert_error(local_api.send(_request(method, path, payload, stranger.auth)), 404, "not_found")
    # Nothing was created or published by the stranger's attempts.
    detail = local_api.send(Request("GET", f"/api/events/{setup.event['id']}"))
    assert_error(detail, 404, "not_found")


def test_precedence_non_member_with_invalid_body_is_404_not_400(local_api, setup):
    stranger = register(local_api)
    org_id, event_id = setup.org["id"], setup.event["id"]
    for path, bad_body in [
        (f"/api/orgs/{org_id}/events", {"title": ""}),
        (f"/api/orgs/{org_id}/events/{event_id}/ticket-types", {"price_cents": -1}),
    ]:
        assert_error(local_api.send(Request("POST", path, bad_body, stranger.auth)), 404, "not_found")
        assert_error(local_api.send(Request("POST", path, bad_body)), 401, "unauthenticated")


def test_precedence_member_unknown_event_with_invalid_body_is_404(local_api, setup):
    path = f"/api/orgs/{setup.org['id']}/events/{uuid.uuid4()}/ticket-types"
    assert_error(local_api.send(Request("POST", path, {"quantity": 0}, setup.owner.auth)), 404, "not_found")


def test_event_of_another_org_is_404(local_api, setup):
    # The caller owns both orgs, but the event belongs to the first one.
    second = create_org(local_api, setup.owner)
    for path, payload in [
        (f"/api/orgs/{second['id']}/events/{setup.event['id']}/ticket-types", ticket_type_body()),
        (f"/api/orgs/{second['id']}/events/{setup.event['id']}/publish", None),
    ]:
        assert_error(local_api.send(_request("POST", path, payload, setup.owner.auth)), 404, "not_found")


@pytest.mark.parametrize(
    "bad_id",
    ["not-an-id", "123", "%00", "abc%00def", "x" * 600, "%20", "{}"],
    ids=["word", "digits", "nul", "embedded-nul", "overlong", "space", "braces"],
)
def test_malformed_ids_are_404(local_api, setup, bad_id):
    auth = setup.owner.auth
    org_id, event_id = setup.org["id"], setup.event["id"]
    upper_org = org_id.upper()
    for method, path, payload in [
        ("GET", f"/api/orgs/{bad_id}", None),
        ("POST", f"/api/orgs/{bad_id}/events", event_body()),
        ("POST", f"/api/orgs/{org_id}/events/{bad_id}/ticket-types", ticket_type_body()),
        ("POST", f"/api/orgs/{org_id}/events/{bad_id}/publish", None),
        ("GET", f"/api/orgs/{upper_org}", None),
        ("POST", f"/api/orgs/{org_id}/events/{event_id.upper()}/publish", None),
    ]:
        assert_error(local_api.send(_request(method, path, payload, auth)), 404, "not_found")
    assert_error(local_api.send(Request("GET", f"/api/events/{bad_id}")), 404, "not_found")
    # Without a token the org routes answer 401 first, whatever the id looks like.
    assert_error(local_api.send(Request("GET", f"/api/orgs/{bad_id}")), 401, "unauthenticated")


# --- staff (database-assisted) ---------------------------------------------------------------


def test_db_assisted_staff_can_create_add_ticket_type_and_publish(local_api, setup, make_staff):
    staff = register(local_api)
    make_staff(setup.org["id"], staff)

    reply = local_api.send(Request("GET", f"/api/orgs/{setup.org['id']}", headers=staff.auth))
    assert reply.status == 200
    assert reply.json()["org"]["role"] == "staff"

    event = create_event(local_api, staff, setup.org["id"], title="Staff event")
    add_ticket_type(local_api, staff, setup.org["id"], event["id"])
    reply = publish(local_api, staff, setup.org["id"], event["id"])
    assert reply.status == 200
    assert reply.json()["event"]["status"] == "published"
    # Staff can also work on the owner's event.
    add_ticket_type(local_api, staff, setup.org["id"], setup.event["id"])


# --- create event --------------------------------------------------------------------------


def test_create_event_shape_and_utc_conversion(local_api, setup):
    org_id = setup.org["id"]
    reply = local_api.send(
        Request(
            "POST",
            f"/api/orgs/{org_id}/events",
            event_body(starts_at_local="2027-03-20T10:00", ends_at_local="2027-03-20T12:30:15"),
            setup.owner.auth,
        )
    )
    assert reply.status == 201
    assert set(reply.json()) == {"event"}
    event = reply.json()["event"]
    assert set(event) == EVENT_KEYS
    assert event["status"] == "draft"
    assert event["org_id"] == org_id
    assert event["cover_url"] is None
    assert event["description"] == "Doors at 7"
    # Local strings come back exactly as sent, in both accepted forms.
    assert event["starts_at_local"] == "2027-03-20T10:00"
    assert event["ends_at_local"] == "2027-03-20T12:30:15"
    # Toronto is on EDT (UTC-4) on March 20, 2027.
    assert event["starts_at"] == "2027-03-20T14:00:00Z"
    assert event["ends_at"] == "2027-03-20T16:30:15Z"
    assert event["created_at"].endswith("Z")


def test_winter_time_uses_standard_offset(local_api, setup):
    event = create_event(
        local_api, setup.owner, setup.org["id"],
        starts_at_local="2027-01-15T10:00", ends_at_local="2027-01-15T11:00",
    )
    assert event["starts_at"] == "2027-01-15T15:00:00Z"


def test_description_is_optional_and_defaults_to_empty(local_api, setup):
    body = event_body()
    del body["description"]
    reply = local_api.send(Request("POST", f"/api/orgs/{setup.org['id']}/events", body, setup.owner.auth))
    assert reply.status == 201
    assert reply.json()["event"]["description"] == ""


def test_past_events_are_allowed(local_api, setup):
    event = create_event(
        local_api, setup.owner, setup.org["id"],
        starts_at_local="2001-01-01T10:00", ends_at_local="2001-01-01T11:00",
    )
    assert event["starts_at"] == "2001-01-01T15:00:00Z"


@pytest.mark.parametrize("zone", ["Mars/Olympus", "america/toronto", "", "EST 5"])
def test_unknown_timezone_is_validation_error(local_api, setup, zone):
    reply = local_api.send(
        Request("POST", f"/api/orgs/{setup.org['id']}/events", event_body(timezone=zone), setup.owner.auth)
    )
    assert_error(reply, 400, "validation_error")


def test_dst_gap_is_invalid_local_time(local_api, setup):
    reply = local_api.send(
        Request(
            "POST",
            f"/api/orgs/{setup.org['id']}/events",
            event_body(starts_at_local="2027-03-14T02:30", ends_at_local="2027-03-14T05:00"),
            setup.owner.auth,
        )
    )
    assert_error(reply, 400, "invalid_local_time")
    reply = local_api.send(
        Request(
            "POST",
            f"/api/orgs/{setup.org['id']}/events",
            event_body(starts_at_local="2027-03-14T01:00", ends_at_local="2027-03-14T02:15"),
            setup.owner.auth,
        )
    )
    assert_error(reply, 400, "invalid_local_time")


def test_ambiguous_fall_back_time_resolves_to_earlier_instant(local_api, setup):
    event = create_event(
        local_api, setup.owner, setup.org["id"],
        starts_at_local="2027-11-07T01:30", ends_at_local="2027-11-07T03:00",
    )
    # 01:30 EDT (UTC-4), not 01:30 EST (06:30Z).
    assert event["starts_at"] == "2027-11-07T05:30:00Z"
    assert event["starts_at_local"] == "2027-11-07T01:30"


@pytest.mark.parametrize(
    "start,end",
    [("2027-06-01T19:00", "2027-06-01T19:00"), ("2027-06-01T19:00", "2027-06-01T18:59")],
    ids=["equal", "before"],
)
def test_ends_at_must_be_after_starts_at(local_api, setup, start, end):
    reply = local_api.send(
        Request(
            "POST",
            f"/api/orgs/{setup.org['id']}/events",
            event_body(starts_at_local=start, ends_at_local=end),
            setup.owner.auth,
        )
    )
    assert_error(reply, 400, "validation_error")


@pytest.mark.parametrize(
    "override",
    [
        {"title": ""},
        {"title": "   "},
        {"title": "x" * 201},
        {"title": "bad\nline"},
        {"title": 5},
        {"description": "x" * 10_001},
        {"description": "nul\x00here"},
        {"description": None},
        {"starts_at_local": "2027-06-01T19:00Z"},
        {"starts_at_local": "2027-06-01T19:00:00-04:00"},
        {"starts_at_local": "2027-06-01"},
        {"starts_at_local": "2027-02-30T19:00"},
        {"starts_at_local": "0001-01-01T00:00", "timezone": "Asia/Tokyo"},
        {"ends_at_local": 20270601},
        {"timezone": None},
        {"cover_url": "http://x"},
    ],
    ids=[
        "empty-title", "blank-title", "long-title", "control-title", "number-title",
        "long-description", "nul-description", "null-description", "local-with-z",
        "local-with-offset", "date-only", "not-a-date", "out-of-range", "number-local",
        "null-timezone", "unknown-field",
    ],
)
def test_invalid_event_bodies_are_rejected(local_api, setup, override):
    reply = local_api.send(
        Request("POST", f"/api/orgs/{setup.org['id']}/events", event_body(**override), setup.owner.auth)
    )
    assert_error(reply, 400, "validation_error")


@pytest.mark.parametrize("missing", ["title", "timezone", "starts_at_local", "ends_at_local"])
def test_required_event_fields(local_api, setup, missing):
    body = event_body()
    del body[missing]
    reply = local_api.send(Request("POST", f"/api/orgs/{setup.org['id']}/events", body, setup.owner.auth))
    assert_error(reply, 400, "validation_error")


def test_long_description_at_limit_is_accepted(local_api, setup):
    event = create_event(local_api, setup.owner, setup.org["id"], description="d" * 10_000)
    assert len(event["description"]) == 10_000


# --- ticket types ---------------------------------------------------------------------------


def _tt_path(setup: Setup) -> str:
    return f"/api/orgs/{setup.org['id']}/events/{setup.event['id']}/ticket-types"


def test_ticket_type_shape_defaults_and_remaining(local_api, setup):
    reply = local_api.send(Request("POST", _tt_path(setup), ticket_type_body(quantity=7), setup.owner.auth))
    assert reply.status == 201
    assert set(reply.json()) == {"ticket_type"}
    tt = reply.json()["ticket_type"]
    assert set(tt) == TICKET_TYPE_KEYS
    assert tt["event_id"] == setup.event["id"]
    assert tt["max_per_order"] == 10
    assert tt["sales_start"] is None and tt["sales_end"] is None
    assert tt["remaining"] == tt["quantity"] == 7
    assert UUID_RE.fullmatch(tt["id"])
    text = reply.body.decode()
    assert '"sold"' not in text and '"held"' not in text and '"seq"' not in text


@pytest.mark.parametrize(
    "override",
    [
        {"price_cents": 0},
        {"price_cents": 100_000_000},
        {"quantity": 1},
        {"quantity": 1_000_000},
        {"max_per_order": 1},
        {"max_per_order": 1_000},
        {"sales_start": None, "sales_end": None},
    ],
    ids=["price-0", "price-max", "qty-1", "qty-max", "mpo-1", "mpo-max", "null-window"],
)
def test_ticket_type_bounds_are_accepted(local_api, setup, override):
    reply = local_api.send(Request("POST", _tt_path(setup), ticket_type_body(**override), setup.owner.auth))
    assert reply.status == 201
    tt = reply.json()["ticket_type"]
    for key, value in override.items():
        assert tt[key] == value


@pytest.mark.parametrize(
    "override",
    [
        {"price_cents": -1},
        {"price_cents": 100_000_001},
        {"quantity": 0},
        {"quantity": 1_000_001},
        {"max_per_order": 0},
        {"max_per_order": 1_001},
        {"quantity": True},
        {"price_cents": 1.5},
        {"price_cents": 10.0},
        {"quantity": "5"},
        {"max_per_order": None},
        {"price_cents": 10**40},
        {"name": ""},
        {"name": "  "},
        {"name": "x" * 201},
        {"name": "ctl\x07"},
        {"sold": 0},
    ],
    ids=[
        "price-neg", "price-over", "qty-0", "qty-over", "mpo-0", "mpo-over", "bool-int",
        "float-int", "whole-float", "string-int", "null-mpo", "huge-int", "empty-name",
        "blank-name", "long-name", "control-name", "unknown-field",
    ],
)
def test_ticket_type_invalid_values_are_rejected(local_api, setup, override):
    reply = local_api.send(Request("POST", _tt_path(setup), ticket_type_body(**override), setup.owner.auth))
    assert_error(reply, 400, "validation_error")


@pytest.mark.parametrize("missing", ["name", "price_cents", "quantity"])
def test_ticket_type_required_fields(local_api, setup, missing):
    body = ticket_type_body()
    del body[missing]
    assert_error(local_api.send(Request("POST", _tt_path(setup), body, setup.owner.auth)), 400, "validation_error")


def test_sales_window_is_normalised_to_utc(local_api, setup):
    tt = add_ticket_type(
        local_api, setup.owner, setup.org["id"], setup.event["id"],
        sales_start="2027-05-01T09:00:00-04:00", sales_end="2027-06-01T12:00:00Z",
    )
    assert tt["sales_start"] == "2027-05-01T13:00:00Z"
    assert tt["sales_end"] == "2027-06-01T12:00:00Z"


@pytest.mark.parametrize(
    "override",
    [
        {"sales_start": "2027-05-01T09:00:00"},
        {"sales_end": "2027-05-01"},
        {"sales_start": "soon"},
        {"sales_start": 1767225600},
        {"sales_start": "2027-06-01T12:00:00Z", "sales_end": "2027-06-01T12:00:00Z"},
        {"sales_start": "2027-06-01T12:00:00Z", "sales_end": "2027-06-01T11:00:00Z"},
    ],
    ids=["no-zone", "date-only", "word", "number", "equal", "end-before-start"],
)
def test_bad_sales_window_is_rejected(local_api, setup, override):
    reply = local_api.send(Request("POST", _tt_path(setup), ticket_type_body(**override), setup.owner.auth))
    assert_error(reply, 400, "validation_error")


def test_ticket_type_can_be_added_to_a_published_event(local_api, setup):
    add_ticket_type(local_api, setup.owner, setup.org["id"], setup.event["id"], name="Early")
    assert publish(local_api, setup.owner, setup.org["id"], setup.event["id"]).status == 200
    add_ticket_type(local_api, setup.owner, setup.org["id"], setup.event["id"], name="Late", quantity=3)
    data = local_api.send(Request("GET", f"/api/events/{setup.event['id']}")).json()
    assert [t["name"] for t in data["ticket_types"]] == ["Early", "Late"]  # oldest first


# --- publish -----------------------------------------------------------------------------------


def test_publish_without_ticket_types_is_409(local_api, setup):
    reply = publish(local_api, setup.owner, setup.org["id"], setup.event["id"])
    assert_error(reply, 409, "no_ticket_types")
    assert_error(local_api.send(Request("GET", f"/api/events/{setup.event['id']}")), 404, "not_found")


def test_publishing_twice_returns_200_and_changes_nothing(local_api, setup):
    add_ticket_type(local_api, setup.owner, setup.org["id"], setup.event["id"])
    first = publish(local_api, setup.owner, setup.org["id"], setup.event["id"])
    second = publish(local_api, setup.owner, setup.org["id"], setup.event["id"])
    assert first.status == second.status == 200
    assert first.json() == second.json()
    assert second.json()["event"]["status"] == "published"


def test_publish_ignores_any_request_body(local_api, setup):
    add_ticket_type(local_api, setup.owner, setup.org["id"], setup.event["id"])
    path = f"/api/orgs/{setup.org['id']}/events/{setup.event['id']}/publish"
    reply = local_api.send(Request("POST", path, {"status": "cancelled"}, setup.owner.auth))
    assert reply.status == 200
    assert reply.json()["event"]["status"] == "published"


# --- cancelled events (database-assisted) ----------------------------------------------------------


def test_db_assisted_cancelled_event_rejects_changes_and_is_hidden(local_api, setup, cancel_in_db):
    add_ticket_type(local_api, setup.owner, setup.org["id"], setup.event["id"])
    assert publish(local_api, setup.owner, setup.org["id"], setup.event["id"]).status == 200
    cancel_in_db(setup.event["id"])

    assert_error(local_api.send(Request("GET", f"/api/events/{setup.event['id']}")), 404, "not_found")
    assert_error(publish(local_api, setup.owner, setup.org["id"], setup.event["id"]), 409, "event_cancelled")
    reply = local_api.send(Request("POST", _tt_path(setup), ticket_type_body(), setup.owner.auth))
    assert_error(reply, 409, "event_cancelled")
    # Validation still comes before the state conflict.
    reply = local_api.send(Request("POST", _tt_path(setup), ticket_type_body(quantity=0), setup.owner.auth))
    assert_error(reply, 400, "validation_error")


# --- public read -----------------------------------------------------------------------------------


def test_public_read_ignores_authorization_header(local_api, setup):
    add_ticket_type(local_api, setup.owner, setup.org["id"], setup.event["id"])
    publish(local_api, setup.owner, setup.org["id"], setup.event["id"])
    path = f"/api/events/{setup.event['id']}"
    plain = local_api.send(Request("GET", path))
    for headers in (
        {"Authorization": "Bearer garbage"},
        {"Authorization": "Basic Zm9vOmJhcg=="},
        setup.owner.auth,
    ):
        reply = local_api.send(Request("GET", path, headers=headers))
        assert reply.status == 200
        assert reply.json() == plain.json()


def test_public_read_of_unknown_event_is_404(local_api):
    assert_error(local_api.send(Request("GET", f"/api/events/{uuid.uuid4()}")), 404, "not_found")
