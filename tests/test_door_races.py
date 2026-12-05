"""Cross-area races on the door routes, through the real routes of the other areas.

1. A refund racing a check-in on one ticket: exactly one wins, and the loser gets the
   error the winner's state implies (refund first -> check-in 409 ticket_void; check-in
   first -> refund 409 ticket_checked_in). The ledger refunds exactly the refunds that won.
2. An event cancellation racing CSV imports and check-ins: every reply is either the
   success it would have been before the cancel or the 409 it is after it, and afterwards
   nothing of the event is live (every ticket void, no held or sold units).
3. A CSV import racing the release of the last unit while a buyer waits in line: the unit
   always goes to the waiting buyer (a pending order for them), never to the import, which
   answers 409 sold_out.

Rounds per test: DOOR_RACE_ROUNDS (default 3). Many-round runs go through heavy_check.py.
Run against the door stack (APP_BASE_URL is required, see tests/door_helpers.py).
"""

from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from tests.door_helpers import (
    User,
    add_ticket_type,
    buy_free,
    create_event,
    create_org,
    csv_bytes,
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
    # A longer timeout than the default 5 s: these requests queue on row locks by design.
    return LocalAPI(os.environ["APP_BASE_URL"], timeout=30.0)


def run_together(*calls):
    """Start every call at the same moment (barrier) and return their results in order."""
    gate = Barrier(len(calls), timeout=30.0)

    def go(call):
        gate.wait()
        return call()

    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        futures = [pool.submit(go, c) for c in calls]
        return [f.result() for f in futures]


def error_code(reply) -> str | None:
    try:
        return reply.json()["error"]["code"]
    except Exception:  # noqa: BLE001 - a non-JSON body has no code
        return None


def setup_event(api, quantity: int, price: int) -> tuple[User, str, str, str]:
    owner = register(api)
    org_id = create_org(api, owner)["id"]
    event_id = create_event(api, owner, org_id)["id"]
    tt = add_ticket_type(api, owner, org_id, event_id, name="GA", price_cents=price,
                         quantity=quantity, max_per_order=10)
    publish(api, owner, org_id, event_id)
    return owner, org_id, event_id, tt["id"]


def buy_paid(api, buyer: User, event_id: str, tt_id: str) -> tuple[str, list[str], list]:
    """Create and pay a one-unit order; return (order id, ticket ids, tickets with codes)."""
    reply = api.send(Request(
        "POST", f"/api/events/{event_id}/orders",
        {"items": [{"ticket_type_id": tt_id, "quantity": 1}]},
        {**buyer.auth, "Idempotency-Key": uuid.uuid4().hex},
    ))
    assert reply.status == 201
    order_id = reply.json()["order"]["id"]
    paid = api.send(Request("POST", f"/api/orders/{order_id}/pay", {"card_number": CARD_OK}, buyer.auth))
    assert paid.status == 200
    tickets = paid.json()["tickets"]
    return order_id, [t["id"] for t in tickets], [(t["id"], t["code"]) for t in tickets]


def refund(api, owner: User, org_id: str, order_id: str, ticket_ids: list[str]):
    return api.send(Request(
        "POST", f"/api/orgs/{org_id}/orders/{order_id}/refunds", {"ticket_ids": ticket_ids},
        {**owner.auth, "Idempotency-Key": uuid.uuid4().hex},
    ))


def scan(api, user: User, org_id: str, event_id: str, code: str):
    return api.send(Request("POST", f"/api/orgs/{org_id}/events/{event_id}/check-in", {"code": code}, user.auth))


def attendees(api, owner: User, org_id: str, event_id: str) -> list[dict]:
    items, cursor = [], None
    while True:
        q = f"?limit=100&cursor={cursor}" if cursor else "?limit=100"
        reply = api.send(Request("GET", f"/api/orgs/{org_id}/events/{event_id}/attendees{q}", headers=owner.auth))
        assert reply.status == 200
        items += reply.json()["items"]
        cursor = reply.json()["next_cursor"]
        if cursor is None:
            return items


def ticket_type_state(api, owner: User, org_id: str, event_id: str, tt_id: str) -> dict:
    reply = api.send(Request("GET", f"/api/orgs/{org_id}/events/{event_id}", headers=owner.auth))
    assert reply.status == 200
    [tt] = [t for t in reply.json()["ticket_types"] if t["id"] == tt_id]
    return tt


# --- 1. refund vs check-in on one ticket --------------------------------------------------------


def test_refund_racing_check_in_on_one_ticket_has_exactly_one_winner(api):
    owner, org_id, event_id, tt_id = setup_event(api, quantity=ROUNDS + 5, price=PRICE)
    buyer = register(api)
    expected: dict[str, str] = {}
    refunds_won = 0
    for _ in range(ROUNDS):
        order_id, [ticket_id], [(_tid, code)] = buy_paid(api, buyer, event_id, tt_id)
        checked, refunded = run_together(
            lambda: scan(api, owner, org_id, event_id, code),
            lambda: refund(api, owner, org_id, order_id, [ticket_id]),
        )
        outcome = (checked.status, refunded.status)
        assert outcome in {(200, 409), (409, 201)}, outcome
        if checked.status == 200:
            assert error_code(refunded) == "ticket_checked_in"
            expected[ticket_id] = "checked_in"
        else:
            assert error_code(checked) == "ticket_void"
            expected[ticket_id] = "void"
            refunds_won += 1
    final = {i["id"]: i["status"] for i in attendees(api, owner, org_id, event_id)}
    assert {tid: final[tid] for tid in expected} == expected
    ledger = api.send(Request("GET", f"/api/orgs/{org_id}/ledger", headers=owner.auth))
    assert ledger.status == 200
    summary = ledger.json()["summary"]
    assert summary["gross_cents"] == ROUNDS * PRICE
    assert summary["refunded_cents"] == refunds_won * PRICE


# --- 2. event cancel vs imports and check-ins ---------------------------------------------------


def test_event_cancel_racing_imports_and_check_ins_leaves_nothing_live(api):
    for round_no in range(ROUNDS):
        owner, org_id, event_id, tt_id = setup_event(api, quantity=500, price=0)
        tickets = buy_free(api, owner, event_id, tt_id, 4)

        def do_import(i: int):
            data = csv_bytes([(f"r{round_no}i{i}n{j}@example.test", f"Guest {j}", "GA") for j in range(3)])
            return import_csv(org_id, event_id, data, owner)

        calls = [lambda: api.send(Request("POST", f"/api/orgs/{org_id}/events/{event_id}/cancel", headers=owner.auth))]
        calls += [lambda i=i: do_import(i) for i in range(3)]
        calls += [lambda t=t: scan(api, owner, org_id, event_id, t.code) for t in tickets]
        cancelled, *rest = run_together(*calls)
        imports, scans = rest[:3], rest[3:]

        assert cancelled.status == 200 and cancelled.json()["event"]["status"] == "cancelled"
        imported = 0
        for reply in imports:
            assert reply.status in (200, 409), reply.status
            if reply.status == 200:
                assert reply.json() == {"imported": 3, "errors": []}
                imported += 3
            else:
                assert error_code(reply) == "event_cancelled"
        for reply in scans:
            assert reply.status in (200, 409), reply.status
            if reply.status == 409:  # after the cascade the ticket is void
                assert error_code(reply) in ("ticket_void", "event_cancelled")

        items = attendees(api, owner, org_id, event_id)
        assert len(items) == len(tickets) + imported  # every committed import is kept...
        assert {i["status"] for i in items} == {"void"}  # ...and nothing is live
        tt = ticket_type_state(api, owner, org_id, event_id, tt_id)
        assert tt["remaining"] == tt["quantity"]  # sold = held = 0 after the cascade
        late = do_import(99)
        assert late.status == 409 and error_code(late) == "event_cancelled"


# --- 3. import vs the released last unit with a buyer waiting ------------------------------------


def test_import_racing_a_released_unit_never_takes_it_from_the_waiting_buyer(api):
    for round_no in range(ROUNDS):
        owner, org_id, event_id, tt_id = setup_event(api, quantity=1, price=PRICE)
        buyer, waiter = register(api), register(api)
        order_id, [ticket_id], _ = buy_paid(api, buyer, event_id, tt_id)
        joined = api.send(Request("POST", f"/api/events/{event_id}/ticket-types/{tt_id}/waitlist", headers=waiter.auth))
        assert joined.status == 201 and joined.json()["position"] == 1

        data = csv_bytes([(f"race{round_no}@example.test", "Racer", "GA")])
        refunded, imported = run_together(
            lambda: refund(api, owner, org_id, order_id, [ticket_id]),
            lambda: import_csv(org_id, event_id, data, owner),
        )
        assert refunded.status == 201, refunded.status
        assert imported.status == 409 and error_code(imported) == "sold_out"

        # The released unit went to the waiting buyer: off the list, holding a pending order.
        position = api.send(Request("GET", f"/api/events/{event_id}/ticket-types/{tt_id}/waitlist/me", headers=waiter.auth))
        assert position.status == 404
        mine = api.send(Request("GET", "/api/me/orders", headers=waiter.auth))
        assert mine.status == 200
        pending = [o for o in mine.json()["items"] if o["event_id"] == event_id and o["status"] == "pending"]
        assert len(pending) == 1
        tt = ticket_type_state(api, owner, org_id, event_id, tt_id)
        assert tt["remaining"] == 0
        statuses = sorted(i["status"] for i in attendees(api, owner, org_id, event_id))
        assert statuses == ["void"]  # the refunded ticket only; the import issued nothing
