"""Addendum B on the door: ticket holder GET and transfer, admission after a transfer, seats
and the current holder in the door views, seated rows in CSV import, and the transfer races.

Run against the door stack (APP_BASE_URL is required, see tests/door_helpers.py).
Tests named `test_db_assisted_*` need GATEHOUSE_PSQL. Race rounds: DOOR_RACE_ROUNDS (default 3).
Codes are never put in an assert expression: comparisons are reduced to booleans first.
"""

from __future__ import annotations

import csv
import io
import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from threading import Barrier

import pytest

from tests.door_helpers import (
    User,
    add_ticket_type,
    assert_error_body,
    checked_id,
    create_event,
    create_org,
    csv_bytes,
    db_sql,  # noqa: F401  (fixture)
    get,
    import_csv,
    publish,
    register,
)
from tests.http_harness import LocalAPI, Request

ROUNDS = int(os.environ.get("DOOR_RACE_ROUNDS", "3"))
CARD_OK = "4242424242424242"
PRICE = 2500


@pytest.fixture(scope="module")
def api():
    return LocalAPI(os.environ["APP_BASE_URL"], timeout=30.0)


# --- fixtures --------------------------------------------------------------------------------


@dataclass
class Held:
    """A ticket and what its current holder knows. repr shows ids only, never the code."""

    id: str
    order_id: str
    code: str = field(repr=False)


@dataclass
class Ev:
    owner: User
    org_id: str
    event_id: str
    tt_id: str

    @property
    def base(self) -> str:
        return f"/api/orgs/{self.org_id}/events/{self.event_id}"


def make_event(api, *, price: int = PRICE, quantity: int = 50, publish_it: bool = True) -> Ev:
    owner = register(api)
    org_id = create_org(api, owner)["id"]
    event_id = create_event(api, owner, org_id)["id"]
    tt = add_ticket_type(api, owner, org_id, event_id, name="GA", price_cents=price,
                         quantity=quantity, max_per_order=10)
    if publish_it:
        publish(api, owner, org_id, event_id)
    return Ev(owner, org_id, event_id, tt["id"])


def buy(api, ev: Ev, buyer: User) -> Held:
    """One paid ticket (create order, pay with the success card)."""
    reply = api.send(Request(
        "POST", f"/api/events/{ev.event_id}/orders",
        {"items": [{"ticket_type_id": ev.tt_id, "quantity": 1}]},
        {**buyer.auth, "Idempotency-Key": uuid.uuid4().hex},
    ))
    assert reply.status == 201
    order_id = reply.json()["order"]["id"]
    if reply.json()["order"]["status"] == "paid":
        tickets = reply.json()["tickets"]
    else:
        paid = api.send(Request("POST", f"/api/orders/{order_id}/pay", {"card_number": CARD_OK}, buyer.auth))
        assert paid.status == 200
        tickets = paid.json()["tickets"]
    [t] = tickets
    return Held(t["id"], order_id, t["code"])


def transfer(api, user: User, ticket_id: str, to_email):
    return api.send(Request("POST", f"/api/tickets/{ticket_id}/transfer", {"to_email": to_email}, user.auth))


def get_ticket(api, user: User | None, ticket_id: str):
    return api.send(Request("GET", f"/api/tickets/{ticket_id}", headers=user.auth if user else {}))


def scan(api, ev: Ev, code: str):
    return api.send(Request("POST", f"{ev.base}/check-in", {"code": code}, ev.owner.auth))


def refund(api, ev: Ev, held: Held):
    return api.send(Request(
        "POST", f"/api/orgs/{ev.org_id}/orders/{held.order_id}/refunds", {"ticket_ids": [held.id]},
        {**ev.owner.auth, "Idempotency-Key": uuid.uuid4().hex},
    ))


def code_of(reply) -> str:
    return reply.json()["ticket"]["code"]


def error_code(reply) -> str | None:
    try:
        return reply.json()["error"]["code"]
    except Exception:  # noqa: BLE001
        return None


def assert_404(reply) -> None:
    assert_error_body(reply.status, reply.body, 404, "not_found")


def attendee(api, ev: Ev, ticket_id: str) -> dict:
    items, cursor = [], None
    while True:
        q = f"?limit=100&cursor={cursor}" if cursor else "?limit=100"
        reply = api.send(Request("GET", f"{ev.base}/attendees{q}", headers=ev.owner.auth))
        assert reply.status == 200
        items += reply.json()["items"]
        cursor = reply.json()["next_cursor"]
        if cursor is None:
            break
    [item] = [i for i in items if i["id"] == ticket_id]
    return item


def my_ticket_ids(api, user: User) -> set[str]:
    ids, cursor = set(), None
    while True:
        q = f"?limit=100&cursor={cursor}" if cursor else "?limit=100"
        reply = api.send(Request("GET", f"/api/me/tickets{q}", headers=user.auth))
        assert reply.status == 200
        ids |= {t["id"] for t in reply.json()["items"]}
        cursor = reply.json()["next_cursor"]
        if cursor is None:
            return ids


def new_email() -> str:
    return f"door.to.{uuid.uuid4().hex}@example.test"


def run_together(*calls):
    gate = Barrier(len(calls), timeout=30.0)

    def go(call):
        gate.wait()
        return call()

    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        return [f.result() for f in [pool.submit(go, c) for c in calls]]


# --- GET /api/tickets/{id}: current holder only --------------------------------------------------


def test_holder_gets_the_ticket_with_its_code(api):
    ev = make_event(api)
    buyer = register(api)
    held = buy(api, ev, buyer)
    reply = get_ticket(api, buyer, held.id)
    assert reply.status == 200
    ticket = reply.json()["ticket"]
    same = ticket["code"] == held.code
    assert same
    assert ticket["id"] == held.id and ticket["order_id"] == held.order_id
    assert ticket["transfer_count"] == 0 and ticket["seat"] is None


def test_nobody_but_the_holder_gets_the_ticket(api, make_staff_member):
    ev = make_event(api)
    buyer = register(api)
    held = buy(api, ev, buyer)
    staff = make_staff_member(api, ev)
    for user in (register(api), ev.owner, staff):
        assert_404(get_ticket(api, user, held.id))
    assert_404(get_ticket(api, buyer, str(uuid.uuid4())))
    assert_404(get_ticket(api, buyer, "not-an-id"))
    assert get_ticket(api, None, held.id).status == 401


@pytest.fixture
def make_staff_member():
    def make(api, ev: Ev) -> User:
        user = register(api)
        reply = api.send(Request("POST", f"/api/orgs/{ev.org_id}/members",
                                 {"email": user.email, "role": "staff"}, ev.owner.auth))
        assert reply.status == 201
        return user

    return make


# --- POST /api/tickets/{id}/transfer -------------------------------------------------------------


def test_transfer_moves_the_ticket_and_rotates_the_code(api):
    ev = make_event(api)
    buyer = register(api)
    held = buy(api, ev, buyer)
    before = get_ticket(api, buyer, held.id).json()["ticket"]
    to = new_email()
    reply = transfer(api, buyer, held.id, to)
    assert reply.status == 200
    ticket = reply.json()["ticket"]
    has_code = "code" in ticket  # booleans only: a failing assert must never print a code
    assert not has_code  # the caller is no longer the holder
    assert ticket["holder_email"] == to
    assert ticket["transfer_count"] == 1
    for key in ("id", "order_id", "event_id", "ticket_type_id", "seat", "price_cents",
                "price_paid_cents", "fee_cents", "tax_cents", "status", "created_at"):
        assert ticket[key] == before[key], key

    assert_404(get_ticket(api, buyer, held.id))  # the buyer no longer holds it
    recipient = register(api, email=to.upper())  # registers later; email matched ignoring case
    mine = get_ticket(api, recipient, held.id)
    assert mine.status == 200
    rotated = code_of(mine) != held.code
    assert rotated
    assert mine.json()["ticket"]["holder_email"] == to


def test_old_code_stops_working_and_the_new_code_admits(api):
    ev = make_event(api)
    buyer = register(api)
    held = buy(api, ev, buyer)
    to = new_email()
    assert transfer(api, buyer, held.id, to).status == 200
    old = scan(api, ev, held.code)
    assert_404(old)
    recipient = register(api, email=to)
    new_code = code_of(get_ticket(api, recipient, held.id))
    admitted = scan(api, ev, new_code)
    assert admitted.status == 200
    ticket = admitted.json()["ticket"]
    assert ticket["holder_email"] == to and ticket["status"] == "checked_in"
    assert ticket["seat"] is None


def test_personal_lists_and_the_buyers_order_view_follow_the_holder(api):
    ev = make_event(api)
    buyer = register(api)
    held = buy(api, ev, buyer)
    to = new_email()
    recipient = register(api, email=to)
    assert held.id in my_ticket_ids(api, buyer)
    assert transfer(api, buyer, held.id, to).status == 200
    assert held.id not in my_ticket_ids(api, buyer)
    assert held.id in my_ticket_ids(api, recipient)

    order = api.send(Request("GET", f"/api/orders/{held.order_id}", headers=buyer.auth))
    assert order.status == 200
    [t] = [t for t in order.json()["tickets"] if t["id"] == held.id]
    has_code = "code" in t
    assert not has_code
    assert t["holder_email"] == to


def test_buyers_order_list_shows_the_passed_on_ticket_without_code(api):
    ev = make_event(api)
    buyer = register(api)
    held = buy(api, ev, buyer)
    to = new_email()
    assert transfer(api, buyer, held.id, to).status == 200
    mine = api.send(Request("GET", "/api/me/orders", headers=buyer.auth))
    assert mine.status == 200
    [listed] = [o for o in mine.json()["items"] if o["id"] == held.order_id]
    [lt] = [t for t in listed["tickets"] if t["id"] == held.id]
    has_code = "code" in lt
    assert not has_code
    assert lt["holder_email"] == to


def test_transfer_validation_and_precedence(api):
    ev = make_event(api)
    buyer = register(api)
    held = buy(api, ev, buyer)
    stranger = register(api)
    # Not the holder: 404 before anything about the body.
    assert_404(transfer(api, stranger, held.id, "not an email"))
    assert_404(api.send(Request("POST", f"/api/tickets/{held.id}/transfer", {"nope": 1}, stranger.auth)))
    assert_404(transfer(api, ev.owner, held.id, new_email()))
    # The holder: 400s.
    for bad in ("not-an-email", "", "a b@example.test", 42, None):
        reply = transfer(api, buyer, held.id, bad)
        assert reply.status == 400, bad
    assert transfer(api, buyer, held.id, buyer.email.upper()).status == 400  # own email, any case
    for body in ({}, {"to_email": new_email(), "extra": 1}):
        reply = api.send(Request("POST", f"/api/tickets/{held.id}/transfer", body, buyer.auth))
        assert reply.status == 400
    assert get_ticket(api, buyer, held.id).json()["ticket"]["transfer_count"] == 0
    assert transfer(api, register(api), str(uuid.uuid4()), new_email()).status == 404
    no_auth = api.send(Request("POST", f"/api/tickets/{held.id}/transfer", {"to_email": new_email()}))
    assert no_auth.status == 401


def test_void_and_checked_in_tickets_cannot_be_transferred(api):
    ev = make_event(api)
    buyer = register(api)
    voided, checked = buy(api, ev, buyer), buy(api, ev, buyer)
    assert refund(api, ev, voided).status == 201
    reply = transfer(api, buyer, voided.id, new_email())
    assert reply.status == 409 and error_code(reply) == "ticket_void"
    status = scan(api, ev, checked.code).status
    assert status == 200
    reply = transfer(api, buyer, checked.id, new_email())
    assert reply.status == 409 and error_code(reply) == "ticket_checked_in"


def test_transfer_is_closed_on_a_draft_event(api):
    ev = make_event(api, price=0, publish_it=False)
    holder = register(api)
    assert import_csv(ev.org_id, ev.event_id, csv_bytes([(holder.email, "Holder", "GA")]), ev.owner).status == 200
    [item] = api.send(Request("GET", f"{ev.base}/attendees", headers=ev.owner.auth)).json()["items"]
    reply = transfer(api, holder, item["id"], new_email())
    assert reply.status == 409 and error_code(reply) == "transfer_closed"


def test_db_assisted_transfer_is_closed_once_the_event_has_started(api, db_sql):
    ev = make_event(api)
    buyer = register(api)
    held = buy(api, ev, buyer)
    db_sql(f"UPDATE events SET starts_at = now() - interval '1 minute' WHERE id = '{checked_id(ev.event_id)}'")
    reply = transfer(api, buyer, held.id, new_email())
    assert reply.status == 409 and error_code(reply) == "transfer_closed"


def test_a_cancelled_event_makes_the_ticket_void_first(api):
    ev = make_event(api)
    buyer = register(api)
    held = buy(api, ev, buyer)
    assert api.send(Request("POST", f"{ev.base}/cancel", headers=ev.owner.auth)).status == 200
    reply = transfer(api, buyer, held.id, new_email())
    assert reply.status == 409 and error_code(reply) == "ticket_void"


def test_a_ticket_can_be_transferred_three_times_and_no_more(api):
    ev = make_event(api)
    holder = register(api)
    held = buy(api, ev, holder)
    for n in range(1, 4):
        nxt = register(api)
        reply = transfer(api, holder, held.id, nxt.email)
        assert reply.status == 200 and reply.json()["ticket"]["transfer_count"] == n
        holder = nxt
    reply = transfer(api, holder, held.id, new_email())
    assert reply.status == 409 and error_code(reply) == "transfer_limit_reached"
    assert get_ticket(api, holder, held.id).json()["ticket"]["transfer_count"] == 3


def test_db_assisted_transfer_records_one_webhook_event_without_the_code(api, db_sql):
    ev = make_event(api)
    buyer = register(api)
    held = buy(api, ev, buyer)
    to = new_email()
    assert transfer(api, buyer, held.id, to).status == 200
    assert transfer(api, buyer, held.id, new_email()).status == 404  # a refused transfer records nothing
    bodies = db_sql(
        f"SELECT body FROM webhook_events WHERE org_id = '{checked_id(ev.org_id)}' "
        "AND type = 'ticket.transferred'"
    ).splitlines()
    assert len(bodies) == 1
    event = json.loads(bodies[0])
    data = event["data"]
    assert data["from_email"] == buyer.email and data["to_email"] == to
    assert data["ticket"]["id"] == held.id and data["ticket"]["holder_email"] == to
    has_code = "code" in data["ticket"]
    assert not has_code
    leaked = held.code in bodies[0]
    assert not leaked


# --- door views: current holder, seat, CSV -----------------------------------------------------


def test_attendee_list_and_export_show_the_current_holder_and_a_seat_column(api):
    ev = make_event(api)
    buyer = register(api)
    held = buy(api, ev, buyer)
    to = new_email()
    assert transfer(api, buyer, held.id, to).status == 200
    item = attendee(api, ev, held.id)
    has_code = "code" in item
    assert not has_code
    assert item["holder_email"] == to and item["seat"] is None
    reply = get(f"{ev.base}/attendees.csv", ev.owner)
    assert reply.status == 200
    assert reply.body.split(b"\r\n")[0] == b"ticket_id,email,name,ticket_type,seat,status,checked_in_at"
    [record] = [r for r in csv.DictReader(io.StringIO(reply.body.decode())) if r["ticket_id"] == held.id]
    assert record["email"] == to and record["seat"] == ""


def _seated_event(api) -> tuple[Ev, str]:
    ev = make_event(api)
    reply = api.send(Request(
        "POST", f"{ev.base}/ticket-types",
        {"name": "Floor", "price_cents": PRICE, "seats": ["A1", "A2", "b-3"], "max_per_order": 4},
        ev.owner.auth,
    ))
    assert reply.status == 201 and reply.json()["ticket_type"]["seated"] is True
    return ev, reply.json()["ticket_type"]["id"]


def test_seat_shows_in_check_in_attendees_and_export_and_survives_a_transfer(api):
    ev, floor = _seated_event(api)
    buyer = register(api)
    reply = api.send(Request(
        "POST", f"/api/events/{ev.event_id}/orders",
        {"items": [{"ticket_type_id": floor, "seats": ["a2"]}]},
        {**buyer.auth, "Idempotency-Key": uuid.uuid4().hex},
    ))
    assert reply.status == 201
    order_id = reply.json()["order"]["id"]
    paid = api.send(Request("POST", f"/api/orders/{order_id}/pay", {"card_number": CARD_OK}, buyer.auth))
    assert paid.status == 200
    [t] = paid.json()["tickets"]
    assert t["seat"] == "A2"
    to = new_email()
    moved = transfer(api, buyer, t["id"], to)
    assert moved.status == 200 and moved.json()["ticket"]["seat"] == "A2"
    item = attendee(api, ev, t["id"])
    assert item["seat"] == "A2" and item["holder_email"] == to
    export = get(f"{ev.base}/attendees.csv", ev.owner)
    [record] = [r for r in csv.DictReader(io.StringIO(export.body.decode())) if r["ticket_id"] == t["id"]]
    assert record["seat"] == "A2" and record["ticket_type"] == "Floor"
    recipient = register(api, email=to)
    admitted = scan(api, ev, code_of(get_ticket(api, recipient, t["id"])))
    assert admitted.status == 200 and admitted.json()["ticket"]["seat"] == "A2"


def test_import_refuses_seated_rows_and_issues_free_tickets(api):
    ev, floor = _seated_event(api)
    data = csv_bytes([("a@example.test", "A", "GA"), ("b@example.test", "B", "Floor")])
    reply = import_csv(ev.org_id, ev.event_id, data, ev.owner)
    assert reply.status == 200
    body = reply.json()
    assert body["imported"] == 1 and [e["row"] for e in body["errors"]] == [2]
    items = api.send(Request("GET", f"{ev.base}/attendees", headers=ev.owner.auth)).json()["items"]
    [t] = [i for i in items if i["holder_email"] == "a@example.test"]
    assert (t["price_cents"], t["price_paid_cents"], t["fee_cents"], t["tax_cents"]) == (0, 0, 0, 0)
    assert t["order_id"] is None and t["seat"] is None


# --- races ---------------------------------------------------------------------------------------


def test_transfer_racing_check_in_with_the_old_code(api):
    ev = make_event(api, quantity=ROUNDS + 5)
    buyer = register(api)
    for _ in range(ROUNDS):
        held = buy(api, ev, buyer)
        to = new_email()
        moved, checked = run_together(
            lambda: transfer(api, buyer, held.id, to),
            lambda: scan(api, ev, held.code),
        )
        outcome = (moved.status, checked.status)
        assert outcome in {(409, 200), (200, 404)}, outcome
        item = attendee(api, ev, held.id)
        if checked.status == 200:
            assert error_code(moved) == "ticket_checked_in"
            assert (item["status"], item["holder_email"], item["transfer_count"]) == ("checked_in", buyer.email, 0)
        else:
            assert_404(checked)  # the waiting scan re-evaluated its code lookup: unknown now
            assert (item["status"], item["holder_email"], item["transfer_count"]) == ("valid", to, 1)
            assert item["checked_in_at"] is None


def test_transfer_racing_refund(api):
    ev = make_event(api, quantity=ROUNDS + 5)
    buyer = register(api)
    for _ in range(ROUNDS):
        held = buy(api, ev, buyer)
        to = new_email()
        moved, refunded = run_together(
            lambda: transfer(api, buyer, held.id, to),
            lambda: refund(api, ev, held),
        )
        assert refunded.status == 201, refunded.status  # refunds go to the buyer's order either way
        assert moved.status in (200, 409), moved.status
        item = attendee(api, ev, held.id)
        assert item["status"] == "void"
        if moved.status == 409:  # refund first
            assert error_code(moved) == "ticket_void"
            assert (item["holder_email"], item["transfer_count"]) == (buyer.email, 0)
        else:  # transferred, then refunded: void for the new holder
            assert (item["holder_email"], item["transfer_count"]) == (to, 1)
        order = api.send(Request("GET", f"/api/orders/{held.order_id}", headers=buyer.auth)).json()["order"]
        assert order["status"] == "refunded"


def test_two_transfers_of_one_ticket_have_exactly_one_winner(api):
    ev = make_event(api, quantity=ROUNDS + 5)
    buyer = register(api)
    for _ in range(ROUNDS):
        held = buy(api, ev, buyer)
        first, second = new_email(), new_email()
        a, b = run_together(
            lambda: transfer(api, buyer, held.id, first),
            lambda: transfer(api, buyer, held.id, second),
        )
        assert sorted((a.status, b.status)) == [200, 404], (a.status, b.status)
        loser = a if a.status == 404 else b
        assert_404(loser)
        winner_email = first if a.status == 200 else second
        item = attendee(api, ev, held.id)
        assert (item["holder_email"], item["transfer_count"], item["status"]) == (winner_email, 1, "valid")


# --- spec gap audit (addendum B sections 2-4 against the base door rules) --------------------------


def test_imported_tickets_cost_nothing_even_with_a_fee_and_tax(api):
    """B2: tickets issued by CSV import cost nothing: price, fee and tax are all 0."""
    owner = register(api)
    org_id = create_org(api, owner)["id"]
    event_id = create_event(api, owner, org_id)["id"]
    patched = api.send(Request("PATCH", f"/api/orgs/{org_id}/events/{event_id}",
                               {"tax_rate_bps": 1300}, owner.auth))
    assert patched.status == 200 and patched.json()["event"]["tax_rate_bps"] == 1300
    tt = add_ticket_type(api, owner, org_id, event_id, name="GA", price_cents=PRICE,
                         fee_cents=300, quantity=10)
    assert tt["fee_cents"] == 300
    publish(api, owner, org_id, event_id)
    ledger = api.send(Request("GET", f"/api/orgs/{org_id}/ledger", headers=owner.auth))
    assert ledger.status == 200
    before = ledger.json()["summary"]

    email = f"door.free.{uuid.uuid4().hex}@example.test"
    reply = import_csv(org_id, event_id, csv_bytes([(email, "Free Guest", "GA")]), owner)
    assert reply.status == 200 and reply.json() == {"imported": 1, "errors": []}
    items = api.send(Request("GET", f"/api/orgs/{org_id}/events/{event_id}/attendees",
                             headers=owner.auth)).json()["items"]
    [t] = [i for i in items if i["holder_email"] == email]
    money = (t["price_cents"], t["price_paid_cents"], t["fee_cents"], t["tax_cents"], t["refunded_cents"])
    assert money == (0, 0, 0, 0, 0)
    assert t["order_id"] is None
    after = api.send(Request("GET", f"/api/orgs/{org_id}/ledger", headers=owner.auth)).json()["summary"]
    assert after == before  # no ledger entry for a complimentary ticket


def test_attendee_search_finds_the_current_holder_after_a_transfer(api):
    """B4 'attendee lists show the current holder' with base '?q= matches the holder's email'."""
    ev = make_event(api)
    buyer = register(api)
    held = buy(api, ev, buyer)
    to = new_email()
    assert transfer(api, buyer, held.id, to).status == 200

    def found(q: str) -> set[str]:
        reply = api.send(Request("GET", f"{ev.base}/attendees?q={q}", headers=ev.owner.auth))
        assert reply.status == 200
        return {i["id"] for i in reply.json()["items"]}

    assert held.id in found(to.split("@")[0].upper())  # case-insensitive substring of the new email
    assert held.id not in found(buyer.email.split("@")[0])


def test_an_imported_ticket_can_be_transferred_and_its_new_code_admits(api):
    ev = make_event(api)
    holder = register(api)
    reply = import_csv(ev.org_id, ev.event_id, csv_bytes([(holder.email, "Holder", "GA")]), ev.owner)
    assert reply.status == 200 and reply.json()["imported"] == 1
    [item] = api.send(Request("GET", f"{ev.base}/attendees", headers=ev.owner.auth)).json()["items"]
    recipient = register(api)
    moved = transfer(api, holder, item["id"], recipient.email)
    assert moved.status == 200
    ticket = moved.json()["ticket"]
    assert ticket["order_id"] is None and ticket["transfer_count"] == 1
    assert ticket["holder_email"] == recipient.email and ticket["price_paid_cents"] == 0
    status = scan(api, ev, code_of(get_ticket(api, recipient, item["id"]))).status
    assert status == 200


def test_the_holder_still_gets_a_void_ticket(api):
    """GET /api/tickets/{id}: the current holder gets 200 whatever the ticket's status."""
    ev = make_event(api)
    buyer = register(api)
    held = buy(api, ev, buyer)
    assert refund(api, ev, held).status == 201
    reply = get_ticket(api, buyer, held.id)
    assert reply.status == 200 and reply.json()["ticket"]["status"] == "void"


def test_an_invalid_to_email_is_400_before_the_void_409(api):
    """Precedence 400 -> 409: a bad body on a void ticket is a 400, not ticket_void."""
    ev = make_event(api)
    buyer = register(api)
    held = buy(api, ev, buyer)
    assert refund(api, ev, held).status == 201
    reply = transfer(api, buyer, held.id, "not-an-email")
    assert_error_body(reply.status, reply.body, 400, "validation_error")
    reply = transfer(api, buyer, held.id, buyer.email.upper())  # own email, any case
    assert_error_body(reply.status, reply.body, 400, "validation_error")
    reply = transfer(api, buyer, held.id, new_email())
    assert reply.status == 409 and error_code(reply) == "ticket_void"


def test_a_transferred_code_is_long_and_new_each_time(api):
    """Base: codes have at least 128 bits of randomness (22+ base64url characters)."""
    ev = make_event(api)
    holder = register(api)
    held = buy(api, ev, holder)
    codes = [held.code]
    for _ in range(2):
        nxt = register(api)
        assert transfer(api, holder, held.id, nxt.email).status == 200
        codes.append(code_of(get_ticket(api, nxt, held.id)))
        holder = nxt
    long_enough = all(len(c) >= 22 for c in codes[1:])
    all_new = len(set(codes)) == len(codes)
    assert long_enough
    assert all_new
