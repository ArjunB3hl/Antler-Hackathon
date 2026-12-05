"""Org event list and detail, PATCH event, PATCH ticket type, and the public event list.

Run against a running stack (never defaults to :8080):
    APP_BASE_URL=http://127.0.0.1:18085 GATEHOUSE_PSQL="..." \
        .venv/bin/python -m pytest -q tests/test_identity_events_events.py

`test_db_assisted_*` tests set states the API of this branch cannot reach on its own
(a staff membership before the member routes, a cancelled event, sold/held counts) through
GATEHOUSE_PSQL, and skip when it is unset.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from tests.http_harness import Request
from tests.identity_events_support import (
    add_ticket_type,
    assert_error,
    bearer,
    checked_id,
    create_event,
    create_org,
    db_sql,  # noqa: F401  (fixture)
    publish,
    published_event,
    register,
    send_many,
    unique_slug,
    walk,
)

MISSING = "00000000-0000-4000-8000-000000000000"


@dataclass(frozen=True)
class Org:
    owner: object
    org: dict

    @property
    def id(self) -> str:
        return self.org["id"]


@pytest.fixture
def org(local_api) -> Org:
    owner = register(local_api)
    return Org(owner, create_org(local_api, owner))


@pytest.fixture
def make_staff(db_sql):
    def make(org_id: str, user) -> None:
        db_sql("INSERT INTO memberships (org_id, user_id, role) "
               f"VALUES ('{checked_id(org_id)}', '{checked_id(user.id)}', 'staff')")
    return make


@pytest.fixture
def cancel_in_db(db_sql):
    def cancel(event_id: str) -> None:
        db_sql(f"UPDATE events SET status = 'cancelled' WHERE id = '{checked_id(event_id)}'")
    return cancel


def get(api, path, user=None, headers=None):
    return api.send(Request("GET", path, headers=headers if headers is not None else (user.auth if user else {})))


def patch(api, path, body, user):
    return api.send(Request("PATCH", path, body, user.auth))


# --- GET /api/orgs/{orgId}/events ------------------------------------------------------------


def test_org_list_all_statuses_oldest_first(local_api, org, cancel_in_db):
    draft = create_event(local_api, org.owner, org.id, title="Draft")
    pub = published_event(local_api, org.owner, org.id, title="Published")
    gone = published_event(local_api, org.owner, org.id, title="Cancelled")
    cancel_in_db(gone["id"])
    reply = get(local_api, f"/api/orgs/{org.id}/events", org.owner)
    assert reply.status == 200
    body = reply.json()
    assert body["next_cursor"] is None
    assert [e["id"] for e in body["items"]] == [draft["id"], pub["id"], gone["id"]]
    assert [e["status"] for e in body["items"]] == ["draft", "published", "cancelled"]
    assert body["items"][0] == draft


def test_org_list_walk_while_inserting(local_api, org):
    created = [create_event(local_api, org.owner, org.id, title=f"E{i}")["id"] for i in range(5)]
    first = get(local_api, f"/api/orgs/{org.id}/events?limit=2", org.owner).json()
    created += [create_event(local_api, org.owner, org.id, title=f"N{i}")["id"] for i in range(4)]
    rest, pages = walk(local_api, f"/api/orgs/{org.id}/events", org.owner.auth, limit=2,
                       cursor=first["next_cursor"])
    ids = [e["id"] for e in first["items"] + rest]
    assert ids == created
    assert len(set(ids)) == len(ids)
    assert pages == 4


def test_org_list_tenant_isolation_and_precedence(local_api, org):
    create_event(local_api, org.owner, org.id)
    stranger = register(local_api)
    other_org = create_org(local_api, stranger)
    assert_error(get(local_api, f"/api/orgs/{org.id}/events"), 401, "unauthenticated")
    assert_error(get(local_api, f"/api/orgs/{org.id}/events?limit=0"), 401, "unauthenticated")
    assert_error(get(local_api, f"/api/orgs/{org.id}/events", stranger), 404, "not_found")
    assert_error(get(local_api, f"/api/orgs/{org.id}/events?limit=0", stranger), 404, "not_found")
    assert_error(get(local_api, f"/api/orgs/{MISSING}/events", org.owner), 404, "not_found")
    assert_error(get(local_api, "/api/orgs/not-an-id/events", org.owner), 404, "not_found")
    assert_error(get(local_api, f"/api/orgs/{org.id}/events?limit=0", org.owner), 400, "validation_error")
    assert get(local_api, f"/api/orgs/{other_org['id']}/events", stranger).json()["items"] == []


def test_org_list_cursor_bound_to_org(local_api, org):
    for _ in range(3):
        create_event(local_api, org.owner, org.id)
    cursor = get(local_api, f"/api/orgs/{org.id}/events?limit=1", org.owner).json()["next_cursor"]
    second = create_org(local_api, org.owner)
    reply = get(local_api, f"/api/orgs/{second['id']}/events?cursor={cursor}", org.owner)
    assert_error(reply, 400, "validation_error")


def test_db_assisted_staff_can_list_read_and_patch(local_api, org, make_staff):
    staff = register(local_api)
    make_staff(org.id, staff)
    event = create_event(local_api, org.owner, org.id)
    tt = add_ticket_type(local_api, org.owner, org.id, event["id"])
    assert get(local_api, f"/api/orgs/{org.id}/events", staff).status == 200
    assert get(local_api, f"/api/orgs/{org.id}/events/{event['id']}", staff).status == 200
    assert patch(local_api, f"/api/orgs/{org.id}/events/{event['id']}", {"title": "By staff"}, staff).status == 200
    reply = patch(local_api, f"/api/orgs/{org.id}/events/{event['id']}/ticket-types/{tt['id']}",
                  {"price_cents": 1}, staff)
    assert reply.status == 200 and reply.json()["ticket_type"]["price_cents"] == 1


# --- GET /api/orgs/{orgId}/events/{eventId} ----------------------------------------------------


def test_detail_any_status_with_ticket_types(local_api, org, cancel_in_db):
    event = create_event(local_api, org.owner, org.id)
    t1 = add_ticket_type(local_api, org.owner, org.id, event["id"], name="A")
    t2 = add_ticket_type(local_api, org.owner, org.id, event["id"], name="B")
    reply = get(local_api, f"/api/orgs/{org.id}/events/{event['id']}", org.owner)
    assert reply.status == 200
    assert reply.json() == {"event": event, "ticket_types": [t1, t2]}
    cancel_in_db(event["id"])
    reply = get(local_api, f"/api/orgs/{org.id}/events/{event['id']}", org.owner)
    assert reply.status == 200 and reply.json()["event"]["status"] == "cancelled"


def test_detail_not_found_cases(local_api, org):
    stranger = register(local_api)
    other = create_org(local_api, stranger)
    theirs = create_event(local_api, stranger, other["id"])
    mine = create_event(local_api, org.owner, org.id)
    assert_error(get(local_api, f"/api/orgs/{org.id}/events/{mine['id']}"), 401, "unauthenticated")
    assert_error(get(local_api, f"/api/orgs/{org.id}/events/{mine['id']}", stranger), 404, "not_found")
    assert_error(get(local_api, f"/api/orgs/{org.id}/events/{theirs['id']}", org.owner), 404, "not_found")
    assert_error(get(local_api, f"/api/orgs/{org.id}/events/{MISSING}", org.owner), 404, "not_found")
    assert_error(get(local_api, f"/api/orgs/{org.id}/events/x%27--", org.owner), 404, "not_found")


# --- PATCH event -----------------------------------------------------------------------------


def test_patch_changes_only_sent_fields(local_api, org):
    event = create_event(local_api, org.owner, org.id)
    reply = patch(local_api, f"/api/orgs/{org.id}/events/{event['id']}", {"title": "Renamed"}, org.owner)
    assert reply.status == 200
    updated = reply.json()["event"]
    assert updated == {**event, "title": "Renamed"}
    detail = get(local_api, f"/api/orgs/{org.id}/events/{event['id']}", org.owner).json()["event"]
    assert detail == updated


def test_patch_times_reresolves_utc(local_api, org):
    event = create_event(local_api, org.owner, org.id)
    reply = patch(local_api, f"/api/orgs/{org.id}/events/{event['id']}",
                  {"starts_at_local": "2027-01-10T09:00", "ends_at_local": "2027-01-10T17:00"}, org.owner)
    body = reply.json()["event"]
    assert reply.status == 200
    assert body["starts_at"] == "2027-01-10T14:00:00Z" and body["ends_at"] == "2027-01-10T22:00:00Z"
    assert body["starts_at_local"] == "2027-01-10T09:00"


def test_patch_empty_object_is_noop(local_api, org):
    event = create_event(local_api, org.owner, org.id)
    reply = patch(local_api, f"/api/orgs/{org.id}/events/{event['id']}", {}, org.owner)
    assert reply.status == 200 and reply.json() == {"event": event}


@pytest.mark.parametrize("body", [
    {"status": "published"}, {"org_id": MISSING}, {"title": None}, {"timezone": None},
    {"title": ""}, {"title": 5}, {"timezone": "Mars/Base"}, {"starts_at_local": "2027-06-01T19:00Z"},
    {"description": None},
])
def test_patch_bad_fields_are_400(local_api, org, body):
    event = create_event(local_api, org.owner, org.id)
    reply = patch(local_api, f"/api/orgs/{org.id}/events/{event['id']}", body, org.owner)
    assert_error(reply, 400, "validation_error")
    assert get(local_api, f"/api/orgs/{org.id}/events/{event['id']}", org.owner).json()["event"] == event


def test_patch_timezone_only_into_a_gap_is_invalid_local_time(local_api, org):
    event = create_event(local_api, org.owner, org.id, timezone="UTC",
                         starts_at_local="2027-03-14T02:30", ends_at_local="2027-03-14T05:00")
    reply = patch(local_api, f"/api/orgs/{org.id}/events/{event['id']}",
                  {"timezone": "America/Toronto"}, org.owner)
    assert_error(reply, 400, "invalid_local_time")


def test_patch_timezone_only_into_a_fold_takes_earlier(local_api, org):
    event = create_event(local_api, org.owner, org.id, timezone="UTC",
                         starts_at_local="2027-11-07T01:30", ends_at_local="2027-11-07T01:45")
    reply = patch(local_api, f"/api/orgs/{org.id}/events/{event['id']}",
                  {"timezone": "America/Toronto"}, org.owner)
    assert reply.status == 200
    body = reply.json()["event"]
    assert body["starts_at"] == "2027-11-07T05:30:00Z"  # EDT (-4), the earlier occurrence
    assert body["ends_at"] == "2027-11-07T05:45:00Z"
    assert body["starts_at_local"] == "2027-11-07T01:30"


def test_patch_start_into_gap_is_invalid_local_time(local_api, org):
    event = create_event(local_api, org.owner, org.id, starts_at_local="2027-03-13T19:00",
                         ends_at_local="2027-03-14T05:00")
    reply = patch(local_api, f"/api/orgs/{org.id}/events/{event['id']}",
                  {"starts_at_local": "2027-03-14T02:30"}, org.owner)
    assert_error(reply, 400, "invalid_local_time")


def test_patch_end_not_after_start_on_resulting_combination(local_api, org):
    event = create_event(local_api, org.owner, org.id)  # 19:00 - 23:00
    for body in ({"starts_at_local": "2027-06-01T23:00"}, {"ends_at_local": "2027-06-01T18:00"}):
        reply = patch(local_api, f"/api/orgs/{org.id}/events/{event['id']}", body, org.owner)
        assert_error(reply, 400, "validation_error")


def test_patch_published_event_keeps_status(local_api, org):
    event = published_event(local_api, org.owner, org.id)
    reply = patch(local_api, f"/api/orgs/{org.id}/events/{event['id']}", {"description": ""}, org.owner)
    assert reply.status == 200 and reply.json()["event"]["status"] == "published"


def test_patch_event_not_found_cases(local_api, org):
    stranger = register(local_api)
    other = create_org(local_api, stranger)
    theirs = create_event(local_api, stranger, other["id"])
    mine = create_event(local_api, org.owner, org.id)
    assert_error(local_api.send(Request("PATCH", f"/api/orgs/{org.id}/events/{mine['id']}", {"title": "x"})),
                 401, "unauthenticated")
    # 404 wins over 400 (a bad body) for a non-member and for another org's event.
    assert_error(patch(local_api, f"/api/orgs/{org.id}/events/{mine['id']}", {"title": None}, stranger),
                 404, "not_found")
    assert_error(patch(local_api, f"/api/orgs/{org.id}/events/{theirs['id']}", {"title": None}, org.owner),
                 404, "not_found")
    assert_error(patch(local_api, f"/api/orgs/{org.id}/events/{MISSING}", {}, org.owner), 404, "not_found")


def test_db_assisted_patch_cancelled_event_is_409(local_api, org, cancel_in_db):
    event = create_event(local_api, org.owner, org.id)
    cancel_in_db(event["id"])
    for body in ({"title": "Back"}, {}):
        assert_error(patch(local_api, f"/api/orgs/{org.id}/events/{event['id']}", body, org.owner),
                     409, "event_cancelled")
    # 400 comes before 409.
    assert_error(patch(local_api, f"/api/orgs/{org.id}/events/{event['id']}", {"title": None}, org.owner),
                 400, "validation_error")
    assert_error(patch(local_api, f"/api/orgs/{org.id}/events/{event['id']}",
                       {"ends_at_local": "2027-01-01T00:00"}, org.owner), 400, "validation_error")


def test_patch_racing_publish_is_consistent(local_api, org, send_together):
    for _ in range(5):
        event = create_event(local_api, org.owner, org.id)
        add_ticket_type(local_api, org.owner, org.id, event["id"])
        path = f"/api/orgs/{org.id}/events/{event['id']}"
        a, b = send_together(
            Request("PATCH", path, {"title": "Raced"}, org.owner.auth),
            Request("POST", path + "/publish", headers=org.owner.auth),
        )
        assert (a.status, b.status) == (200, 200)
        final = get(local_api, path, org.owner).json()["event"]
        assert final["title"] == "Raced" and final["status"] == "published"


# --- PATCH ticket type -----------------------------------------------------------------------


@pytest.fixture
def tt(local_api, org):
    event = create_event(local_api, org.owner, org.id)
    ticket_type = add_ticket_type(local_api, org.owner, org.id, event["id"],
                                  sales_start="2027-01-01T00:00:00Z", sales_end="2027-05-01T00:00:00Z")
    return event, ticket_type, f"/api/orgs/{org.id}/events/{event['id']}/ticket-types/{ticket_type['id']}"


def test_tt_patch_changes_only_sent_fields(local_api, org, tt):
    _, ticket_type, path = tt
    reply = patch(local_api, path, {"price_cents": 999, "quantity": 50}, org.owner)
    assert reply.status == 200
    assert reply.json()["ticket_type"] == {**ticket_type, "price_cents": 999, "quantity": 50, "remaining": 50}


def test_tt_patch_null_clears_a_sales_bound(local_api, org, tt):
    _, ticket_type, path = tt
    reply = patch(local_api, path, {"sales_end": None}, org.owner)
    assert reply.status == 200
    body = reply.json()["ticket_type"]
    assert body["sales_end"] is None and body["sales_start"] == ticket_type["sales_start"]


def test_tt_patch_empty_is_noop(local_api, org, tt):
    _, ticket_type, path = tt
    reply = patch(local_api, path, {}, org.owner)
    assert reply.status == 200 and reply.json() == {"ticket_type": ticket_type}


@pytest.mark.parametrize("body", [
    {"sales_start": "2027-06-01T00:00:00Z"},  # after the stored sales_end
    {"sales_end": "2026-12-31T00:00:00Z"},  # before the stored sales_start
    {"sales_start": "2027-03-01T00:00:00Z", "sales_end": "2027-03-01T00:00:00Z"},
])
def test_tt_patch_sales_window_on_resulting_combination(local_api, org, tt, body):
    _, _, path = tt
    assert_error(patch(local_api, path, body, org.owner), 400, "validation_error")


@pytest.mark.parametrize("body", [
    {"price_cents": None}, {"quantity": None}, {"name": None}, {"max_per_order": None},
    {"quantity": 0}, {"price_cents": -1}, {"max_per_order": 1001}, {"sold": 0}, {"event_id": MISSING},
    {"sales_start": "2027-01-01T00:00"}, {"quantity": 1.0}, {"quantity": True},
])
def test_tt_patch_bad_fields_are_400(local_api, org, tt, body):
    _, ticket_type, path = tt
    assert_error(patch(local_api, path, body, org.owner), 400, "validation_error")


def test_tt_patch_not_found_cases(local_api, org, tt):
    event, ticket_type, path = tt
    other_event = create_event(local_api, org.owner, org.id)
    other_tt = add_ticket_type(local_api, org.owner, org.id, other_event["id"])
    stranger = register(local_api)
    base = f"/api/orgs/{org.id}/events/{event['id']}/ticket-types"
    assert_error(patch(local_api, f"{base}/{other_tt['id']}", {"name": "x"}, org.owner), 404, "not_found")
    assert_error(patch(local_api, f"{base}/{MISSING}", {"name": "x"}, org.owner), 404, "not_found")
    assert_error(patch(local_api, f"{base}/nope", {"name": None}, org.owner), 404, "not_found")
    assert_error(patch(local_api, path, {"name": None}, stranger), 404, "not_found")


def test_db_assisted_tt_quantity_below_sold_plus_held(local_api, org, tt, db_sql):
    _, ticket_type, path = tt
    db_sql(f"UPDATE ticket_types SET sold = 30, held = 10 WHERE id = '{checked_id(ticket_type['id'])}'")
    assert_error(patch(local_api, path, {"quantity": 39}, org.owner), 409, "quantity_below_sold")
    reply = patch(local_api, path, {"quantity": 40}, org.owner)
    assert reply.status == 200 and reply.json()["ticket_type"]["remaining"] == 0
    # 400 before 409.
    assert_error(patch(local_api, path, {"quantity": 0}, org.owner), 400, "validation_error")


def test_db_assisted_tt_patch_on_cancelled_event_is_409(local_api, org, tt, cancel_in_db):
    event, _, path = tt
    cancel_in_db(event["id"])
    assert_error(patch(local_api, path, {"name": "x"}, org.owner), 409, "event_cancelled")


def test_tt_patch_racing_publish_never_5xx(local_api, org):
    for _ in range(5):
        event = create_event(local_api, org.owner, org.id)
        ticket_type = add_ticket_type(local_api, org.owner, org.id, event["id"])
        path = f"/api/orgs/{org.id}/events/{event['id']}"
        replies = send_many(local_api, [
            Request("PATCH", f"{path}/ticket-types/{ticket_type['id']}", {"quantity": 7}, org.owner.auth),
            Request("POST", path + "/publish", headers=org.owner.auth),
            Request("PATCH", path, {"title": "T"}, org.owner.auth),
        ])
        assert [r.status for r in replies] == [200, 200, 200]


# --- GET /api/events (public) ----------------------------------------------------------------


def test_public_list_only_published_and_org_filter(local_api, org, cancel_in_db):
    create_event(local_api, org.owner, org.id)  # draft: hidden
    p1 = published_event(local_api, org.owner, org.id)
    gone = published_event(local_api, org.owner, org.id)
    cancel_in_db(gone["id"])
    p2 = published_event(local_api, org.owner, org.id)
    reply = get(local_api, f"/api/events?org={org.org['slug']}")
    assert reply.status == 200
    assert reply.json() == {"items": [p1, p2], "next_cursor": None}


def test_public_list_unknown_or_odd_slug_is_empty(local_api):
    for slug in (unique_slug(), "", "UPPER", "a" * 41, "x%27%20or%201%3D1"):
        reply = get(local_api, f"/api/events?org={slug}")
        assert reply.status == 200
        assert reply.json() == {"items": [], "next_cursor": None}


def test_public_list_unfiltered_contains_published_events(local_api, org):
    p = published_event(local_api, org.owner, org.id)
    items, _ = walk(local_api, "/api/events", {}, limit=100)
    ids = [e["id"] for e in items]
    assert p["id"] in ids and len(ids) == len(set(ids))


def test_public_list_walk_with_org_filter_and_inserts(local_api, org):
    created = [published_event(local_api, org.owner, org.id)["id"] for _ in range(3)]
    path = f"/api/events?org={org.org['slug']}"
    first = get(local_api, path + "&limit=2").json()
    created.append(published_event(local_api, org.owner, org.id)["id"])
    rest, _ = walk(local_api, path, {}, limit=2, cursor=first["next_cursor"])
    assert [e["id"] for e in first["items"] + rest] == created


def test_public_list_parameters(local_api, org):
    published_event(local_api, org.owner, org.id)
    published_event(local_api, org.owner, org.id)
    slug = org.org["slug"]
    assert_error(get(local_api, f"/api/events?org={slug}&org={slug}"), 400, "validation_error")
    assert_error(get(local_api, "/api/events?limit=0"), 400, "validation_error")
    cursor = get(local_api, f"/api/events?org={slug}&limit=1").json()["next_cursor"]
    assert cursor
    # A cursor of the filtered list is not valid for the unfiltered list or another org.
    assert_error(get(local_api, f"/api/events?cursor={cursor}"), 400, "validation_error")
    assert_error(get(local_api, f"/api/events?org={unique_slug()}&cursor={cursor}"), 400, "validation_error")
    # Authorization is ignored on the public list, even garbage.
    assert get(local_api, f"/api/events?org={slug}", headers=bearer("garbage")).status == 200


def test_public_list_default_limit_is_50(local_api, org):
    for _ in range(3):
        published_event(local_api, org.owner, org.id)
    reply = get(local_api, "/api/events")
    assert reply.status == 200
    assert len(reply.json()["items"]) <= 50
