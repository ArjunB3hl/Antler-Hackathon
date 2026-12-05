"""Addendum A (teams) for the refunds-waitlist routes: who may refund and cancel.

    APP_BASE_URL=http://127.0.0.1:18088 GATEHOUSE_COMPOSE='docker compose -p gatehouse-e-dev ...' \
        .venv/bin/python -m pytest -q tests/test_refunds_waitlist_teams.py

Tree: R (root) > C (child), and S (another root). The event E belongs to C; U has no team.
Refund: owner or a lead of the event (C's lead, R's lead); covered but not led -> 403; not
covered -> 404. Event cancel: owner only; covering staff 403, non-covering staff 404.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

import pytest

from tests.http_harness import Request
from tests.refunds_waitlist_support import (
    Shop, User, add_member, add_team_member, assert_error, checked, create_team, ledger, line,
    new_shop, paid_order, psql, refund, register, remove_team_member, require_app_base_url,
    team_event, webhook_events,
)

require_app_base_url()


@dataclass
class Org:
    shop: Shop
    r: str
    c: str
    s: str
    event: str
    tt: str
    unassigned: str
    unassigned_tt: str
    buyer: User


@pytest.fixture
def org(local_api) -> Org:
    shop = new_shop(local_api)
    r = create_team(local_api, shop, "R")
    c = create_team(local_api, shop, "C", r)
    s = create_team(local_api, shop, "S")
    event, tt = team_event(local_api, shop, c)
    unassigned, unassigned_tt = team_event(local_api, shop, None)
    return Org(shop, r, c, s, event, tt, unassigned, unassigned_tt, register(local_api))


def staff(local_api, o: Org, *memberships: tuple[str, str]) -> User:
    """A new org staff member with the given (team id, role) memberships."""
    user = register(local_api)
    add_member(local_api, o.shop.owner, o.shop.org_id, user, "staff")
    for team_id, role in memberships:
        add_team_member(local_api, o.shop, team_id, user, role)
    return user


def bought(local_api, o: Org, event: str | None = None, tt: str | None = None, qty: int = 2) -> dict:
    return paid_order(local_api, o.buyer, event or o.event, [line(tt or o.tt, qty)])


def tid(data, i: int = 0) -> list[str]:
    return [data["tickets"][i]["id"]]


def cancel(api, o: Org, user: User, event: str | None = None):
    return api.send(Request("POST", f"/api/orgs/{o.shop.org_id}/events/{event or o.event}/cancel",
                            headers=user.auth()))


# --- refunds ------------------------------------------------------------------------------------


def test_owner_refunds(local_api, org):
    data = bought(local_api, org)
    assert refund(local_api, org.shop, data["order"]["id"], tid(data)).status == 201


def test_staff_with_no_team_is_403(local_api, org):
    data = bought(local_api, org)
    u = staff(local_api, org)
    assert_error(refund(local_api, org.shop, data["order"]["id"], tid(data), user=u), 403, "forbidden")
    other = bought(local_api, org, org.unassigned, org.unassigned_tt)
    assert_error(refund(local_api, org.shop, other["order"]["id"], tid(other), user=u), 403, "forbidden")


def test_lead_of_the_events_team_and_of_an_ancestor_refund(local_api, org):
    data = bought(local_api, org)
    lead_c = staff(local_api, org, (org.c, "lead"))
    lead_r = staff(local_api, org, (org.r, "lead"))
    reply = refund(local_api, org.shop, data["order"]["id"], tid(data, 0), user=lead_c)
    assert reply.status == 201
    assert reply.json()["order"]["status"] == "partially_refunded"
    reply = refund(local_api, org.shop, data["order"]["id"], tid(data, 1), user=lead_r)
    assert reply.status == 201
    assert reply.json()["order"]["status"] == "refunded"


def test_lead_of_a_sibling_team_gets_the_unknown_order_404(local_api, org):
    data = bought(local_api, org)
    lead_s = staff(local_api, org, (org.s, "lead"))
    hidden = refund(local_api, org.shop, data["order"]["id"], tid(data), user=lead_s, key="same")
    unknown = refund(local_api, org.shop, str(uuid.uuid4()), tid(data), user=lead_s, key="same")
    assert_error(hidden, 404, "not_found")
    assert hidden.body == unknown.body


def test_lead_of_a_child_team_does_not_see_the_parents_event(local_api, org):
    """Access never flows up: a lead of C cannot refund an event of R."""
    event_r, tt_r = team_event(local_api, org.shop, org.r)
    data = bought(local_api, org, event_r, tt_r)
    lead_c = staff(local_api, org, (org.c, "lead"))
    assert_error(refund(local_api, org.shop, data["order"]["id"], tid(data), user=lead_c), 404, "not_found")


def test_member_of_the_events_team_is_403(local_api, org):
    data = bought(local_api, org)
    member = staff(local_api, org, (org.c, "member"))
    assert_error(refund(local_api, org.shop, data["order"]["id"], tid(data), user=member), 403, "forbidden")


def test_lead_with_an_unassigned_event_is_403(local_api, org):
    data = bought(local_api, org, org.unassigned, org.unassigned_tt)
    lead = staff(local_api, org, (org.c, "lead"))
    assert_error(refund(local_api, org.shop, data["order"]["id"], tid(data), user=lead), 403, "forbidden")


def test_precedence_hidden_404_beats_bad_body_and_key(local_api, org):
    data = bought(local_api, org)
    lead_s = staff(local_api, org, (org.s, "lead"))
    member_c = staff(local_api, org, (org.c, "member"))
    path = f"/api/orgs/{org.shop.org_id}/orders/{data['order']['id']}/refunds"
    assert_error(local_api.send(Request("POST", path, {"nope": 1}, lead_s.auth())), 404, "not_found")
    assert_error(local_api.send(Request("POST", path, {"nope": 1}, member_c.auth())), 403, "forbidden")


def test_db_assisted_replay_matrix_follows_the_current_lead_role(local_api, org):
    data = bought(local_api, org)
    x = staff(local_api, org, (org.c, "lead"))
    first = refund(local_api, org.shop, data["order"]["id"], tid(data), key="lead-key", user=x)
    assert first.status == 201
    again = refund(local_api, org.shop, data["order"]["id"], tid(data), key="lead-key", user=x)
    assert again.status == 201 and again.body == first.body

    # Loses the lead role but still covers the event: 403, no cached data.
    remove_team_member(local_api, org.shop, org.c, x)
    add_team_member(local_api, org.shop, org.c, x, "member")
    reply = refund(local_api, org.shop, data["order"]["id"], tid(data), key="lead-key", user=x)
    assert_error(reply, 403, "forbidden")
    assert data["order"]["id"].encode() not in reply.body

    # Leaves C but stays in S: the event is hidden, 404.
    add_team_member(local_api, org.shop, org.s, x, "member")
    remove_team_member(local_api, org.shop, org.c, x)
    reply = refund(local_api, org.shop, data["order"]["id"], tid(data), key="lead-key", user=x)
    assert_error(reply, 404, "not_found")
    assert data["order"]["id"].encode() not in reply.body

    # The owner makes them lead of C again: the original 201 is replayed, nothing new.
    add_team_member(local_api, org.shop, org.c, x, "lead")
    reply = refund(local_api, org.shop, data["order"]["id"], tid(data), key="lead-key", user=x)
    assert reply.status == 201 and reply.body == first.body
    assert ledger(org.shop.org_id)[1:] == (1000, 1)
    assert webhook_events(org.shop.org_id, "order.refunded") == 1
    view = local_api.send(Request("GET", f"/api/orders/{data['order']['id']}", headers=org.buyer.auth())).json()
    assert [t["status"] for t in view["tickets"]] == ["void", "valid"]


# --- event cancel --------------------------------------------------------------------------------


def test_event_cancel_is_owner_only_with_covering_403_and_hidden_404(local_api, org):
    member_c = staff(local_api, org, (org.c, "member"))
    lead_r = staff(local_api, org, (org.r, "lead"))
    lead_s = staff(local_api, org, (org.s, "lead"))
    no_team = staff(local_api, org)
    assert_error(cancel(local_api, org, member_c), 403, "forbidden")
    assert_error(cancel(local_api, org, lead_r), 403, "forbidden")
    assert_error(cancel(local_api, org, no_team), 403, "forbidden")
    hidden = cancel(local_api, org, lead_s)
    unknown = cancel(local_api, org, lead_s, str(uuid.uuid4()))
    assert_error(hidden, 404, "not_found")
    assert hidden.body == unknown.body
    # Unassigned events are covered by every staff member: 403.
    assert_error(cancel(local_api, org, lead_s, org.unassigned), 403, "forbidden")
    reply = cancel(local_api, org, org.shop.owner)
    assert reply.status == 200 and reply.json()["event"]["status"] == "cancelled"


# --- producers carry the ticketed event id ---------------------------------------------------------


def test_db_assisted_producers_pass_the_ticketing_event_id(local_api, org):
    stored = psql("SELECT count(*) FROM information_schema.columns "
                  "WHERE table_name = 'webhook_events' AND column_name = 'ticketing_event_id'")
    if stored == "0":
        pytest.skip("the webhooks area does not store ticketing_event_id yet "
                    "(tests/test_refunds_waitlist_producers_unit.py checks every call passes it)")
    event, tt = team_event(local_api, org.shop, org.c, quantity=1, price=500)
    data = bought(local_api, org, event, tt, qty=1)
    waiter = register(local_api)
    reply = local_api.send(Request("POST", f"/api/events/{event}/ticket-types/{tt}/waitlist", headers=waiter.auth()))
    assert reply.status == 201
    assert refund(local_api, org.shop, data["order"]["id"], tid(data)).status == 201  # promotes the waiter
    paid = bought(local_api, org, qty=1)
    assert paid["order"]["status"] == "paid"
    assert cancel(local_api, org, org.shop.owner).status == 200  # refunds `paid`, fires event.cancelled
    rows = psql(
        "SELECT type, ticketing_event_id FROM webhook_events "
        f"WHERE org_id = '{checked(org.shop.org_id)}' AND type IN "
        "('order.refunded', 'waitlist.promoted', 'event.cancelled') ORDER BY seq"
    ).splitlines()
    got = [tuple(r.split("|")) for r in rows]
    assert ("order.refunded", event) in got
    assert ("waitlist.promoted", event) in got
    assert ("order.refunded", org.event) in got
    assert ("event.cancelled", org.event) in got
    assert all(ev in (event, org.event) for _t, ev in got)
