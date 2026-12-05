"""Addendum B promo codes, organizer routes (identity-events lane): create, list, PATCH.

`redemptions` is maintained by the orders lane; tests that need a non-zero count set it directly
(database-assisted, GATEHOUSE_PSQL)."""

from __future__ import annotations

import pytest

from tests.http_harness import Request
from tests.identity_events_support import (
    add_ticket_type,
    assert_error,
    checked_id,
    create_event,
    create_org,
    db_sql,  # noqa: F401  (fixture)
    register,
    send_many,
    walk,
)
from tests.team_fixtures import add_team_member, create_event_in_team, create_team
from tests.test_identity_events_teams import join_org

MISSING = "00000000-0000-4000-8000-000000000000"
PROMO_KEYS = {
    "id", "event_id", "code", "discount_type", "discount_value", "max_redemptions",
    "ticket_type_ids", "starts_at", "ends_at", "active", "redemptions", "created_at",
}


class Ctx:
    def __init__(self, api):
        self.owner = register(api)
        self.org = create_org(api, self.owner)["id"]
        self.event = create_event(api, self.owner, self.org)["id"]
        self.tt = add_ticket_type(api, self.owner, self.org, self.event)["id"]

    def path(self, event: str | None = None, promo: str | None = None) -> str:
        base = f"/api/orgs/{self.org}/events/{event or self.event}/promo-codes"
        return f"{base}/{promo}" if promo else base


@pytest.fixture
def ctx(local_api) -> Ctx:
    return Ctx(local_api)


def body(**overrides) -> dict:
    out = {"code": "spring-25", "discount_type": "percent", "discount_value": 25}
    out.update(overrides)
    return out


def create(api, ctx, user=None, event=None, **overrides):
    return api.send(Request("POST", ctx.path(event), body(**overrides), (user or ctx.owner).auth))


def created(api, ctx, **overrides) -> dict:
    reply = create(api, ctx, **overrides)
    assert reply.status == 201
    assert set(reply.json()) == {"promo_code"}
    return reply.json()["promo_code"]


def patch(api, ctx, promo_id, data, user=None):
    return api.send(Request("PATCH", ctx.path(promo=promo_id), data, (user or ctx.owner).auth))


def cancel(db_sql, event_id):
    db_sql(f"UPDATE events SET status = 'cancelled' WHERE id = '{checked_id(event_id)}'")


# --- create ---------------------------------------------------------------------------------


def test_create_shape_defaults_and_upper_case(local_api, ctx):
    promo = created(local_api, ctx)
    assert set(promo) == PROMO_KEYS
    checked_id(promo["id"])
    assert promo["event_id"] == ctx.event
    assert promo["code"] == "SPRING-25"
    assert (promo["discount_type"], promo["discount_value"]) == ("percent", 25)
    assert promo["max_redemptions"] is None and promo["ticket_type_ids"] == []
    assert promo["starts_at"] is None and promo["ends_at"] is None
    assert promo["active"] is True and promo["redemptions"] == 0


def test_create_all_fields(local_api, ctx):
    tt2 = add_ticket_type(local_api, ctx.owner, ctx.org, ctx.event, name="VIP")["id"]
    promo = created(local_api, ctx, code="Vip-Only", discount_type="amount", discount_value=2_147_483_647,
                    max_redemptions=10, ticket_type_ids=[tt2, ctx.tt, tt2],
                    starts_at="2027-01-01T10:00:00-05:00", ends_at="2027-02-01T00:00:00Z", active=False)
    assert promo["code"] == "VIP-ONLY"
    assert promo["discount_value"] == 2_147_483_647
    assert promo["max_redemptions"] == 10
    assert promo["ticket_type_ids"] == [tt2, ctx.tt]  # duplicates collapsed, order kept
    assert promo["starts_at"] == "2027-01-01T15:00:00Z" and promo["ends_at"] == "2027-02-01T00:00:00Z"
    assert promo["active"] is False
    # Empty list and null both mean every ticket type.
    assert created(local_api, ctx, code="EMPTY", ticket_type_ids=[])["ticket_type_ids"] == []
    assert created(local_api, ctx, code="NULLS", ticket_type_ids=None, max_redemptions=None,
                   starts_at=None, ends_at=None)["ticket_type_ids"] == []


def test_staff_can_create(local_api, ctx):
    member = register(local_api)
    join_org(local_api, ctx.owner, ctx.org, member)
    assert create(local_api, ctx, user=member).status == 201


@pytest.mark.parametrize("overrides", [
    {"code": "abc"}, {"code": "x" * 33}, {"code": "has space"}, {"code": "under_score"},
    # "ÄBCD" was here: Unicode letters are accepted since Arjun's decision of 2026-12-05
    # (DECISIONS.md; tests/test_addendum_b_unicode_and_offsets.py).
    {"code": 1234}, {"code": None},
    {"discount_type": "fixed"}, {"discount_type": None},
    {"discount_value": 0}, {"discount_value": 101}, {"discount_value": "10"}, {"discount_value": 10.0},
    {"discount_value": True},
    {"discount_type": "amount", "discount_value": 0},
    {"discount_type": "amount", "discount_value": 2_147_483_648},
    {"max_redemptions": 0}, {"max_redemptions": 2_147_483_648}, {"max_redemptions": "5"},
    {"starts_at": "2027-01-01T10:00:00"}, {"ends_at": "tomorrow"},
    {"starts_at": "2027-01-02T00:00:00Z", "ends_at": "2027-01-02T00:00:00Z"},
    {"starts_at": "2027-01-02T00:00:00Z", "ends_at": "2027-01-01T00:00:00Z"},
    {"ticket_type_ids": [MISSING]}, {"ticket_type_ids": ["not-an-id"]}, {"ticket_type_ids": "x"},
    {"ticket_type_ids": [1]},
    {"active": None}, {"active": "true"}, {"redemptions": 0}, {"id": MISSING}, {"extra": 1},
])
def test_create_invalid_is_400(local_api, ctx, overrides):
    assert_error(create(local_api, ctx, **overrides), 400, "validation_error")


def test_create_missing_required_is_400(local_api, ctx):
    for key in ("code", "discount_type", "discount_value"):
        data = body()
        del data[key]
        assert_error(local_api.send(Request("POST", ctx.path(), data, ctx.owner.auth)), 400, "validation_error")


def test_create_another_events_ticket_type_is_400(local_api, ctx):
    other = create_event(local_api, ctx.owner, ctx.org)["id"]
    foreign = add_ticket_type(local_api, ctx.owner, ctx.org, other)["id"]
    assert_error(create(local_api, ctx, ticket_type_ids=[ctx.tt, foreign]), 400, "validation_error")
    walked, _ = walk(local_api, ctx.path(), ctx.owner.auth)
    assert walked == []


def test_code_unique_per_event_ignoring_case(local_api, ctx):
    created(local_api, ctx, code="Spring-25")
    assert_error(create(local_api, ctx, code="SPRING-25"), 409, "promo_code_taken")
    assert_error(create(local_api, ctx, code="spring-25", discount_type="amount", discount_value=5),
                 409, "promo_code_taken")
    other = create_event(local_api, ctx.owner, ctx.org)["id"]
    assert create(local_api, ctx, event=other, code="spring-25").status == 201


def test_racing_creates_of_one_code_one_wins(local_api, ctx):
    requests = [Request("POST", ctx.path(), body(code=c), ctx.owner.auth)
                for c in ("Race-Code", "RACE-CODE", "race-code", "rAcE-cOdE")]
    replies = send_many(local_api, requests)
    statuses = sorted(r.status for r in replies)
    assert statuses == [201, 409, 409, 409]
    for r in replies:
        if r.status == 409:
            assert_error(r, 409, "promo_code_taken")
    walked, _ = walk(local_api, ctx.path(), ctx.owner.auth)
    assert [p["code"] for p in walked] == ["RACE-CODE"]


def test_create_precedence(local_api, ctx):
    stranger = register(local_api)
    assert local_api.send(Request("POST", ctx.path(), body())).status == 401
    assert_error(create(local_api, ctx, user=stranger), 404, "not_found")  # not a member
    assert_error(create(local_api, ctx, user=stranger, code="x"), 404, "not_found")  # 404 before 400
    assert_error(create(local_api, ctx, event=MISSING, code="x"), 404, "not_found")
    assert_error(create(local_api, ctx, event="not-an-id"), 404, "not_found")
    other_owner = register(local_api)
    other_org = create_org(local_api, other_owner)["id"]
    other_event = create_event(local_api, other_owner, other_org)["id"]
    assert_error(create(local_api, ctx, event=other_event), 404, "not_found")  # another org's event


def test_create_on_cancelled_event_is_409_after_400(local_api, ctx, db_sql):
    cancel(db_sql, ctx.event)
    assert_error(create(local_api, ctx), 409, "event_cancelled")
    assert_error(create(local_api, ctx, code="x"), 400, "validation_error")
    assert_error(create(local_api, ctx, ticket_type_ids=[MISSING]), 400, "validation_error")


# --- team scope -----------------------------------------------------------------------------


def test_team_scope_on_all_three_routes(local_api, ctx):
    team = create_team(ctx.owner, ctx.org, "Music")
    other = create_team(ctx.owner, ctx.org, "Sports")
    member = register(local_api)
    join_org(local_api, ctx.owner, ctx.org, member)
    add_team_member(ctx.owner, ctx.org, team["id"], member.id, "member")
    covered = create_event_in_team(ctx.owner, ctx.org, team["id"])["id"]
    hidden = create_event_in_team(ctx.owner, ctx.org, other["id"])["id"]
    promo_hidden = created(local_api, ctx, event=hidden)["id"]
    # Covered: everything works.
    reply = create(local_api, ctx, user=member, event=covered)
    assert reply.status == 201
    pid = reply.json()["promo_code"]["id"]
    assert local_api.send(Request("GET", ctx.path(covered), headers=member.auth)).status == 200
    assert local_api.send(Request("PATCH", ctx.path(covered, pid), {"active": False}, member.auth)).status == 200
    # Not covered: 404 like an unknown event, even with an invalid body.
    assert_error(create(local_api, ctx, user=member, event=hidden), 404, "not_found")
    assert_error(create(local_api, ctx, user=member, event=hidden, code="x"), 404, "not_found")
    assert_error(local_api.send(Request("GET", ctx.path(hidden), headers=member.auth)), 404, "not_found")
    assert_error(local_api.send(Request("PATCH", ctx.path(hidden, promo_hidden), {"active": False},
                                        member.auth)), 404, "not_found")
    assert_error(local_api.send(Request("PATCH", ctx.path(hidden, promo_hidden), {"code": "x"},
                                        member.auth)), 404, "not_found")
    # An event with no team is covered by every staff member (Addendum A).
    assert create(local_api, ctx, user=member).status == 201


# --- list -----------------------------------------------------------------------------------


def test_list_creation_order_and_pagination(local_api, ctx):
    codes = [f"CODE-{i:02d}" for i in range(7)]
    ids = [created(local_api, ctx, code=c)["id"] for c in codes]
    other = create_event(local_api, ctx.owner, ctx.org)["id"]
    created(local_api, ctx, event=other, code="ELSEWHERE")
    items, pages = walk(local_api, ctx.path(), ctx.owner.auth, limit=3)
    assert pages == 3
    assert [p["id"] for p in items] == ids and [p["code"] for p in items] == codes
    assert all(set(p) == PROMO_KEYS for p in items)
    # A cursor of this list is not valid for another event's list.
    first = local_api.send(Request("GET", ctx.path() + "?limit=3", headers=ctx.owner.auth)).json()
    assert_error(local_api.send(Request("GET", ctx.path(other) + f"?cursor={first['next_cursor']}",
                                        headers=ctx.owner.auth)), 400, "validation_error")
    assert_error(local_api.send(Request("GET", ctx.path() + "?limit=0", headers=ctx.owner.auth)),
                 400, "validation_error")


def test_list_precedence_and_cancelled(local_api, ctx, db_sql):
    stranger = register(local_api)
    assert local_api.send(Request("GET", ctx.path())).status == 401
    assert_error(local_api.send(Request("GET", ctx.path(), headers=stranger.auth)), 404, "not_found")
    assert_error(local_api.send(Request("GET", ctx.path(MISSING) + "?limit=0", headers=ctx.owner.auth)),
                 404, "not_found")
    created(local_api, ctx)
    cancel(db_sql, ctx.event)
    items, _ = walk(local_api, ctx.path(), ctx.owner.auth)
    assert [p["code"] for p in items] == ["SPRING-25"]


# --- PATCH ----------------------------------------------------------------------------------


def test_patch_each_field_and_nulls(local_api, ctx):
    promo = created(local_api, ctx, max_redemptions=5, starts_at="2027-01-01T00:00:00Z",
                    ends_at="2027-03-01T00:00:00Z")
    reply = patch(local_api, ctx, promo["id"], {"max_redemptions": 9})
    assert reply.status == 200 and reply.json()["promo_code"]["max_redemptions"] == 9
    reply = patch(local_api, ctx, promo["id"], {"ends_at": "2027-04-01T12:00:00+02:00"})
    assert reply.json()["promo_code"]["ends_at"] == "2027-04-01T10:00:00Z"
    reply = patch(local_api, ctx, promo["id"], {"active": False})
    got = reply.json()["promo_code"]
    assert got["active"] is False and got["max_redemptions"] == 9  # unsent fields kept
    reply = patch(local_api, ctx, promo["id"], {"max_redemptions": None, "ends_at": None})
    got = reply.json()["promo_code"]
    assert got["max_redemptions"] is None and got["ends_at"] is None
    assert got["code"] == "SPRING-25" and got["starts_at"] == "2027-01-01T00:00:00Z"
    reply = patch(local_api, ctx, promo["id"], {})
    assert reply.status == 200 and reply.json()["promo_code"] == got  # empty PATCH: no-op


@pytest.mark.parametrize("data", [
    {"code": "SPRING-25"}, {"discount_value": 25}, {"discount_type": "percent"}, {"starts_at": None},
    {"ticket_type_ids": []}, {"redemptions": 0}, {"active": None}, {"active": 1},
    {"max_redemptions": 0}, {"max_redemptions": 2_147_483_648}, {"ends_at": "soon"},
    {"ends_at": "2027-01-01T00:00:00Z"},  # not after the stored starts_at
    {"ends_at": "2026-12-31T00:00:00Z"},
])
def test_patch_invalid_is_400(local_api, ctx, data):
    promo = created(local_api, ctx, starts_at="2027-01-01T00:00:00Z")
    assert_error(patch(local_api, ctx, promo["id"], data), 400, "validation_error")
    walked, _ = walk(local_api, ctx.path(), ctx.owner.auth)
    assert walked == [promo]


def test_patch_not_found_cases(local_api, ctx):
    promo = created(local_api, ctx)
    other = create_event(local_api, ctx.owner, ctx.org)["id"]
    foreign = created(local_api, ctx, event=other)["id"]
    stranger = register(local_api)
    assert local_api.send(Request("PATCH", ctx.path(promo=promo["id"]), {"active": False})).status == 401
    assert_error(patch(local_api, ctx, promo["id"], {"active": False}, user=stranger), 404, "not_found")
    for pid in (MISSING, "not-an-id", foreign):  # another event's code is 404 here
        assert_error(patch(local_api, ctx, pid, {"active": False}), 404, "not_found")
        assert_error(patch(local_api, ctx, pid, {"code": "x"}), 404, "not_found")  # 404 before 400
    assert_error(local_api.send(Request("PATCH", ctx.path(MISSING, promo["id"]), {"active": False},
                                        ctx.owner.auth)), 404, "not_found")


def test_patch_on_cancelled_event_is_409_after_400(local_api, ctx, db_sql):
    promo = created(local_api, ctx)
    cancel(db_sql, ctx.event)
    assert_error(patch(local_api, ctx, promo["id"], {"active": False}), 409, "event_cancelled")
    assert_error(patch(local_api, ctx, promo["id"], {"code": "X"}), 400, "validation_error")


def test_db_assisted_max_redemptions_below_used(local_api, ctx, db_sql):
    promo = created(local_api, ctx)
    db_sql(f"UPDATE promo_codes SET redemptions = 3 WHERE id = '{checked_id(promo['id'])}'")
    assert_error(patch(local_api, ctx, promo["id"], {"max_redemptions": 2}), 409, "max_redemptions_below_used")
    assert_error(patch(local_api, ctx, promo["id"], {"max_redemptions": 1, "active": False}),
                 409, "max_redemptions_below_used")
    walked, _ = walk(local_api, ctx.path(), ctx.owner.auth)
    assert (walked[0]["max_redemptions"], walked[0]["active"], walked[0]["redemptions"]) == (None, True, 3)
    reply = patch(local_api, ctx, promo["id"], {"max_redemptions": 3})  # equal is fine
    assert reply.status == 200
    got = reply.json()["promo_code"]
    assert (got["max_redemptions"], got["redemptions"]) == (3, 3)
    # Changing only another field never trips the rule; the count is never written here.
    assert patch(local_api, ctx, promo["id"], {"active": False}).json()["promo_code"]["redemptions"] == 3


def test_db_assisted_patch_waits_on_the_promo_row_lock(local_api, ctx, db_sql):
    """Lock order membership -> event FOR SHARE -> promo row FOR NO KEY UPDATE: a PATCH waits
    while checkout (here: psql) holds the promo row, and is decided after it lets go."""
    from concurrent.futures import ThreadPoolExecutor

    from tests.test_identity_events_teams_f2 import Holder, patient

    promo = created(local_api, ctx)
    pid = checked_id(promo["id"])
    api = patient()
    holder = Holder(db_sql, f"SELECT 1 FROM promo_codes WHERE id = '{pid}' FOR NO KEY UPDATE")
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(api.send, Request("PATCH", ctx.path(promo=pid), {"max_redemptions": 4},
                                                ctx.owner.auth))
            holder.wait_blocked(1)
            holder.release()
            reply = fut.result()
    finally:
        holder.release()
    assert reply.status == 200 and reply.json()["promo_code"]["max_redemptions"] == 4


def test_many_unknown_ticket_type_ids_answer_400_promptly(local_api, ctx):
    """5,000 distinct well-formed ids (none of this event): 400, without a worker stall."""
    import time
    import uuid

    ids = [str(uuid.uuid4()) for _ in range(5000)] + [ctx.tt]
    started = time.monotonic()
    reply = create(local_api, ctx, ticket_type_ids=ids)
    assert_error(reply, 400, "validation_error")
    assert time.monotonic() - started < 5  # the harness timeout; the bound asserted is "no stall"
    walked, _ = walk(local_api, ctx.path(), ctx.owner.auth)
    assert walked == []
