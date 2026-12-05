"""Check-in: POST /api/orgs/{orgId}/events/{eventId}/check-in.

Run against the door stack (APP_BASE_URL is required, see tests/door_helpers.py).
Tickets come from free orders, whose response carries the codes. Codes are held in
`Ticket` objects whose repr hides them; comparisons go through `code_of`, which
returns a bool, so a failing assert never prints a code.
"""

from __future__ import annotations

import hmac
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Barrier

import pytest

from tests.door_helpers import (
    Ticket,
    User,
    add_ticket_type,
    buy_free,
    checked_id,
    create_event,
    create_org,
    db_sql,  # noqa: F401  (fixture)
    make_staff,  # noqa: F401  (fixture)
    publish,
    register,
)
from tests.http_harness import Request

TICKET_KEYS = {
    "id", "order_id", "event_id", "ticket_type_id", "holder_email", "holder_name", "code",
    "status", "price_cents", "checked_in_at", "created_at",
    # Addendum B2: the shared serializer adds money, seat and transfer fields.
    "price_paid_cents", "fee_cents", "tax_cents", "refunded_cents", "seat", "transfer_count",
}


@dataclass(frozen=True)
class Door:
    owner: User
    org_id: str
    event_id: str
    tt_id: str

    @property
    def path(self) -> str:
        return f"/api/orgs/{self.org_id}/events/{self.event_id}/check-in"


def _door(api) -> Door:
    owner = register(api)
    org = create_org(api, owner)
    event = create_event(api, owner, org["id"])
    tt = add_ticket_type(api, owner, org["id"], event["id"], price_cents=0, quantity=500,
                         max_per_order=50)
    publish(api, owner, org["id"], event["id"])
    return Door(owner, org["id"], event["id"], tt["id"])


@pytest.fixture
def door(local_api) -> Door:
    return _door(local_api)


def scan(api, door: Door, code, user: User | None = None):
    return api.send(Request("POST", door.path, {"code": code}, (user or door.owner).auth))


def assert_error(reply, status: int, code: str) -> None:
    assert reply.status == status
    body = reply.json()
    assert set(body) == {"error"} and set(body["error"]) == {"code", "message"}
    assert body["error"]["code"] == code


def same_code(reply_ticket: dict, ticket: Ticket) -> bool:
    return hmac.compare_digest(reply_ticket["code"].encode(), ticket.code.encode())


def test_check_in_marks_the_ticket_checked_in(local_api, door):
    [ticket] = buy_free(local_api, door.owner, door.event_id, door.tt_id)
    reply = scan(local_api, door, ticket.code)
    assert reply.status == 200
    body = reply.json()
    body_keys, t = set(body), body["ticket"]
    keys, matches = set(t), same_code(t, ticket)  # t carries the code: keep it out of asserts
    assert body_keys == {"ticket"}
    assert keys == TICKET_KEYS
    assert matches
    assert t["id"] == ticket.id
    assert t["status"] == "checked_in"
    assert t["event_id"] == door.event_id
    assert isinstance(t["checked_in_at"], str) and t["checked_in_at"].endswith("Z")


def test_second_check_in_is_already_checked_in(local_api, door):
    [ticket] = buy_free(local_api, door.owner, door.event_id, door.tt_id)
    status = scan(local_api, door, ticket.code).status  # outside the assert: a failure never prints the code
    assert status == 200
    assert_error(scan(local_api, door, ticket.code), 409, "already_checked_in")


def test_twenty_simultaneous_scans_give_exactly_one_200(local_api, door):
    [ticket] = buy_free(local_api, door.owner, door.event_id, door.tt_id)
    ready = Barrier(20, timeout=10)

    def go(_):
        ready.wait()
        return scan(local_api, door, ticket.code)

    with ThreadPoolExecutor(max_workers=20) as pool:
        replies = list(pool.map(go, range(20)))
    statuses = sorted(r.status for r in replies)
    assert statuses == [200] + [409] * 19
    for r in replies:
        if r.status == 409:
            assert r.json()["error"]["code"] == "already_checked_in"


def test_unknown_code_is_404(local_api, door):
    assert_error(scan(local_api, door, "x" * 32), 404, "not_found")


def test_ticket_of_another_event_is_404_and_stays_valid(local_api, door):
    other_event = create_event(local_api, door.owner, door.org_id)
    other_tt = add_ticket_type(local_api, door.owner, door.org_id, other_event["id"], price_cents=0)
    publish(local_api, door.owner, door.org_id, other_event["id"])
    [ticket] = buy_free(local_api, door.owner, other_event["id"], other_tt["id"])
    assert_error(scan(local_api, door, ticket.code), 404, "not_found")
    other_door = Door(door.owner, door.org_id, other_event["id"], other_tt["id"])
    status = scan(local_api, other_door, ticket.code).status  # outside the assert: a failure never prints the code
    assert status == 200


def test_db_assisted_void_ticket_is_ticket_void(local_api, door, db_sql):
    [ticket] = buy_free(local_api, door.owner, door.event_id, door.tt_id)
    db_sql(f"UPDATE tickets SET status = 'void' WHERE id = '{checked_id(ticket.id)}'")
    assert_error(scan(local_api, door, ticket.code), 409, "ticket_void")


def test_db_assisted_staff_can_check_in(local_api, door, make_staff):
    staff = register(local_api)
    make_staff(door.org_id, staff)
    [ticket] = buy_free(local_api, door.owner, door.event_id, door.tt_id)
    status = scan(local_api, door, ticket.code, staff).status  # outside the assert: a failure never prints the code
    assert status == 200


@pytest.mark.parametrize(
    "body",
    [{}, {"code": 123}, {"code": None}, {"code": ""}, {"code": "a" * 257},
     {"code": "abc\u0000def"}, {"code": "abc", "extra": 1}, {"code": ["abc"]}],
)
def test_invalid_bodies_are_validation_error(local_api, door, body):
    reply = local_api.send(Request("POST", door.path, body, door.owner.auth))
    assert_error(reply, 400, "validation_error")


def test_needs_a_token(local_api, door):
    assert_error(local_api.send(Request("POST", door.path, {"code": "abc"})), 401, "unauthenticated")


def test_non_member_and_other_org_owner_get_404(local_api, door):
    [ticket] = buy_free(local_api, door.owner, door.event_id, door.tt_id)
    stranger = register(local_api)
    assert_error(scan(local_api, door, ticket.code, stranger), 404, "not_found")
    other = _door(local_api)
    assert_error(scan(local_api, door, ticket.code, other.owner), 404, "not_found")
    # The ticket was not touched by the refused scans.
    status = scan(local_api, door, ticket.code).status  # outside the assert: a failure never prints the code
    assert status == 200


def test_precedence_non_member_with_bad_body_is_404(local_api, door):
    stranger = register(local_api)
    reply = local_api.send(Request("POST", door.path, {"nope": 1}, stranger.auth))
    assert_error(reply, 404, "not_found")


def test_precedence_unknown_event_with_bad_body_is_404(local_api, door):
    for event_id in (str(uuid.uuid4()), "nope"):
        path = f"/api/orgs/{door.org_id}/events/{event_id}/check-in"
        reply = local_api.send(Request("POST", path, {"nope": 1}, door.owner.auth))
        assert_error(reply, 404, "not_found")


def test_attendee_list_shows_check_in(local_api, door):
    [ticket] = buy_free(local_api, door.owner, door.event_id, door.tt_id)
    scan(local_api, door, ticket.code)
    reply = local_api.send(Request(
        "GET", f"/api/orgs/{door.org_id}/events/{door.event_id}/attendees", headers=door.owner.auth))
    [item] = [i for i in reply.json()["items"] if i["id"] == ticket.id]
    assert item["status"] == "checked_in" and item["checked_in_at"] is not None


def test_db_assisted_check_in_waits_for_a_void_holding_the_ticket_row(local_api, door, db_sql):
    """A refund-like transaction locks the ticket row, voids it and commits 1.5 s later.

    A check-in sent meanwhile must wait for that row lock and answer 409 ticket_void;
    the ticket must end void, never checked in.
    """
    import threading
    import time

    [ticket] = buy_free(local_api, door.owner, door.event_id, door.tt_id)
    tid = checked_id(ticket.id)
    voider = threading.Thread(target=db_sql, args=(
        f"BEGIN; SELECT 1 FROM tickets WHERE id = '{tid}' FOR NO KEY UPDATE; "
        f"UPDATE tickets SET status = 'void' WHERE id = '{tid}' AND status = 'valid'; "
        "SELECT pg_sleep(1.5); COMMIT;",
    ))
    voider.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:  # wait until the voiding transaction holds the lock
        locked = db_sql(
            "SELECT count(*) FROM pg_stat_activity WHERE query LIKE '%pg_sleep(1.5)%' "
            "AND state = 'active' AND pid <> pg_backend_pid()"
        )
        if locked != "0":
            break
        time.sleep(0.05)
    reply = scan(local_api, door, ticket.code)
    voider.join()
    assert_error(reply, 409, "ticket_void")
    assert db_sql(f"SELECT status, checked_in_at IS NULL FROM tickets WHERE id = '{tid}'") == "void|t"


def test_db_assisted_check_in_records_one_webhook_event_without_the_code(local_api, door, db_sql):
    import json as _json

    [ticket] = buy_free(local_api, door.owner, door.event_id, door.tt_id)
    status = scan(local_api, door, ticket.code).status  # outside the assert: a failure never prints the code
    assert status == 200
    status = scan(local_api, door, ticket.code).status  # outside the assert: a failure never prints the code
    assert status == 409  # a refused scan records nothing
    org = checked_id(door.org_id)
    bodies = db_sql(
        f"SELECT body FROM webhook_events WHERE org_id = '{org}' AND type = 'ticket.checked_in'"
    ).splitlines()
    assert len(bodies) == 1
    event = _json.loads(bodies[0])
    assert event["type"] == "ticket.checked_in"
    assert event["data"]["ticket"]["id"] == ticket.id
    assert event["data"]["ticket"]["status"] == "checked_in"
    assert "code" not in event["data"]["ticket"]
    code_in_body = ticket.code in bodies[0]  # a boolean, so a failure never prints the code
    assert not code_in_body


def test_db_assisted_check_in_on_a_cancelled_event_follows_404_then_ticket_status(
    local_api, door, db_sql
):
    tickets = buy_free(local_api, door.owner, door.event_id, door.tt_id, 3)
    valid, void, checked = tickets
    status = scan(local_api, door, checked.code).status  # outside the assert: a failure never prints the code
    assert status == 200
    eid = checked_id(door.event_id)
    db_sql(f"UPDATE events SET status = 'cancelled' WHERE id = '{eid}'")
    db_sql(f"UPDATE tickets SET status = 'void' WHERE id = '{checked_id(void.id)}'")
    # Unknown code, and another event's ticket: 404 before any 409.
    assert_error(scan(local_api, door, "x" * 32), 404, "not_found")
    other = _door(local_api)
    [foreign] = buy_free(local_api, other.owner, other.event_id, other.tt_id)
    assert_error(scan(local_api, door, foreign.code), 404, "not_found")
    # Then the locked ticket's own status.
    assert_error(scan(local_api, door, void.code), 409, "ticket_void")
    assert_error(scan(local_api, door, checked.code), 409, "already_checked_in")
    # A still-valid ticket on a cancelled event (the cascade makes this impossible) is never
    # checked in.
    assert_error(scan(local_api, door, valid.code), 409, "event_cancelled")
    assert db_sql(f"SELECT status FROM tickets WHERE id = '{checked_id(valid.id)}'") == "valid"


def test_db_assisted_cancellation_racing_imports_and_check_ins_leaves_nothing_live(
    local_api, door, db_sql
):
    """A cancellation (simulated in SQL like the cancel cascade: event row FOR NO KEY UPDATE,
    status cancelled, every ticket void, sold reset) races check-ins and CSV imports.
    Once it has committed, no valid or checked_in ticket and no positive sold count may
    remain on the event, and no request may answer 5xx.
    """
    import threading
    import time

    from tests.door_helpers import csv_bytes, import_csv

    tickets = buy_free(local_api, door.owner, door.event_id, door.tt_id, 12)
    eid = checked_id(door.event_id)
    cancel = (
        f"BEGIN; SELECT 1 FROM events WHERE id = '{eid}' FOR NO KEY UPDATE; "
        "SELECT pg_sleep(0.3); "
        f"UPDATE events SET status = 'cancelled' WHERE id = '{eid}'; "
        f"UPDATE tickets SET status = 'void' WHERE event_id = '{eid}' AND status <> 'void'; "
        f"UPDATE ticket_types SET sold = 0, held = 0 WHERE event_id = '{eid}'; COMMIT;"
    )
    results: list[int | None] = []
    lock = threading.Lock()

    def check_in_one(t):
        r = scan(local_api, door, t.code)
        with lock:
            results.append(r.status)

    def import_some(i):
        data = csv_bytes([(f"race{i}x{j}@example.test", f"Race {j}", "General admission")
                          for j in range(5)])
        r = import_csv(door.org_id, door.event_id, data, door.owner)
        with lock:
            results.append(r.status)

    workers = [threading.Thread(target=check_in_one, args=(t,)) for t in tickets]
    workers += [threading.Thread(target=import_some, args=(i,)) for i in range(6)]
    canceller = threading.Thread(target=db_sql, args=(cancel,))
    for w in workers[::2]:
        w.start()
    canceller.start()
    time.sleep(0.05)
    for w in workers[1::2]:
        w.start()
    for w in workers:
        w.join()
    canceller.join()

    assert all(s is not None and s < 500 for s in results), results
    assert set(results) <= {200, 409}
    live = db_sql(
        f"SELECT count(*) FROM tickets WHERE event_id = '{eid}' AND status IN ('valid', 'checked_in')"
    )
    assert live == "0"
    assert db_sql(f"SELECT coalesce(max(sold), 0) FROM ticket_types WHERE event_id = '{eid}'") == "0"
    # After the cancellation a ticket of the event is void (or was checked in, then voided).
    assert_error(scan(local_api, door, tickets[0].code), 409, "ticket_void")
