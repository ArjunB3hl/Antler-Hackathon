"""Addendum B spec-gap audit (identity-events lane): sentences of sections 1-3 that had no test.

Gap ids refer to the gap list sent to Fable (items 1-8)."""

from __future__ import annotations

import uuid

from tests.http_harness import Request
from tests.identity_events_support import (
    add_ticket_type,
    assert_error,
    create_event,
    create_org,
    publish,
    register,
    walk,
)
from tests.team_fixtures import add_team_member, create_event_in_team, create_team
from tests.test_identity_events_b_promo import PROMO_KEYS, Ctx, body, create, created, patch
from tests.test_identity_events_teams import join_org


def _promo_order(api, buyer, event_id: str, tt_id: str, code: str):
    headers = {**buyer.auth, "Idempotency-Key": uuid.uuid4().hex}
    return api.send(Request("POST", f"/api/events/{event_id}/orders",
                            {"items": [{"ticket_type_id": tt_id, "quantity": 1}], "promo_code": code},
                            headers))


# --- gaps 1 and 2: real redemptions -----------------------------------------------------------


def test_max_redemptions_below_real_redemptions_is_409_and_count_is_shown(local_api):
    ctx = Ctx(local_api)
    assert publish(local_api, ctx.owner, ctx.org, ctx.event).status == 200
    promo = created(local_api, ctx, code="Two-Users")
    for _ in range(2):
        reply = _promo_order(local_api, register(local_api), ctx.event, ctx.tt, "two-users")
        assert reply.status == 201
    items, _ = walk(local_api, ctx.path(), ctx.owner.auth)
    assert [(p["id"], p["redemptions"]) for p in items] == [(promo["id"], 2)]
    assert_error(patch(local_api, ctx, promo["id"], {"max_redemptions": 1}), 409, "max_redemptions_below_used")
    items, _ = walk(local_api, ctx.path(), ctx.owner.auth)
    assert (items[0]["max_redemptions"], items[0]["redemptions"]) == (None, 2)  # nothing written
    reply = patch(local_api, ctx, promo["id"], {"max_redemptions": 2})
    assert reply.status == 200
    assert (reply.json()["promo_code"]["max_redemptions"], reply.json()["promo_code"]["redemptions"]) == (2, 2)
    # Now exhausted: a third buyer gets 409 promo_code_exhausted (the cap holds).
    assert_error(_promo_order(local_api, register(local_api), ctx.event, ctx.tt, "TWO-USERS"),
                 409, "promo_code_exhausted")


# --- gap 3: no delete -------------------------------------------------------------------------


def test_promo_codes_cannot_be_deleted(local_api):
    ctx = Ctx(local_api)
    promo = created(local_api, ctx)
    reply = local_api.send(Request("DELETE", ctx.path(promo=promo["id"]), headers=ctx.owner.auth))
    assert_error(reply, 404, "not_found")
    items, _ = walk(local_api, ctx.path(), ctx.owner.auth)
    assert items == [promo]


# --- gap 4: accepted boundaries ---------------------------------------------------------------


def test_accepted_boundaries(local_api):
    ctx = Ctx(local_api)
    for code, dtype, value in (("PCT-1", "percent", 1), ("PCT-100", "percent", 100), ("AMT-1", "amount", 1)):
        promo = created(local_api, ctx, code=code, discount_type=dtype, discount_value=value, max_redemptions=1)
        assert (promo["discount_type"], promo["discount_value"], promo["max_redemptions"]) == (dtype, value, 1)
    assert created(local_api, ctx, code="A" * 32)["code"] == "A" * 32
    assert created(local_api, ctx, code="a-1b")["code"] == "A-1B"
    only_end = created(local_api, ctx, code="ONLY-END", ends_at="2027-01-01T00:00:00Z")
    assert (only_end["starts_at"], only_end["ends_at"]) == (None, "2027-01-01T00:00:00Z")
    only_start = created(local_api, ctx, code="ONLY-START", starts_at="2027-01-01T00:00:00Z")
    assert (only_start["starts_at"], only_start["ends_at"]) == ("2027-01-01T00:00:00Z", None)
    promo = created(local_api, ctx, code="PATCH-MAX")
    assert patch(local_api, ctx, promo["id"], {"max_redemptions": 1}).json()["promo_code"]["max_redemptions"] == 1


# --- gap 5: tax_rate_bps and fee_cents on every event / ticket-type response -------------------


def test_tax_rate_and_fee_on_every_event_list(local_api):
    owner = register(local_api)
    org = create_org(local_api, owner)
    event = create_event(local_api, owner, org["id"], tax_rate_bps=825)
    add_ticket_type(local_api, owner, org["id"], event["id"], fee_cents=150)
    assert publish(local_api, owner, org["id"], event["id"]).status == 200
    org_items, _ = walk(local_api, f"/api/orgs/{org['id']}/events", owner.auth)
    public_items, _ = walk(local_api, f"/api/events?org={org['slug']}", {})
    for items in (org_items, public_items):
        assert [(e["id"], e["tax_rate_bps"]) for e in items] == [(event["id"], 825)]
    detail = local_api.send(Request("GET", f"/api/orgs/{org['id']}/events/{event['id']}",
                                    headers=owner.auth)).json()
    assert detail["ticket_types"][0]["fee_cents"] == 150 and detail["ticket_types"][0]["seated"] is False


# --- gap 6: pagination defaults and clamp on the new lists -------------------------------------


def test_seat_map_page_default_50_and_clamp_100(local_api):
    owner = register(local_api)
    org = create_org(local_api, owner)["id"]
    event = create_event(local_api, owner, org)
    labels = [f"S{i}" for i in range(120)]
    reply = local_api.send(Request("POST", f"/api/orgs/{org}/events/{event['id']}/ticket-types",
                                   {"name": "Floor", "price_cents": 100, "seats": labels}, owner.auth))
    assert reply.status == 201
    tt = reply.json()["ticket_type"]["id"]
    assert publish(local_api, owner, org, event["id"]).status == 200
    path = f"/api/events/{event['id']}/ticket-types/{tt}/seats"
    page = local_api.send(Request("GET", path)).json()
    assert [s["label"] for s in page["items"]] == labels[:50] and page["next_cursor"]
    page = local_api.send(Request("GET", path + "?limit=500")).json()
    assert [s["label"] for s in page["items"]] == labels[:100] and page["next_cursor"]
    rest = local_api.send(Request("GET", path + f"?limit=100&cursor={page['next_cursor']}")).json()
    assert [s["label"] for s in rest["items"]] == labels[100:] and rest["next_cursor"] is None


def test_promo_list_page_default_50(local_api):
    ctx = Ctx(local_api)
    ids = [created(local_api, ctx, code=f"CODE-{i:03d}")["id"] for i in range(51)]
    page = local_api.send(Request("GET", ctx.path(), headers=ctx.owner.auth)).json()
    assert [p["id"] for p in page["items"]] == ids[:50] and page["next_cursor"]
    assert all(set(p) == PROMO_KEYS for p in page["items"])
    rest = local_api.send(Request("GET", ctx.path() + f"?cursor={page['next_cursor']}&limit=101",
                                  headers=ctx.owner.auth)).json()
    assert [p["id"] for p in rest["items"]] == ids[50:] and rest["next_cursor"] is None


# --- gap 7: cross-org on GET and PATCH --------------------------------------------------------


def test_cross_org_list_and_patch_are_404(local_api):
    mine = Ctx(local_api)
    theirs = Ctx(local_api)
    their_promo = created(local_api, theirs)["id"]
    my_promo = created(local_api, mine)["id"]
    # Their event under my org path, with my (owner) credentials.
    under_mine = f"/api/orgs/{mine.org}/events/{theirs.event}/promo-codes"
    assert_error(local_api.send(Request("GET", under_mine, headers=mine.owner.auth)), 404, "not_found")
    assert_error(local_api.send(Request("PATCH", f"{under_mine}/{their_promo}", {"active": False},
                                        mine.owner.auth)), 404, "not_found")
    # My promo id under my event but their org path: not a member there.
    assert_error(local_api.send(Request("PATCH", f"/api/orgs/{theirs.org}/events/{mine.event}/promo-codes/"
                                        f"{my_promo}", {"active": False}, mine.owner.auth)), 404, "not_found")
    # Their promo id under my own event.
    assert_error(patch(local_api, mine, their_promo, {"active": False}), 404, "not_found")
    items, _ = walk(local_api, theirs.path(), theirs.owner.auth)
    assert [p["active"] for p in items] == [True]


# --- gap 8: team rules for leads and staff in no team -----------------------------------------


def test_team_rules_lead_of_parent_and_staff_in_no_team(local_api):
    ctx = Ctx(local_api)
    parent = create_team(ctx.owner, ctx.org, "Toronto")
    child = create_team(ctx.owner, ctx.org, "Music", parent["id"])
    other = create_team(ctx.owner, ctx.org, "Vancouver")
    lead = register(local_api)
    join_org(local_api, ctx.owner, ctx.org, lead)
    add_team_member(ctx.owner, ctx.org, parent["id"], lead.id, "lead")
    child_event = create_event_in_team(ctx.owner, ctx.org, child["id"])["id"]
    other_event = create_event_in_team(ctx.owner, ctx.org, other["id"])["id"]
    # A lead of the parent covers the child team's event on all three routes.
    reply = create(local_api, ctx, user=lead, event=child_event)
    assert reply.status == 201
    pid = reply.json()["promo_code"]["id"]
    assert local_api.send(Request("GET", ctx.path(child_event), headers=lead.auth)).status == 200
    assert local_api.send(Request("PATCH", ctx.path(child_event, pid), {"active": False}, lead.auth)).status == 200
    assert_error(create(local_api, ctx, user=lead, event=other_event), 404, "not_found")
    # Staff in no team cover every event, on all three routes.
    loose = register(local_api)
    join_org(local_api, ctx.owner, ctx.org, loose)
    for event in (child_event, other_event, ctx.event):
        reply = local_api.send(Request("POST", ctx.path(event), body(code=f"L-{event[:8]}"), loose.auth))
        assert reply.status == 201
        assert local_api.send(Request("GET", ctx.path(event), headers=loose.auth)).status == 200
        assert local_api.send(Request("PATCH", ctx.path(event, reply.json()["promo_code"]["id"]),
                                      {"active": False}, loose.auth)).status == 200
