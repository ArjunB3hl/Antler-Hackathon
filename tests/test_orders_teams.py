"""Addendum A (teams) on the order routes: org order list, order detail, pay and cancel by a
non-buyer, and the ledger for leads.

Tree used by every test (one org, built once per module through the public team routes):

    Toronto            event T  (400)
    ├── Music          event M  (200)
    │   └── Jazz       events J1 (700), J2 (500)
    └── Sports         event S  (1100)
    (no team)          event N  (300)

Each event has one paid order of the amount shown, bought by a plain buyer, plus one pending
order on J1 and one on S. Staff users are fresh per test, so membership changes never leak.

Run against a running stack (APP_BASE_URL is required; the module skips without it).
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass, field

import pytest

from tests.db_assist import require_app_base_url
from tests.http_harness import LocalAPI, Request
from tests.orders_assist import User, assert_error, line, order, register

require_app_base_url()

SUCCESS = "4242424242424242"


# --- fixtures through the public routes -------------------------------------------------------


def create_team(api, owner: User, org_id: str, name: str, parent: str | None = None) -> str:
    body = {"name": name} if parent is None else {"name": name, "parent_team_id": parent}
    reply = api.send(Request("POST", f"/api/orgs/{org_id}/teams", body, owner.auth()))
    assert reply.status == 201
    return reply.json()["team"]["id"]


def add_team_member(api, actor: User, org_id: str, team_id: str, user: User, role: str = "member") -> None:
    reply = api.send(Request("POST", f"/api/orgs/{org_id}/teams/{team_id}/members",
                             {"user_id": user.id, "role": role}, actor.auth()))
    assert reply.status == 201


def remove_team_member(api, actor: User, org_id: str, team_id: str, user: User) -> None:
    reply = api.send(Request("DELETE", f"/api/orgs/{org_id}/teams/{team_id}/members/{user.id}",
                             headers=actor.auth()))
    assert reply.status == 204


def add_staff(api, owner: User, org_id: str) -> User:
    staff = register(api)
    reply = api.send(Request("POST", f"/api/orgs/{org_id}/members",
                             {"email": staff.email, "role": "staff"}, owner.auth()))
    assert reply.status == 201
    return staff


def team_event(api, owner: User, org_id: str, team_id: str | None, price: int) -> tuple[str, str]:
    body = {"title": "Show", "timezone": "UTC", "starts_at_local": "2030-06-01T19:00",
            "ends_at_local": "2030-06-01T23:00", "team_id": team_id}
    reply = api.send(Request("POST", f"/api/orgs/{org_id}/events", body, owner.auth()))
    assert reply.status == 201
    event = reply.json()["event"]
    assert event["team_id"] == team_id
    reply = api.send(Request("POST", f"/api/orgs/{org_id}/events/{event['id']}/ticket-types",
                             {"name": "GA", "price_cents": price, "quantity": 50}, owner.auth()))
    assert reply.status == 201
    tt = reply.json()["ticket_type"]["id"]
    reply = api.send(Request("POST", f"/api/orgs/{org_id}/events/{event['id']}/publish", headers=owner.auth()))
    assert reply.status == 200
    return event["id"], tt


def buy_with_ticket(api, buyer: User, event_id: str, tt: str) -> tuple[str, str]:
    reply = order(api, buyer, event_id, [line(tt)])
    assert reply.status == 201
    order_id = reply.json()["order"]["id"]
    reply = api.send(Request("POST", f"/api/orders/{order_id}/pay", {"card_number": SUCCESS}, buyer.auth()))
    assert reply.status == 200
    return order_id, reply.json()["tickets"][0]["id"]


def buy(api, buyer: User, event_id: str, tt: str, pay_it: bool = True) -> str:
    reply = order(api, buyer, event_id, [line(tt)])
    assert reply.status == 201
    order_id = reply.json()["order"]["id"]
    if pay_it:
        reply = api.send(Request("POST", f"/api/orders/{order_id}/pay", {"card_number": SUCCESS}, buyer.auth()))
        assert reply.status == 200
    return order_id


PRICES = {"T": ("Toronto", 400), "M": ("Music", 200), "J1": ("Jazz", 700), "J2": ("Jazz", 500),
          "S": ("Sports", 1100), "N": (None, 300)}


@dataclass
class World:
    api: LocalAPI
    owner: User
    org_id: str
    teams: dict[str, str]
    events: dict[str, tuple[str, str]]              # name -> (event_id, tt)
    paid: dict[str, str] = field(default_factory=dict)      # event name -> paid order id
    pending: dict[str, str] = field(default_factory=dict)   # event name -> pending order id
    amounts: dict[str, int] = field(default_factory=dict)   # EVERY paid order id -> cents
    event_of: dict[str, str] = field(default_factory=dict)  # EVERY paid order id -> event name
    refunded: dict[str, int] = field(default_factory=dict)  # refunded order id -> cents

    def record(self, name: str, order_id: str) -> None:
        """A paid order of event `name` (tests that buy must record, the ledger counts it)."""
        self.amounts[order_id] = PRICES[name][1]
        self.event_of[order_id] = name

    def refund_one(self, name: str) -> str:
        """Owner refunds the only ticket of a fresh paid order of `name`; returns the order id."""
        buyer = register(self.api)
        order_id, ticket_id = buy_with_ticket(self.api, buyer, *self.events[name])
        self.record(name, order_id)
        reply = self.api.send(Request("POST", f"/api/orgs/{self.org_id}/orders/{order_id}/refunds",
                                      {"ticket_ids": [ticket_id]}, self.owner.auth(uuid.uuid4().hex)))
        assert reply.status == 201
        self.refunded[order_id] = PRICES[name][1]
        return order_id

    def paid_in(self, *names: str) -> set[str]:
        return {o for o, n in self.event_of.items() if n in names}


@pytest.fixture(scope="module")
def world() -> World:
    api = LocalAPI(os.environ["APP_BASE_URL"])
    owner = register(api)
    reply = api.send(Request("POST", "/api/orgs", {"name": "Teams", "slug": f"teams-{uuid.uuid4().hex[:16]}"},
                             owner.auth()))
    assert reply.status == 201
    org_id = reply.json()["org"]["id"]
    toronto = create_team(api, owner, org_id, "Toronto")
    music = create_team(api, owner, org_id, "Music", toronto)
    jazz = create_team(api, owner, org_id, "Jazz", music)
    sports = create_team(api, owner, org_id, "Sports", toronto)
    teams = {"Toronto": toronto, "Music": music, "Jazz": jazz, "Sports": sports}
    w = World(api, owner, org_id, teams, {})
    buyer = register(api)
    for name, (team, price) in PRICES.items():
        w.events[name] = team_event(api, owner, org_id, teams[team] if team else None, price)
        w.paid[name] = buy(api, buyer, *w.events[name])
        w.record(name, w.paid[name])
    for name in ("J1", "S"):
        w.pending[name] = buy(api, buyer, *w.events[name], pay_it=False)
    return w


# --- helpers --------------------------------------------------------------------------------


def get_order(api, user: User, order_id: str):
    return api.send(Request("GET", f"/api/orders/{order_id}", headers=user.auth()))


def org_order_ids(api, user: User, org_id: str, limit: int = 100) -> list[str]:
    ids, cursor = [], None
    while True:
        target = f"/api/orgs/{org_id}/orders?limit={limit}" + (f"&cursor={cursor}" if cursor else "")
        reply = api.send(Request("GET", target, headers=user.auth()))
        assert reply.status == 200
        body = reply.json()
        ids += [o["id"] for o in body["items"]]
        cursor = body["next_cursor"]
        if not cursor:
            return ids


def ledger_pages(api, user: User, org_id: str, limit: int = 1) -> list[dict]:
    pages, cursor = [], None
    while True:
        target = f"/api/orgs/{org_id}/ledger?limit={limit}" + (f"&cursor={cursor}" if cursor else "")
        reply = api.send(Request("GET", target, headers=user.auth()))
        assert reply.status == 200
        pages.append(reply.json())
        cursor = pages[-1]["next_cursor"]
        if not cursor:
            return pages


def visible(w: World, *names: str) -> set[str]:
    return {w.paid[n] for n in names} | {w.pending[n] for n in names if n in w.pending}


ALL = ("T", "M", "J1", "J2", "S", "N")


def unknown_order_error(api, user: User) -> dict:
    reply = get_order(api, user, str(uuid.uuid4()))
    assert reply.status == 404
    return reply.json()


# --- org order list and order detail -----------------------------------------------------------


def test_staff_in_no_team_sees_every_order_and_gets_403_on_the_ledger(world):
    staff = add_staff(world.api, world.owner, world.org_id)
    assert visible(world, *ALL) <= set(org_order_ids(world.api, staff, world.org_id))
    for name in ALL:
        assert get_order(world.api, staff, world.paid[name]).status == 200
    assert_error(world.api.send(Request("GET", f"/api/orgs/{world.org_id}/ledger", headers=staff.auth())),
                 403, "forbidden")


def test_sibling_team_member_gets_404_and_never_sees_the_order_in_the_list(world):
    staff = add_staff(world.api, world.owner, world.org_id)
    add_team_member(world.api, world.owner, world.org_id, world.teams["Sports"], staff)
    listed = set(org_order_ids(world.api, staff, world.org_id))
    # Sports and the unassigned event only: not the parent (Toronto), not siblings.
    assert visible(world, "S", "N") <= listed
    assert not listed & visible(world, "T", "M", "J1", "J2")
    unknown = unknown_order_error(world.api, staff)
    for name in ("T", "M", "J1", "J2"):
        reply = get_order(world.api, staff, world.paid[name])
        assert reply.status == 404 and reply.json() == unknown
    for name in ("S", "N"):
        assert get_order(world.api, staff, world.paid[name]).status == 200


def test_ancestor_team_member_covers_the_whole_subtree(world):
    staff = add_staff(world.api, world.owner, world.org_id)
    add_team_member(world.api, world.owner, world.org_id, world.teams["Music"], staff)
    listed = set(org_order_ids(world.api, staff, world.org_id))
    assert visible(world, "M", "J1", "J2", "N") <= listed
    assert not listed & visible(world, "T", "S")


def test_overlapping_memberships_list_each_order_once(world):
    staff = add_staff(world.api, world.owner, world.org_id)
    add_team_member(world.api, world.owner, world.org_id, world.teams["Music"], staff, "lead")
    add_team_member(world.api, world.owner, world.org_id, world.teams["Jazz"], staff, "member")
    for limit in (1, 100):
        ids = org_order_ids(world.api, staff, world.org_id, limit=limit)
        assert len(ids) == len(set(ids))
        assert visible(world, "M", "J1", "J2", "N") <= set(ids)


def test_pay_and_cancel_by_a_non_buyer_are_403_when_covered_and_404_when_not(world):
    staff = add_staff(world.api, world.owner, world.org_id)
    add_team_member(world.api, world.owner, world.org_id, world.teams["Sports"], staff)
    unknown = unknown_order_error(world.api, staff)
    covered, hidden = world.pending["S"], world.pending["J1"]
    for action, body in (("pay", {"card_number": SUCCESS}), ("cancel", None)):
        assert_error(world.api.send(Request("POST", f"/api/orders/{covered}/{action}", body, staff.auth())),
                     403, "forbidden")
        reply = world.api.send(Request("POST", f"/api/orders/{hidden}/{action}", body, staff.auth()))
        assert reply.status == 404 and reply.json() == unknown
    # Nothing changed for the buyer's pending orders.
    assert get_order(world.api, world.owner, covered).json()["order"]["status"] == "pending"
    assert get_order(world.api, world.owner, hidden).json()["order"]["status"] == "pending"


def test_scoped_staff_buyer_reads_their_own_hidden_order_but_not_in_the_org_list(world):
    staff = add_staff(world.api, world.owner, world.org_id)
    add_team_member(world.api, world.owner, world.org_id, world.teams["Sports"], staff)
    own = buy(world.api, staff, *world.events["J1"])
    world.record("J1", own)
    assert get_order(world.api, staff, own).status == 200
    mine = world.api.send(Request("GET", "/api/me/orders", headers=staff.auth()))
    assert mine.status == 200 and own in [o["id"] for o in mine.json()["items"]]
    tickets = world.api.send(Request("GET", "/api/me/tickets", headers=staff.auth()))
    assert tickets.status == 200 and any(t["order_id"] == own for t in tickets.json()["items"])
    assert own not in org_order_ids(world.api, staff, world.org_id)


def test_the_same_user_before_first_team_in_a_team_and_after_leaving_the_last(world):
    staff = add_staff(world.api, world.owner, world.org_id)
    jazz_order = world.paid["J1"]
    assert get_order(world.api, staff, jazz_order).status == 200
    assert jazz_order in org_order_ids(world.api, staff, world.org_id)

    add_team_member(world.api, world.owner, world.org_id, world.teams["Sports"], staff)
    assert_error(get_order(world.api, staff, jazz_order), 404, "not_found")
    assert jazz_order not in org_order_ids(world.api, staff, world.org_id)

    remove_team_member(world.api, world.owner, world.org_id, world.teams["Sports"], staff)
    assert get_order(world.api, staff, jazz_order).status == 200
    assert jazz_order in org_order_ids(world.api, staff, world.org_id)


def test_an_old_org_orders_cursor_is_re_filtered_after_a_membership_change(world):
    staff = add_staff(world.api, world.owner, world.org_id)
    reply = world.api.send(Request("GET", f"/api/orgs/{world.org_id}/orders?limit=1", headers=staff.auth()))
    assert reply.status == 200
    cursor = reply.json()["next_cursor"]
    assert cursor
    add_team_member(world.api, world.owner, world.org_id, world.teams["Sports"], staff)
    seen, target = [], f"/api/orgs/{world.org_id}/orders?limit=100&cursor={cursor}"
    reply = world.api.send(Request("GET", target, headers=staff.auth()))
    assert reply.status == 200
    seen = {o["id"] for o in reply.json()["items"]}
    assert not seen & visible(world, "T", "M", "J1", "J2")
    assert visible(world, "S", "N") <= seen


def test_an_owner_in_a_team_keeps_full_access(world):
    owner2 = register(world.api)
    reply = world.api.send(Request("POST", f"/api/orgs/{world.org_id}/members",
                                   {"email": owner2.email, "role": "owner"}, world.owner.auth()))
    assert reply.status == 201
    add_team_member(world.api, world.owner, world.org_id, world.teams["Sports"], owner2)
    assert visible(world, *ALL) <= set(org_order_ids(world.api, owner2, world.org_id))
    assert get_order(world.api, owner2, world.paid["J1"]).status == 200
    entries = [e for p in ledger_pages(world.api, owner2, world.org_id, limit=100) for e in p["items"]]
    assert {e["order_id"] for e in entries} >= set(world.paid.values())


# --- ledger -------------------------------------------------------------------------------------


def test_lead_ledger_pages_carry_one_summary_over_led_events_only(world):
    lead = add_staff(world.api, world.owner, world.org_id)
    # Two overlapping led subtrees (Music contains Jazz): no amount may be counted twice.
    add_team_member(world.api, world.owner, world.org_id, world.teams["Music"], lead, "lead")
    add_team_member(world.api, world.owner, world.org_id, world.teams["Jazz"], lead, "lead")
    # One refund inside the led subtree (Jazz) and one outside it (Sports).
    world.refund_one("J2")
    world.refund_one("S")
    pages = ledger_pages(world.api, lead, world.org_id, limit=1)
    entries = [e for p in pages for e in p["items"]]
    assert len({e["id"] for e in entries}) == len(entries)
    led_orders = world.paid_in("M", "J1", "J2")
    payments = sorted(e["order_id"] for e in entries if e["type"] == "payment")
    refunds = sorted(e["order_id"] for e in entries if e["type"] == "refund")
    assert payments == sorted(led_orders)
    assert refunds == sorted(o for o in world.refunded if o in led_orders)
    gross = sum(world.amounts[o] for o in led_orders)  # 200 + 700 + 500 + later buys in led events
    refunded = sum(c for o, c in world.refunded.items() if o in led_orders)  # the Jazz refund only
    assert refunded == 500
    for page in pages:
        assert page["summary"] == {"gross_cents": gross, "refunded_cents": refunded,
                                   "net_cents": gross - refunded, "fees_cents": 0, "tax_cents": 0}

    owner_pages = ledger_pages(world.api, world.owner, world.org_id, limit=1)
    owner_entries = [e for p in owner_pages for e in p["items"]]
    assert sorted(e["order_id"] for e in owner_entries if e["type"] == "payment") == sorted(world.amounts)
    total, total_refunded = sum(world.amounts.values()), sum(world.refunded.values())
    for page in owner_pages:
        assert page["summary"] == {"gross_cents": total, "refunded_cents": total_refunded,
                                   "net_cents": total - total_refunded, "fees_cents": 0, "tax_cents": 0}


def test_ledger_for_a_team_member_who_leads_nothing_is_403_before_a_bad_cursor(world):
    staff = add_staff(world.api, world.owner, world.org_id)
    add_team_member(world.api, world.owner, world.org_id, world.teams["Jazz"], staff, "member")
    path = f"/api/orgs/{world.org_id}/ledger"
    assert_error(world.api.send(Request("GET", path, headers=staff.auth())), 403, "forbidden")
    assert_error(world.api.send(Request("GET", path + "?cursor=bogus", headers=staff.auth())), 403, "forbidden")
    lead = add_staff(world.api, world.owner, world.org_id)
    add_team_member(world.api, world.owner, world.org_id, world.teams["Sports"], lead, "lead")
    assert_error(world.api.send(Request("GET", path + "?cursor=bogus", headers=lead.auth())), 400,
                 "validation_error")
    stranger = register(world.api)
    assert_error(world.api.send(Request("GET", path, headers=stranger.auth())), 404, "not_found")


def test_a_lead_who_loses_their_last_team_gets_403_on_the_ledger_again(world):
    lead = add_staff(world.api, world.owner, world.org_id)
    add_team_member(world.api, world.owner, world.org_id, world.teams["Sports"], lead, "lead")
    pages = ledger_pages(world.api, lead, world.org_id, limit=100)
    payments = [e["order_id"] for e in pages[0]["items"] if e["type"] == "payment"]
    assert sorted(payments) == sorted(world.paid_in("S"))
    assert pages[0]["summary"]["gross_cents"] == 1100 * len(world.paid_in("S"))
    remove_team_member(world.api, world.owner, world.org_id, world.teams["Sports"], lead)
    assert_error(world.api.send(Request("GET", f"/api/orgs/{world.org_id}/ledger", headers=lead.auth())),
                 403, "forbidden")
