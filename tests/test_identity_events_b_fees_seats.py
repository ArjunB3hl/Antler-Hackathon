"""Addendum B (identity-events lane): fee_cents on ticket types, tax_rate_bps on events, seated
ticket types created with `seats`, and the public seat map.

Seat statuses `held` / `sold` are produced by the orders lane; until it lands, the tests that need
them set seat rows directly (database-assisted, GATEHOUSE_PSQL) on a real pending order."""

from __future__ import annotations

import uuid

import pytest

from tests.http_harness import Request
from tests.identity_events_support import (
    add_ticket_type,
    assert_error,
    checked_id,
    create_event,
    create_org,
    db_sql,  # noqa: F401  (fixture)
    publish,
    register,
    walk,
)
from tests.team_fixtures import add_team_member, create_event_in_team, create_team
from tests.test_identity_events_teams import join_org

MISSING = "00000000-0000-4000-8000-000000000000"


@pytest.fixture
def org(local_api):
    owner = register(local_api)
    return owner, create_org(local_api, owner)["id"]


def tt_path(org_id: str, event_id: str) -> str:
    return f"/api/orgs/{org_id}/events/{event_id}/ticket-types"


def post_tt(api, owner, org_id, event_id, body):
    return api.send(Request("POST", tt_path(org_id, event_id), body, owner.auth))


def seat_map_path(event_id: str, tt_id: str) -> str:
    return f"/api/events/{event_id}/ticket-types/{tt_id}/seats"


def seated_type(api, owner, org_id, event_id, seats, **extra) -> dict:
    reply = post_tt(api, owner, org_id, event_id,
                    {"name": "Floor", "price_cents": 5000, "seats": seats, **extra})
    assert reply.status == 201
    return reply.json()["ticket_type"]


# --- fees and tax ---------------------------------------------------------------------------


def test_fee_and_tax_default_to_zero(local_api, org):
    owner, org_id = org
    event = create_event(local_api, owner, org_id)
    assert event["tax_rate_bps"] == 0
    tt = add_ticket_type(local_api, owner, org_id, event["id"])
    assert tt["fee_cents"] == 0 and tt["seated"] is False


def test_fee_and_tax_set_on_create_and_shown_publicly(local_api, org):
    owner, org_id = org
    event = create_event(local_api, owner, org_id, tax_rate_bps=1300)
    assert event["tax_rate_bps"] == 1300
    tt = add_ticket_type(local_api, owner, org_id, event["id"], fee_cents=250)
    assert tt["fee_cents"] == 250
    assert publish(local_api, owner, org_id, event["id"]).status == 200
    public = local_api.send(Request("GET", f"/api/events/{event['id']}")).json()
    assert public["event"]["tax_rate_bps"] == 1300
    assert public["ticket_types"][0]["fee_cents"] == 250
    assert public["ticket_types"][0]["seated"] is False
    listed = local_api.send(Request("GET", f"/api/orgs/{org_id}/events/{event['id']}",
                                    headers=owner.auth)).json()
    assert listed["event"]["tax_rate_bps"] == 1300 and listed["ticket_types"][0]["fee_cents"] == 250


def test_fee_and_tax_bounds(local_api, org):
    owner, org_id = org
    for tax in (0, 2500):
        assert create_event(local_api, owner, org_id, tax_rate_bps=tax)["tax_rate_bps"] == tax
    event = create_event(local_api, owner, org_id)
    for fee in (0, 100_000_000):
        assert add_ticket_type(local_api, owner, org_id, event["id"], fee_cents=fee)["fee_cents"] == fee
    base = {"title": "T", "timezone": "UTC", "starts_at_local": "2027-06-01T19:00",
            "ends_at_local": "2027-06-01T23:00"}
    for bad in (-1, 2501, None, "100", 12.5, True):
        reply = local_api.send(Request("POST", f"/api/orgs/{org_id}/events",
                                       {**base, "tax_rate_bps": bad}, owner.auth))
        assert_error(reply, 400, "validation_error")
    for bad in (-1, 100_000_001, None, "1", 1.5, False):
        reply = post_tt(local_api, owner, org_id, event["id"],
                        {"name": "GA", "price_cents": 1, "quantity": 1, "fee_cents": bad})
        assert_error(reply, 400, "validation_error")


def test_fee_and_tax_patch(local_api, org):
    owner, org_id = org
    event = create_event(local_api, owner, org_id)
    tt = add_ticket_type(local_api, owner, org_id, event["id"])
    epath = f"/api/orgs/{org_id}/events/{event['id']}"
    reply = local_api.send(Request("PATCH", epath, {"tax_rate_bps": 500}, owner.auth))
    assert reply.status == 200 and reply.json()["event"]["tax_rate_bps"] == 500
    assert reply.json()["event"]["title"] == event["title"]
    reply = local_api.send(Request("PATCH", epath, {"title": "Renamed"}, owner.auth))
    assert reply.json()["event"]["tax_rate_bps"] == 500  # unchanged when not sent
    tpath = f"{tt_path(org_id, event['id'])}/{tt['id']}"
    reply = local_api.send(Request("PATCH", tpath, {"fee_cents": 99}, owner.auth))
    assert reply.status == 200 and reply.json()["ticket_type"]["fee_cents"] == 99
    assert reply.json()["ticket_type"]["price_cents"] == tt["price_cents"]
    for bad in (None, 2501, -1):
        assert_error(local_api.send(Request("PATCH", epath, {"tax_rate_bps": bad}, owner.auth)),
                     400, "validation_error")
    for bad in (None, 100_000_001, -1):
        assert_error(local_api.send(Request("PATCH", tpath, {"fee_cents": bad}, owner.auth)),
                     400, "validation_error")


def test_fee_and_tax_patch_on_cancelled_event_is_409(local_api, org, db_sql):
    owner, org_id = org
    event = create_event(local_api, owner, org_id)
    tt = add_ticket_type(local_api, owner, org_id, event["id"])
    db_sql(f"UPDATE events SET status = 'cancelled' WHERE id = '{checked_id(event['id'])}'")
    epath = f"/api/orgs/{org_id}/events/{event['id']}"
    assert_error(local_api.send(Request("PATCH", epath, {"tax_rate_bps": 1}, owner.auth)),
                 409, "event_cancelled")
    assert_error(local_api.send(Request("PATCH", f"{tt_path(org_id, event['id'])}/{tt['id']}",
                                        {"fee_cents": 1}, owner.auth)), 409, "event_cancelled")
    # 400 still comes first.
    assert_error(local_api.send(Request("PATCH", epath, {"tax_rate_bps": 9999}, owner.auth)),
                 400, "validation_error")


# --- seated ticket types --------------------------------------------------------------------


def test_seated_create_quantity_and_remaining(local_api, org):
    owner, org_id = org
    event = create_event(local_api, owner, org_id)
    tt = seated_type(local_api, owner, org_id, event["id"], ["A1", "A2", "BAL-3"])
    assert tt["seated"] is True
    assert tt["quantity"] == tt["remaining"] == 3


@pytest.mark.parametrize("body", [
    {"name": "X", "price_cents": 1},  # neither
    {"name": "X", "price_cents": 1, "quantity": 2, "seats": ["A1", "A2"]},  # both
    {"name": "X", "price_cents": 1, "quantity": None, "seats": ["A1"]},  # explicit null counts as sent
    {"name": "X", "price_cents": 1, "seats": None},
    {"name": "X", "price_cents": 1, "seats": []},
    {"name": "X", "price_cents": 1, "seats": ["A1", "a1"]},  # unique ignoring case
    {"name": "X", "price_cents": 1, "seats": ["A1", "A1"]},
    {"name": "X", "price_cents": 1, "seats": [""]},
    {"name": "X", "price_cents": 1, "seats": ["ABCDEFGHIJK"]},  # 11 characters
    {"name": "X", "price_cents": 1, "seats": ["A 1"]},
    {"name": "X", "price_cents": 1, "seats": ["A_1"]},
    # ["Ä1"] was here: Unicode letters are accepted since Arjun's decision of 2026-12-05
    # (DECISIONS.md; tests/test_addendum_b_unicode_and_offsets.py).
    {"name": "X", "price_cents": 1, "seats": ["A1\n"]},
    {"name": "X", "price_cents": 1, "seats": [1]},
    {"name": "X", "price_cents": 1, "seats": "A1"},
    {"name": "X", "price_cents": 1, "seats": [f"S{i}" for i in range(5001)]},
])
def test_seated_create_invalid_is_400(local_api, org, body):
    owner, org_id = org
    event = create_event(local_api, owner, org_id)
    assert_error(post_tt(local_api, owner, org_id, event["id"], body), 400, "validation_error")
    detail = local_api.send(Request("GET", f"/api/orgs/{org_id}/events/{event['id']}",
                                    headers=owner.auth)).json()
    assert detail["ticket_types"] == []  # nothing was created


def test_seated_create_largest_list_keeps_order(local_api, org):
    owner, org_id = org
    event = create_event(local_api, owner, org_id)
    # 5,000 labels, deliberately not in sorted order, 1 to 10 characters.
    labels = [f"R{(i * 7919) % 5000}-{i % 10}"[:10] for i in range(5000)]
    assert len({lab.lower() for lab in labels}) == 5000
    tt = seated_type(local_api, owner, org_id, event["id"], labels)
    assert tt["quantity"] == tt["remaining"] == 5000
    assert publish(local_api, owner, org_id, event["id"]).status == 200
    items, pages = walk(local_api, seat_map_path(event["id"], tt["id"]), {}, limit=100)
    assert pages == 50
    assert [s["label"] for s in items] == labels
    assert {s["status"] for s in items} == {"available"}


def test_seated_patch_rules(local_api, org):
    owner, org_id = org
    event = create_event(local_api, owner, org_id)
    tt = seated_type(local_api, owner, org_id, event["id"], ["A1", "A2"])
    path = f"{tt_path(org_id, event['id'])}/{tt['id']}"
    for body in ({"quantity": 2}, {"quantity": 5}, {"seats": ["A1"]}, {"seats": ["A1", "A2"]},
                 {"name": "Ok", "quantity": 2}):
        assert_error(local_api.send(Request("PATCH", path, body, owner.auth)), 400, "validation_error")
    reply = local_api.send(Request("PATCH", path, {"name": "Floor 2", "fee_cents": 10, "price_cents": 1},
                                   owner.auth))
    assert reply.status == 200
    got = reply.json()["ticket_type"]
    assert (got["name"], got["fee_cents"], got["quantity"], got["seated"]) == ("Floor 2", 10, 2, True)
    # `seats` on an unseated type is an unknown field there: 400.
    plain = add_ticket_type(local_api, owner, org_id, event["id"])
    assert_error(local_api.send(Request("PATCH", f"{tt_path(org_id, event['id'])}/{plain['id']}",
                                        {"seats": ["A1"]}, owner.auth)), 400, "validation_error")


def test_seated_patch_quantity_400_before_cancelled_409(local_api, org, db_sql):
    owner, org_id = org
    event = create_event(local_api, owner, org_id)
    tt = seated_type(local_api, owner, org_id, event["id"], ["A1"])
    db_sql(f"UPDATE events SET status = 'cancelled' WHERE id = '{checked_id(event['id'])}'")
    path = f"{tt_path(org_id, event['id'])}/{tt['id']}"
    assert_error(local_api.send(Request("PATCH", path, {"quantity": 1}, owner.auth)), 400, "validation_error")
    assert_error(local_api.send(Request("PATCH", path, {"name": "X"}, owner.auth)), 409, "event_cancelled")


def test_seated_create_scoped_to_team(local_api, org):
    owner, org_id = org
    team = create_team(owner, org_id, "Music")
    other = create_team(owner, org_id, "Sports")
    member = register(local_api)
    join_org(local_api, owner, org_id, member)
    add_team_member(owner, org_id, team["id"], member.id, "member")
    covered = create_event_in_team(owner, org_id, team["id"])
    hidden = create_event_in_team(owner, org_id, other["id"])
    body = {"name": "Floor", "price_cents": 1, "seats": ["A1"]}
    assert post_tt(local_api, member, org_id, covered["id"], body).status == 201
    assert_error(post_tt(local_api, member, org_id, hidden["id"], body), 404, "not_found")
    # Not covered is 404 even with an invalid body (404 before 400).
    assert_error(post_tt(local_api, member, org_id, hidden["id"], {"seats": []}), 404, "not_found")


# --- seat map -------------------------------------------------------------------------------


def published_seated(api, owner, org_id, labels):
    event = create_event(api, owner, org_id)
    tt = seated_type(api, owner, org_id, event["id"], labels)
    assert publish(api, owner, org_id, event["id"]).status == 200
    return event, tt


def test_seat_map_lists_labels_as_created(local_api, org):
    owner, org_id = org
    event, tt = published_seated(local_api, owner, org_id, ["b2", "A1", "BAL-3"])
    reply = local_api.send(Request("GET", seat_map_path(event["id"], tt["id"])))
    assert reply.status == 200
    assert reply.json() == {"items": [{"label": "b2", "status": "available"},
                                      {"label": "A1", "status": "available"},
                                      {"label": "BAL-3", "status": "available"}],
                            "next_cursor": None}
    # Any Authorization header is ignored (a public route).
    other = register(local_api)
    assert local_api.send(Request("GET", seat_map_path(event["id"], tt["id"]),
                                  headers=other.auth)).json()["items"][0]["label"] == "b2"


def test_seat_map_unseated_type_is_empty(local_api, org):
    owner, org_id = org
    event = create_event(local_api, owner, org_id)
    tt = add_ticket_type(local_api, owner, org_id, event["id"])
    assert publish(local_api, owner, org_id, event["id"]).status == 200
    reply = local_api.send(Request("GET", seat_map_path(event["id"], tt["id"])))
    assert reply.status == 200 and reply.json() == {"items": [], "next_cursor": None}


def test_seat_map_not_found_cases(local_api, org, db_sql):
    owner, org_id = org
    event, tt = published_seated(local_api, owner, org_id, ["A1"])
    other_event, other_tt = published_seated(local_api, owner, org_id, ["A1"])
    draft = create_event(local_api, owner, org_id)
    draft_tt = seated_type(local_api, owner, org_id, draft["id"], ["A1"])
    for path in (
        seat_map_path(MISSING, tt["id"]),
        seat_map_path(event["id"], MISSING),
        seat_map_path(event["id"], other_tt["id"]),  # another event's type
        seat_map_path(draft["id"], draft_tt["id"]),  # unpublished
        seat_map_path("not-an-id", tt["id"]),
        seat_map_path(event["id"], "not-an-id"),
    ):
        assert_error(local_api.send(Request("GET", path)), 404, "not_found")
    # 404 wins over a bad pagination parameter.
    assert_error(local_api.send(Request("GET", seat_map_path(MISSING, tt["id"]) + "?limit=0")),
                 404, "not_found")
    assert_error(local_api.send(Request("GET", seat_map_path(event["id"], tt["id"]) + "?limit=0")),
                 400, "validation_error")
    # Cancelled: same visibility as the public event detail (404).
    db_sql(f"UPDATE events SET status = 'cancelled' WHERE id = '{checked_id(other_event['id'])}'")
    assert local_api.send(Request("GET", f"/api/events/{other_event['id']}")).status == 404
    assert_error(local_api.send(Request("GET", seat_map_path(other_event["id"], other_tt["id"]))),
                 404, "not_found")


def test_seat_map_pagination_and_cursor_scope(local_api, org):
    owner, org_id = org
    labels = [f"S{i}" for i in range(7)]
    event, tt = published_seated(local_api, owner, org_id, labels)
    _, other_tt = published_seated(local_api, owner, org_id, labels)
    items, pages = walk(local_api, seat_map_path(event["id"], tt["id"]), {}, limit=3)
    assert pages == 3 and [s["label"] for s in items] == labels
    first = local_api.send(Request("GET", seat_map_path(event["id"], tt["id"]) + "?limit=3")).json()
    assert first["next_cursor"]
    # A cursor of one seat map is not valid for another.
    reply = local_api.send(Request("GET", seat_map_path(event["id"], other_tt["id"])
                                   + f"?cursor={first['next_cursor']}"))
    assert reply.status in (400, 404)


def _order_seats(api, buyer, event_id: str, tt_id: str, labels: list[str]) -> dict:
    headers = {**buyer.auth, "Idempotency-Key": uuid.uuid4().hex}
    reply = api.send(Request("POST", f"/api/events/{event_id}/orders",
                             {"items": [{"ticket_type_id": tt_id, "seats": labels}]}, headers))
    assert reply.status == 201
    return reply.json()["order"]


def test_seat_map_shows_held_and_sold_from_real_checkout(local_api, org):
    owner, org_id = org
    event = create_event(local_api, owner, org_id)
    paid_tt = seated_type(local_api, owner, org_id, event["id"], ["A1", "A2", "A3"])
    free_tt = seated_type(local_api, owner, org_id, event["id"], ["F1", "F2"], price_cents=0)
    assert publish(local_api, owner, org_id, event["id"]).status == 200
    buyer = register(local_api)
    held = _order_seats(local_api, buyer, event["id"], paid_tt["id"], ["a2"])  # matched ignoring case
    assert held["status"] == "pending"
    sold = _order_seats(local_api, buyer, event["id"], free_tt["id"], ["F2"])  # total 0: paid at once
    assert sold["status"] == "paid"
    items = local_api.send(Request("GET", seat_map_path(event["id"], paid_tt["id"]))).json()["items"]
    assert items == [{"label": "A1", "status": "available"}, {"label": "A2", "status": "held"},
                     {"label": "A3", "status": "available"}]
    items = local_api.send(Request("GET", seat_map_path(event["id"], free_tt["id"]))).json()["items"]
    assert items == [{"label": "F1", "status": "available"}, {"label": "F2", "status": "sold"}]


def test_db_assisted_seat_map_frees_a_seat_held_by_an_overdue_order(local_api, org, db_sql):
    """The seat-map GET runs the expire_overdue_holds pre-step: a seat whose pending order is past
    expires_at reads `available` in that same response, and the type's counters agree."""
    owner, org_id = org
    event = create_event(local_api, owner, org_id)
    tt = seated_type(local_api, owner, org_id, event["id"], ["A1", "A2"])
    assert publish(local_api, owner, org_id, event["id"]).status == 200
    buyer = register(local_api)
    order = _order_seats(local_api, buyer, event["id"], tt["id"], ["A1"])
    path = seat_map_path(event["id"], tt["id"])
    assert local_api.send(Request("GET", path)).json()["items"][0] == {"label": "A1", "status": "held"}
    db_sql("UPDATE orders SET expires_at = now() - interval '1 second' "
           f"WHERE id = '{checked_id(order['id'])}'")
    items = local_api.send(Request("GET", path)).json()["items"]
    assert items == [{"label": "A1", "status": "available"}, {"label": "A2", "status": "available"}]
    public = local_api.send(Request("GET", f"/api/events/{event['id']}")).json()
    assert public["ticket_types"][0]["remaining"] == 2
    tt_id = checked_id(tt["id"])
    assert db_sql(f"SELECT held, sold FROM ticket_types WHERE id = '{tt_id}'") == "0|0"
    assert db_sql(f"SELECT count(*) FROM seats WHERE ticket_type_id = '{tt_id}' "
                  "AND (status <> 'available' OR order_id IS NOT NULL)") == "0"
    reply = local_api.send(Request("GET", f"/api/orders/{order['id']}", headers=buyer.auth))
    assert reply.json()["order"]["status"] == "expired"
