"""Attendee list, CSV import and CSV export.

Run against the door stack (APP_BASE_URL is required, see tests/door_helpers.py).
Tests named `test_db_assisted_*` need GATEHOUSE_PSQL.
"""

from __future__ import annotations

import csv
import io
import uuid
from dataclasses import dataclass

import pytest

from tests.door_helpers import (
    User,
    add_ticket_type,
    assert_error_body,
    buy_free,
    cancel_in_db,  # noqa: F401  (fixture)
    checked_id,
    create_event,
    create_org,
    csv_bytes,
    db_sql,  # noqa: F401  (fixture)
    get,
    import_csv,
    make_staff,  # noqa: F401  (fixture)
    publish,
    register,
    send_multipart,
    send_raw,
)
from tests.http_harness import Request

ATTENDEE_KEYS = {
    "id", "order_id", "event_id", "ticket_type_id", "holder_email", "holder_name",
    "status", "price_cents", "checked_in_at", "created_at",
    # Addendum B2: the shared serializer adds money, seat and transfer fields.
    "price_paid_cents", "fee_cents", "tax_cents", "refunded_cents", "seat", "transfer_count",
}


@dataclass(frozen=True)
class Ev:
    owner: User
    org_id: str
    event_id: str
    tt: dict

    @property
    def base(self) -> str:
        return f"/api/orgs/{self.org_id}/events/{self.event_id}"


def _ev(api, quantity: int = 100, name: str = "GA", price: int = 0) -> Ev:
    owner = register(api)
    org = create_org(api, owner)
    event = create_event(api, owner, org["id"])
    tt = add_ticket_type(api, owner, org["id"], event["id"], name=name, quantity=quantity,
                         price_cents=price, max_per_order=100)
    return Ev(owner, org["id"], event["id"], tt)


@pytest.fixture
def ev(local_api) -> Ev:
    return _ev(local_api)


def do_import(ev: Ev, data: bytes, user: User | None = None):
    return import_csv(ev.org_id, ev.event_id, data, user or ev.owner)


def remaining(api, ev: Ev, tt_id: str | None = None) -> int:
    reply = api.send(Request("GET", ev.base, headers=ev.owner.auth))
    if reply.status == 200:
        types = reply.json()["ticket_types"]
    else:  # the org event detail route may not exist on this branch yet: publish and read publicly
        publish(api, ev.owner, ev.org_id, ev.event_id)
        types = api.send(Request("GET", f"/api/events/{ev.event_id}")).json()["ticket_types"]
    [tt] = [t for t in types if t["id"] == (tt_id or ev.tt["id"])]
    return tt["remaining"]


def list_page(api, ev: Ev, query: str = "", user: User | None = None):
    return api.send(Request("GET", f"{ev.base}/attendees{query}", headers=(user or ev.owner).auth))


def all_items(api, ev: Ev, query: str = "") -> list[dict]:
    items, cursor = [], None
    while True:
        sep = "&" if query else "?"
        q = query + (f"{sep}cursor={cursor}" if cursor else "")
        reply = list_page(api, ev, q)
        assert reply.status == 200
        body = reply.json()
        items += body["items"]
        cursor = body["next_cursor"]
        if cursor is None:
            return items


def rows(n: int, tt: str = "GA", prefix: str = "guest") -> list[tuple[str, str, str]]:
    return [(f"{prefix}{i}@example.test", f"Guest {i}", tt) for i in range(n)]


def sb(reply):
    return reply.status, reply.body


# --- import: happy path and shapes ---------------------------------------------------------


def test_import_issues_complimentary_tickets(local_api, ev):
    reply = do_import(ev, csv_bytes(rows(3)))
    assert reply.status == 200
    assert reply.json() == {"imported": 3, "errors": []}
    items = all_items(local_api, ev)
    assert len(items) == 3
    for item in items:
        assert set(item) == ATTENDEE_KEYS  # no code in the attendee list
        assert item["price_cents"] == 0
        assert item["order_id"] is None
        assert item["status"] == "valid"
        assert item["ticket_type_id"] == ev.tt["id"]
    assert [i["holder_email"] for i in items] == [f"guest{i}@example.test" for i in range(3)]
    assert remaining(local_api, ev) == 97


def test_imported_holder_sees_ticket_in_holder_fields(local_api, ev):
    email = f"Holder.{uuid.uuid4().hex}@Example.test"
    assert do_import(ev, csv_bytes([(email, "Ann Holder", "GA")])).status == 200
    [item] = all_items(local_api, ev)
    assert item["holder_email"] == email and item["holder_name"] == "Ann Holder"


def test_mixed_valid_and_invalid_rows(local_api, ev):
    data = (
        "email,name,ticket_type\n"
        "ok1@example.test,Ok One,GA\n"           # 1 ok
        "not-an-email,Bad Email,GA\n"            # 2 bad email
        "ok2@example.test,,GA\n"                 # 3 blank name
        "ok3@example.test,Ok Three,VIP\n"        # 4 unknown ticket type
        "ok4@example.test,Ok Four\n"             # 5 wrong column count
        f"ok5@example.test,{'n' * 201},GA\n"     # 6 name too long
        "ok6@example.test,   ,GA\n"              # 7 whitespace-only name
        "ok7@example.test,Ok Seven,GA,extra\n"   # 8 wrong column count
        "ok8@example.test,Ok Eight,GA\n"         # 9 ok
    ).encode()
    reply = do_import(ev, data)
    assert reply.status == 200
    body = reply.json()
    assert body["imported"] == 2
    assert [e["row"] for e in body["errors"]] == [2, 3, 4, 5, 6, 7, 8]
    assert all(isinstance(e["reason"], str) and e["reason"] for e in body["errors"])
    assert sorted(i["holder_email"] for i in all_items(local_api, ev)) == [
        "ok1@example.test", "ok8@example.test"]


def test_bom_crlf_and_quoted_commas(local_api, ev):
    data = "﻿email,name,ticket_type\r\na@example.test,\"Doe, Jane\",GA\r\n" \
           "b@example.test,\"Say \"\"hi\"\"\",GA\r\n"
    reply = do_import(ev, data.encode("utf-8"))
    assert reply.status == 200 and reply.json() == {"imported": 2, "errors": []}
    names = sorted(i["holder_name"] for i in all_items(local_api, ev))
    assert names == ["Doe, Jane", 'Say "hi"']


def test_header_columns_in_any_order(local_api, ev):
    data = b"ticket_type,email,name\nGA,x@example.test,X Person\n"
    assert do_import(ev, data).json() == {"imported": 1, "errors": []}


def test_blank_lines_are_skipped_and_not_counted(local_api, ev):
    data = b"email,name,ticket_type\n\na@example.test,A,GA\n\nbad,B,GA\n\n"
    body = do_import(ev, data).json()
    assert body["imported"] == 1
    assert body["errors"] == [{"row": 2, "reason": body["errors"][0]["reason"]}]


def test_duplicate_ticket_type_names_make_the_row_an_error(local_api, ev):
    add_ticket_type(local_api, ev.owner, ev.org_id, ev.event_id, name="GA", quantity=5, price_cents=0)
    body = do_import(ev, csv_bytes(rows(1))).json()
    assert body["imported"] == 0 and [e["row"] for e in body["errors"]] == [1]


def test_ticket_type_name_match_is_case_sensitive(local_api, ev):
    body = do_import(ev, csv_bytes(rows(1, tt="ga"))).json()
    assert body["imported"] == 0 and body["errors"][0]["row"] == 1


def test_import_only_invalid_rows_creates_nothing(local_api, ev):
    body = do_import(ev, csv_bytes([("bad", "X", "GA")])).json()
    assert body["imported"] == 0
    assert all_items(local_api, ev) == []
    assert remaining(local_api, ev) == 100


def test_import_into_a_paid_ticket_type_is_still_free(local_api):
    ev = _ev(local_api, price=5000)
    assert do_import(ev, csv_bytes(rows(2))).json()["imported"] == 2
    assert all(i["price_cents"] == 0 for i in all_items(local_api, ev))


# --- import: inventory ---------------------------------------------------------------------


def test_exactly_remaining_is_accepted(local_api):
    ev = _ev(local_api, quantity=5)
    assert do_import(ev, csv_bytes(rows(5))).json()["imported"] == 5
    assert remaining(local_api, ev) == 0


def test_one_over_remaining_is_sold_out_and_creates_nothing(local_api):
    ev = _ev(local_api, quantity=5)
    reply = do_import(ev, csv_bytes(rows(6)))
    assert_error_body(*sb(reply), 409, "sold_out")
    assert all_items(local_api, ev) == []
    assert remaining(local_api, ev) == 5


def test_sold_out_in_one_type_rejects_the_whole_import(local_api):
    ev = _ev(local_api, quantity=100)
    add_ticket_type(local_api, ev.owner, ev.org_id, ev.event_id, name="VIP", quantity=1, price_cents=0)
    data = csv_bytes(rows(3) + rows(2, tt="VIP", prefix="vip"))
    assert_error_body(*sb(do_import(ev, data)), 409, "sold_out")
    assert all_items(local_api, ev) == []


def test_invalid_rows_do_not_count_against_remaining(local_api):
    ev = _ev(local_api, quantity=2)
    data = csv_bytes(rows(2) + [("bad", "X", "GA"), ("c@example.test", "C", "Nope")])
    body = do_import(ev, data).json()
    assert body["imported"] == 2 and len(body["errors"]) == 2


def test_imports_after_purchases_respect_remaining(local_api):
    ev = _ev(local_api, quantity=4)
    publish(local_api, ev.owner, ev.org_id, ev.event_id)
    buy_free(local_api, ev.owner, ev.event_id, ev.tt["id"], 3)
    assert_error_body(*sb(do_import(ev, csv_bytes(rows(2)))), 409, "sold_out")
    assert do_import(ev, csv_bytes(rows(1))).json()["imported"] == 1


# DOOR-IMPORT-EXPIRY: an import waits for and drains every overdue hold on the types it
# needs (as create-order does), so overdue holds never cause a false sold_out.


def _holds_in_db(db_sql, ev: Ev, count: int, *, overdue: bool, ids: list[str] | None = None) -> list[str]:
    """`count` pending orders of one unit each on ev.tt, with `held` raised to match."""
    ids = ids or [str(uuid.uuid4()) for _ in range(count)]
    values = ", ".join(f"('{checked_id(i)}')" for i in ids)
    when = "clock_timestamp() - interval '1 minute'" if overdue else "clock_timestamp() + interval '1 hour'"
    uid, eid, tt = checked_id(ev.owner.id), checked_id(ev.event_id), checked_id(ev.tt["id"])
    db_sql(
        "BEGIN; "
        f"INSERT INTO orders (id, user_id, event_id, status, total_cents, expires_at) "
        f"SELECT v.id, '{uid}', '{eid}', 'pending', 100, {when} FROM (VALUES {values}) AS v(id); "
        f"INSERT INTO order_items (order_id, ticket_type_id, quantity, unit_price_cents) "
        f"SELECT v.id, '{tt}', 1, 100 FROM (VALUES {values}) AS v(id); "
        f"UPDATE ticket_types SET held = held + {len(ids)} WHERE id = '{tt}'; "
        "COMMIT;"
    )
    return ids


def _order_statuses(db_sql, ids: list[str]) -> dict[str, int]:
    in_list = ", ".join(f"'{checked_id(i)}'" for i in ids)
    out = db_sql(f"SELECT status, count(*) FROM orders WHERE id IN ({in_list}) GROUP BY status")
    return {s: int(n) for s, n in (line.split("|") for line in out.splitlines())}


def test_db_assisted_import_drains_more_than_100_overdue_holds(local_api, db_sql):
    ev = _ev(local_api, quantity=101, price=100)
    ids = _holds_in_db(db_sql, ev, 101, overdue=True)
    reply = do_import(ev, csv_bytes(rows(101)))
    assert reply.status == 200, reply.status
    assert reply.json() == {"imported": 101, "errors": []}
    assert _order_statuses(db_sql, ids) == {"expired": 101}
    assert len(all_items(local_api, ev)) == 101
    tt = checked_id(ev.tt["id"])
    assert db_sql(f"SELECT sold, held FROM ticket_types WHERE id = '{tt}'") == "101|0"


def test_db_assisted_import_waits_for_an_overdue_hold_locked_by_another_transaction(local_api, db_sql):
    import threading
    import time

    ev = _ev(local_api, quantity=1, price=100)
    [order_id] = _holds_in_db(db_sql, ev, 1, overdue=True)
    oid = checked_id(order_id)
    holder = threading.Thread(target=db_sql, args=(
        f"BEGIN; SELECT 1 FROM orders WHERE id = '{oid}' FOR NO KEY UPDATE; "
        "SELECT pg_sleep(1.5); COMMIT;",
    ))
    holder.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:  # wait until the other transaction holds the order row
        if db_sql(
            "SELECT count(*) FROM pg_stat_activity WHERE query LIKE '%pg_sleep(1.5)%' "
            "AND state = 'active' AND pid <> pg_backend_pid()"
        ) != "0":
            break
        time.sleep(0.05)
    reply = do_import(ev, csv_bytes(rows(1)))
    holder.join()
    assert reply.status == 200, reply.status
    assert reply.json() == {"imported": 1, "errors": []}
    assert _order_statuses(db_sql, [order_id]) == {"expired": 1}


def test_db_assisted_import_still_sold_out_behind_a_live_hold(local_api, db_sql):
    ev = _ev(local_api, quantity=1, price=100)
    ids = _holds_in_db(db_sql, ev, 1, overdue=False)
    assert_error_body(*sb(do_import(ev, csv_bytes(rows(1)))), 409, "sold_out")
    assert all_items(local_api, ev) == []
    assert _order_statuses(db_sql, ids) == {"pending": 1}
    tt = checked_id(ev.tt["id"])
    assert db_sql(f"SELECT sold, held FROM ticket_types WHERE id = '{tt}'") == "0|1"


def test_concurrent_imports_never_oversell(local_api):
    from concurrent.futures import ThreadPoolExecutor

    ev = _ev(local_api, quantity=10)
    with ThreadPoolExecutor(max_workers=6) as pool:
        replies = list(pool.map(lambda i: do_import(ev, csv_bytes(rows(3, prefix=f"c{i}x"))), range(6)))
    ok = [r for r in replies if r.status == 200]
    assert len(ok) == 3
    assert all(r.status == 409 and r.json()["error"]["code"] == "sold_out"
               for r in replies if r.status != 200)
    assert len(all_items(local_api, ev)) == 9
    assert remaining(local_api, ev) == 1


# --- import: limits and malformed files ------------------------------------------------------


def test_one_thousand_rows_is_accepted(local_api):
    ev = _ev(local_api, quantity=1000)
    reply = do_import(ev, csv_bytes(rows(1000)))
    assert reply.status == 200 and reply.json()["imported"] == 1000
    assert remaining(local_api, ev) == 0


def test_one_thousand_and_one_rows_is_413(local_api):
    ev = _ev(local_api, quantity=1000)
    reply = do_import(ev, csv_bytes(rows(1001)))
    assert_error_body(*sb(reply), 413, "payload_too_large")
    assert all_items(local_api, ev) == []


def _sized_file(size: int) -> bytes:
    head = b"email,name,ticket_type\na@example.test,"
    tail = b",GA\n"
    return head + b"n" * (size - len(head) - len(tail)) + tail


def test_file_of_exactly_one_mebibyte_is_not_413(ev):
    data = _sized_file(1_048_576)
    assert len(data) == 1_048_576
    reply = do_import(ev, data)
    assert reply.status == 200  # the only row has a name over 200 characters
    assert reply.json()["imported"] == 0


def test_file_over_one_mebibyte_is_413(local_api, ev):
    data = _sized_file(1_048_577)
    assert_error_body(*sb(do_import(ev, data)), 413, "payload_too_large")
    assert local_api.send(Request("GET", "/api/health")).status == 200


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\n\n",
        b"mail,name,ticket_type\na@example.test,A,GA\n",
        b"email,name\na@example.test,A\n",
        b"email,name,ticket_type,extra\na@example.test,A,GA,x\n",
        b"email,email,name\n",
        "email,name,ticket_type\na@example.test,André,GA\n".encode("latin-1"),
        b"\xff\xfe" + "email,name,ticket_type\n".encode("utf-16-le"),
    ],
)
def test_bad_files_are_validation_error(ev, data):
    assert_error_body(*sb(do_import(ev, data)), 400, "validation_error")


def test_not_multipart_is_validation_error(ev):
    body = csv_bytes(rows(1))
    headers = {"Content-Type": "text/csv", "Content-Length": str(len(body)), **ev.owner.auth}
    reply = send_raw("POST", f"{ev.base}/attendees/import", body, headers)
    assert_error_body(*sb(reply), 400, "validation_error")


def test_missing_file_field_is_validation_error(ev):
    reply = send_multipart(f"{ev.base}/attendees/import",
                           [("csv", "a.csv", "text/csv", csv_bytes(rows(1)))], ev.owner)
    assert_error_body(*sb(reply), 400, "validation_error")


def test_db_assisted_cancelled_event_import_is_409(local_api, ev, cancel_in_db):
    cancel_in_db(ev.event_id)
    assert_error_body(*sb(do_import(ev, csv_bytes(rows(1)))), 409, "event_cancelled")


def test_db_assisted_staff_can_import_list_and_export(local_api, ev, make_staff):
    staff = register(local_api)
    make_staff(ev.org_id, staff)
    assert do_import(ev, csv_bytes(rows(1)), staff).status == 200
    assert list_page(local_api, ev, user=staff).status == 200
    assert get(f"{ev.base}/attendees.csv", staff).status == 200


# --- permissions and tenancy for all three routes ----------------------------------------------


def test_routes_need_a_token(local_api, ev):
    assert local_api.send(Request("GET", f"{ev.base}/attendees")).status == 401
    assert get(f"{ev.base}/attendees.csv").status == 401
    assert send_multipart(f"{ev.base}/attendees/import",
                          [("file", "a.csv", "text/csv", csv_bytes(rows(1)))]).status == 401


def test_non_member_and_other_org_owner_get_404(local_api, ev):
    other = _ev(local_api)
    stranger = register(local_api)
    for user in (stranger, other.owner):
        assert_error_body(*sb(list_page(local_api, ev, user=user)), 404, "not_found")
        assert_error_body(*sb(get(f"{ev.base}/attendees.csv", user)), 404, "not_found")
        assert_error_body(*sb(do_import(ev, b"garbage", user)), 404, "not_found")
    # Another org's event under this org's path is 404 too.
    path = f"/api/orgs/{ev.org_id}/events/{other.event_id}"
    assert get(f"{path}/attendees.csv", ev.owner).status == 404
    assert import_csv(ev.org_id, other.event_id, csv_bytes(rows(1)), ev.owner).status == 404


@pytest.mark.parametrize("bad", [str(uuid.uuid4()), "nope"])
def test_unknown_event_is_404(local_api, ev, bad):
    path = f"/api/orgs/{ev.org_id}/events/{bad}"
    assert local_api.send(Request("GET", f"{path}/attendees", headers=ev.owner.auth)).status == 404
    assert get(f"{path}/attendees.csv", ev.owner).status == 404


def test_precedence_404_before_400_on_list(local_api, ev):
    stranger = register(local_api)
    reply = list_page(local_api, ev, "?limit=0", user=stranger)
    assert_error_body(*sb(reply), 404, "not_found")


# --- list: pagination and search ------------------------------------------------------------


def test_pagination_walks_every_ticket_once_oldest_first(local_api):
    ev = _ev(local_api, quantity=200)
    assert do_import(ev, csv_bytes(rows(120))).json()["imported"] == 120
    first = list_page(local_api, ev).json()
    assert len(first["items"]) == 50 and first["next_cursor"]
    items = all_items(local_api, ev)
    assert [i["holder_email"] for i in items] == [f"guest{i}@example.test" for i in range(120)]
    assert len({i["id"] for i in items}) == 120
    capped = list_page(local_api, ev, "?limit=1000").json()
    assert len(capped["items"]) == 100 and capped["next_cursor"]
    small = list_page(local_api, ev, "?limit=7").json()
    assert len(small["items"]) == 7


def test_last_page_has_null_cursor(local_api, ev):
    do_import(ev, csv_bytes(rows(3)))
    body = list_page(local_api, ev, "?limit=3").json()
    assert len(body["items"]) == 3 and body["next_cursor"] is None
    assert list_page(local_api, ev).json() == {"items": body["items"], "next_cursor": None}


def test_empty_list(local_api, ev):
    assert list_page(local_api, ev).json() == {"items": [], "next_cursor": None}


@pytest.mark.parametrize("query", ["?limit=0", "?limit=-1", "?limit=abc", "?limit=1.5",
                                   "?cursor=bogus", "?cursor=abc.def"])
def test_bad_limit_or_cursor_is_400(local_api, ev, query):
    assert_error_body(*sb(list_page(local_api, ev, query)), 400, "validation_error")


def test_cursor_of_another_event_is_400(local_api, ev):
    other = _ev(local_api)
    do_import(other, csv_bytes(rows(3)))
    cursor = list_page(local_api, other, "?limit=1").json()["next_cursor"]
    assert cursor
    assert_error_body(*sb(list_page(local_api, ev, f"?cursor={cursor}")), 400, "validation_error")


def test_search_is_case_insensitive_on_name_and_email(local_api, ev):
    data = csv_bytes([
        ("alice@example.test", "Alice Smith", "GA"),
        ("bob@SMITHS.test", "Bob Jones", "GA"),
        ("carol@example.test", "Carol King", "GA"),
    ])
    do_import(ev, data)
    names = [i["holder_name"] for i in all_items(local_api, ev, "?q=smith")]
    assert names == ["Alice Smith", "Bob Jones"]
    assert [i["holder_name"] for i in all_items(local_api, ev, "?q=KING")] == ["Carol King"]
    assert all_items(local_api, ev, "?q=nobody") == []


def test_search_matches_percent_underscore_and_backslash_literally(local_api, ev):
    data = csv_bytes([
        ("p@example.test", "100% Fan", "GA"),
        ("u@example.test", "snake_case", "GA"),
        ("b@example.test", "back\\slash", "GA"),
        ("x@example.test", "Plain Name", "GA"),
    ])
    do_import(ev, data)

    def names(q: str) -> list[str]:
        from urllib.parse import quote
        return [i["holder_name"] for i in all_items(local_api, ev, f"?q={quote(q)}")]

    assert names("%") == ["100% Fan"]
    assert names("_") == ["snake_case"]
    assert names("\\") == ["back\\slash"]
    assert names("e_c") == ["snake_case"]
    assert names("0%") == ["100% Fan"]


# --- export ---------------------------------------------------------------------------------


def parse_export(reply) -> list[dict]:
    text = reply.body.decode("utf-8")
    return list(csv.DictReader(io.StringIO(text, newline="")))


def test_export_columns_headers_and_every_status(local_api, ev, db_sql):
    do_import(ev, csv_bytes(rows(3)))
    items = all_items(local_api, ev)
    db_sql(f"UPDATE tickets SET status = 'void' WHERE id = '{checked_id(items[1]['id'])}'")
    db_sql("UPDATE tickets SET status = 'checked_in', checked_in_at = '2027-06-01T23:30:05Z' "
           f"WHERE id = '{checked_id(items[2]['id'])}'")
    reply = get(f"{ev.base}/attendees.csv", ev.owner)
    assert reply.status == 200
    assert reply.headers["content-type"] == "text/csv; charset=utf-8"
    assert reply.headers["content-disposition"] == 'attachment; filename="attendees.csv"'
    assert reply.body.split(b"\r\n")[0] == b"ticket_id,email,name,ticket_type,seat,status,checked_in_at"
    records = parse_export(reply)
    assert [r["ticket_id"] for r in records] == [i["id"] for i in items]
    assert [r["status"] for r in records] == ["valid", "void", "checked_in"]
    assert records[0]["checked_in_at"] == ""
    assert records[2]["checked_in_at"] == "2027-06-01T23:30:05Z"
    assert {r["ticket_type"] for r in records} == {"GA"}
    assert records[0]["email"] == "guest0@example.test" and records[0]["name"] == "Guest 0"


def test_export_of_an_event_without_tickets_is_just_the_header(ev):
    reply = get(f"{ev.base}/attendees.csv", ev.owner)
    assert reply.status == 200
    assert reply.body == b"ticket_id,email,name,ticket_type,seat,status,checked_in_at\r\n"


def test_export_neutralizes_formulas_and_quotes_specials(local_api, ev):
    dangerous = [
        "=HYPERLINK(\"http://evil.test\",\"x\")",
        "+SUM(1,2)",
        "-2+3",
        "@cmd",
        "\tTabbed",
        "Doe, Jane",
        "Line \"quoted\"",
    ]
    data = ("email,name,ticket_type\n" + "".join(
        f"n{i}@example.test,\"{name.replace(chr(34), chr(34) * 2)}\",GA\n"
        for i, name in enumerate(dangerous)
    )).encode()
    body = do_import(ev, data).json()
    # The tab-led name is trimmed on import ("Tabbed"); everything else is kept as typed.
    assert body == {"imported": len(dangerous), "errors": []}
    records = parse_export(get(f"{ev.base}/attendees.csv", ev.owner))
    names = [r["name"] for r in records]
    assert names == [
        "'=HYPERLINK(\"http://evil.test\",\"x\")",
        "'+SUM(1,2)",
        "'-2+3",
        "'@cmd",
        "Tabbed",
        "Doe, Jane",
        "Line \"quoted\"",
    ]
    for r in records:
        for value in r.values():
            assert not value.startswith(("=", "+", "-", "@", "\t", "\r"))


def test_db_assisted_export_neutralizes_cells_written_by_other_paths(local_api, ev, db_sql):
    do_import(ev, csv_bytes(rows(2)))
    items = all_items(local_api, ev)
    # A name with a leading tab or CR, and a multi-line name, as a purchase path could store.
    db_sql(f"UPDATE tickets SET holder_name = E'\\tTAB', holder_email = E'=x@example.test' "
           f"WHERE id = '{checked_id(items[0]['id'])}'")
    db_sql(f"UPDATE tickets SET holder_name = E'\\rCR\\nsecond line' "
           f"WHERE id = '{checked_id(items[1]['id'])}'")
    records = parse_export(get(f"{ev.base}/attendees.csv", ev.owner))
    assert records[0]["name"] == "'\tTAB"
    assert records[0]["email"] == "'=x@example.test"
    assert records[1]["name"] == "'\rCR\nsecond line"


def test_cursor_from_one_query_is_refused_on_another(local_api, ev):
    do_import(ev, csv_bytes(rows(5)))
    cursor = list_page(local_api, ev, "?q=guest&limit=2").json()["next_cursor"]
    assert cursor
    assert list_page(local_api, ev, f"?q=guest&limit=2&cursor={cursor}").status == 200
    assert_error_body(*sb(list_page(local_api, ev, f"?q=other&cursor={cursor}")), 400, "validation_error")
    assert_error_body(*sb(list_page(local_api, ev, f"?cursor={cursor}")), 400, "validation_error")


def test_q_with_control_characters_or_too_long_is_400(local_api, ev):
    assert_error_body(*sb(list_page(local_api, ev, "?q=%00")), 400, "validation_error")
    assert_error_body(*sb(list_page(local_api, ev, "?q=" + "a" * 201)), 400, "validation_error")


def test_db_assisted_removed_member_gets_404_on_list_and_export(local_api, ev, make_staff, db_sql):
    staff = register(local_api)
    make_staff(ev.org_id, staff)
    do_import(ev, csv_bytes(rows(2)))
    assert list_page(local_api, ev, user=staff).status == 200
    db_sql(f"DELETE FROM memberships WHERE org_id = '{checked_id(ev.org_id)}' "
           f"AND user_id = '{checked_id(staff.id)}'")
    assert_error_body(*sb(list_page(local_api, ev, user=staff)), 404, "not_found")
    assert_error_body(*sb(get(f"{ev.base}/attendees.csv", staff)), 404, "not_found")


def test_export_neutralizes_a_formula_behind_leading_whitespace_or_a_bom(local_api, ev):
    publish(local_api, ev.owner, ev.org_id, ev.event_id)
    buyer = register(local_api, name=" =1+1")  # registration keeps the name as typed
    buy_free(local_api, buyer, ev.event_id, ev.tt["id"])
    data = "email,name,ticket_type\nbom@example.test,﻿=1+1,GA\n".encode()
    assert do_import(ev, data).json() == {"imported": 1, "errors": []}
    names = sorted(r["name"] for r in parse_export(get(f"{ev.base}/attendees.csv", ev.owner)))
    assert names == sorted(["' =1+1", "'﻿=1+1"])
