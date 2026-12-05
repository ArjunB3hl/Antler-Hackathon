"""Unit tests for the pure parts of app.webhooks.events (no stack needed)."""

from __future__ import annotations

import asyncio
import copy
import json
import sys
import types
from datetime import datetime, timedelta, timezone

import pytest

from app.webhooks import events
from app.webhooks.events import EVENT_TYPES, build_event_body, record_event, without_codes


def test_event_types_are_the_spec_list():
    assert EVENT_TYPES == (
        "order.paid", "order.refunded", "ticket.checked_in", "waitlist.promoted", "event.cancelled",
        "ticket.transferred",  # Addendum B
    )


def test_ticket_transferred_body_keeps_emails_and_drops_the_rotated_code():
    ticket = {"id": "t1", "seat": "A-1", "transfer_count": 1, "code": "rotated-secret-code",
              "holder_email": "new@example.test", "price_paid_cents": 1200, "fee_cents": 100}
    data = {"ticket": ticket, "from_email": "old@example.test", "to_email": "new@example.test"}
    body = build_event_body("e1", events.TICKET_TRANSFERRED, datetime.now(timezone.utc), data)
    parsed = json.loads(body)
    assert parsed["type"] == "ticket.transferred"
    assert parsed["data"]["from_email"] == "old@example.test"
    assert parsed["data"]["to_email"] == "new@example.test"
    expected_ticket = {k: v for k, v in ticket.items() if k != "code"}
    assert parsed["data"]["ticket"] == expected_ticket  # every other field kept, unchanged
    code_present = "rotated-secret-code" in body or _has_code_key(parsed)
    assert not code_present, "the rotated code must not be in the body"
    assert data["ticket"]["code"] == "rotated-secret-code"  # the caller's dict is untouched


def test_new_addendum_b_fields_pass_through_unchanged():
    """Body building is field-agnostic: new order and ticket fields are kept as given."""
    order = {"id": "o", "subtotal_cents": 2000, "discount_cents": 200, "fees_cents": 150,
             "tax_cents": 234, "promo_code": "SPRING", "tickets": [
                 {"id": "t", "code": "c", "price_paid_cents": 1800, "fee_cents": 150, "tax_cents": 234,
                  "refunded_cents": 0, "seat": None, "transfer_count": 0}]}
    parsed = json.loads(build_event_body("e", "order.paid", datetime.now(timezone.utc), {"order": order}))
    expected = copy.deepcopy(order)
    del expected["tickets"][0]["code"]
    assert parsed["data"]["order"] == expected


def _has_code_key(value) -> bool:
    if isinstance(value, dict):
        return "code" in value or any(_has_code_key(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_code_key(v) for v in value)
    return False


def test_without_codes_removes_code_at_every_depth_and_copies():
    data = {
        "order": {"id": "o1", "code": "x", "tickets": [{"id": "t1", "code": "secret-1"},
                                                        {"id": "t2", "code": "secret-2"}]},
        "ticket": {"id": "t3", "code": "secret-3", "nested": ({"code": "y", "keep": 1},)},
        "codes": ["kept, the key is not `code`"],
    }
    before = copy.deepcopy(data)
    cleaned = without_codes(data)
    assert data == before, "the caller's dict must not change"
    assert not _has_code_key(cleaned)
    assert cleaned["order"]["tickets"] == [{"id": "t1"}, {"id": "t2"}]
    assert cleaned["ticket"]["nested"] == [{"keep": 1}]
    assert cleaned["codes"] == ["kept, the key is not `code`"]


def test_body_has_exactly_four_keys_in_order_and_is_compact_ascii():
    created = datetime(2026, 12, 5, 17, 1, 2, 345678, tzinfo=timezone(timedelta(hours=-5)))
    body = build_event_body("e1", "order.paid", created, {"order": {"name": "Café", "code": "c"}})
    assert body.isascii()
    assert ", " not in body and ": " not in body
    parsed = json.loads(body)
    assert list(parsed) == ["id", "type", "created_at", "data"]
    assert parsed["id"] == "e1"
    assert parsed["type"] == "order.paid"
    assert parsed["created_at"] == "2026-12-05T22:01:02Z"
    assert parsed["data"] == {"order": {"name": "Café"}}


def test_body_is_deterministic_for_the_same_input():
    created = datetime(2026, 12, 5, tzinfo=timezone.utc)
    data = {"order": {"id": "o", "total_cents": 100}}
    assert build_event_body("e", "order.paid", created, data) == build_event_body(
        "e", "order.paid", created, data
    )


@pytest.mark.parametrize("bad", [float("nan"), object(), datetime.now(timezone.utc)])
def test_body_refuses_values_json_cannot_represent(bad):
    with pytest.raises((TypeError, ValueError)):
        build_event_body("e", "order.paid", datetime.now(timezone.utc), {"x": bad})


class _RecordingConn:
    """Stands in for a psycopg connection; records statements, holds an open transaction."""

    class _Info:
        transaction_status = 2  # PQTRANS_INTRANS

    class _Cursor:
        def __init__(self, rows):
            self.rows = rows

        async def fetchall(self):
            return list(self.rows)

        async def fetchone(self):
            return self.rows[0] if self.rows else None

    def __init__(self, status: int = 2, replies: dict[str, list] | None = None) -> None:
        self.statements: list[tuple[str, tuple]] = []
        self.info = self._Info()
        self.info.transaction_status = status
        self.replies = replies or {}  # first matching SQL fragment -> rows

    async def execute(self, sql, params=()):
        self.statements.append((sql, params))
        for fragment, rows in self.replies.items():
            if fragment in sql:
                return self._Cursor(rows)
        return self._Cursor([])


def test_unknown_type_raises_before_any_sql():
    conn = _RecordingConn()
    with pytest.raises(ValueError):
        asyncio.run(record_event(conn, org_id="o", event_type="order.created", data={}))
    assert conn.statements == []


def test_non_dict_data_raises_before_any_sql():
    conn = _RecordingConn()
    with pytest.raises(ValueError):
        asyncio.run(record_event(conn, org_id="o", event_type="order.paid", data=[]))
    assert conn.statements == []


@pytest.mark.parametrize("status", [0, 1, 3])
def test_refuses_to_run_outside_an_open_transaction(status):
    conn = _RecordingConn(status)
    with pytest.raises(RuntimeError):
        asyncio.run(record_event(conn, org_id="o", event_type="order.paid", data={}))
    assert conn.statements == []


def test_writes_one_event_then_one_fan_out_with_the_serialized_body():
    conn = _RecordingConn()
    data = {"order": {"id": "o1", "tickets": [{"id": "t1", "code": "c"}]}}
    before = copy.deepcopy(data)
    asyncio.run(record_event(conn, org_id="org-1", event_type="order.paid", data=data))
    assert data == before
    assert len(conn.statements) == 2
    (insert_sql, insert_params), (fan_sql, fan_params) = conn.statements
    assert "INSERT INTO webhook_events" in insert_sql
    event_id, org_id, event_type, body, created_at, ticketing_event_id = insert_params
    assert (org_id, event_type, ticketing_event_id) == ("org-1", "order.paid", None)
    parsed = json.loads(body)
    assert parsed["id"] == event_id
    assert parsed["data"] == {"order": {"id": "o1", "tickets": [{"id": "t1"}]}}
    assert created_at.microsecond == 0
    assert "INSERT INTO webhook_deliveries" in fan_sql and "deleted_at IS NULL" in fan_sql
    assert "created_as = 'owner'" in fan_sql  # no ticketed event: owner-created webhooks only
    assert "created_as = 'lead'" not in fan_sql
    assert fan_params == (event_id, "org-1", "order.paid")


# --- Addendum A: recipients ------------------------------------------------------------

LEAD_CREATORS = "SELECT DISTINCT w.created_by"
EVENT_TEAM = "SELECT team_id FROM events"
OWNERS = "FROM memberships"
LEAD_FAN_OUT = "w.created_by = ANY"


@pytest.fixture
def fake_teams(monkeypatch):
    """Stands in for app.teams (identity-events area): lead_user_ids per team id."""
    leads: dict[str, set[str]] = {}
    calls: list[str | None] = []

    async def lead_user_ids(conn, team_id):
        calls.append(team_id)
        return frozenset(leads.get(team_id, set())) if team_id else frozenset()

    module = types.ModuleType("app.teams")
    module.lead_user_ids = lead_user_ids
    monkeypatch.setitem(sys.modules, "app.teams", module)
    return leads, calls


def _record(conn, ticketing_event_id="ev-1"):
    asyncio.run(record_event(conn, org_id="org-1", event_type="order.paid",
                             data={"order": {"id": "o"}}, ticketing_event_id=ticketing_event_id))


def _lead_fan_out(conn):
    hits = [params for sql, params in conn.statements if LEAD_FAN_OUT in sql]
    assert len(hits) <= 1
    return hits[0] if hits else None


def test_ticketing_event_id_is_stored_with_the_event(fake_teams):
    conn = _RecordingConn()
    _record(conn, "ev-42")
    insert_sql, insert_params = conn.statements[0]
    assert "ticketing_event_id" in insert_sql and insert_params[-1] == "ev-42"
    assert insert_params[0] != "ev-42"  # the notification id is separate


def test_no_lead_webhooks_costs_one_statement_after_the_event(fake_teams):
    _, calls = fake_teams
    conn = _RecordingConn()
    _record(conn)
    assert len(conn.statements) == 2  # event insert; owner fan-out + lead-creator probe
    assert "created_as = 'owner'" in conn.statements[1][0] and LEAD_CREATORS in conn.statements[1][0]
    assert calls == []  # no team lookup


def test_lead_webhook_on_event_without_team_gets_nothing(fake_teams):
    _, calls = fake_teams
    conn = _RecordingConn(replies={LEAD_CREATORS: [("lead-a",)], EVENT_TEAM: [(None,)]})
    _record(conn)
    assert _lead_fan_out(conn) is None and calls == []


def test_lead_webhook_on_event_of_another_org_gets_nothing(fake_teams):
    conn = _RecordingConn(replies={LEAD_CREATORS: [("lead-a",)], EVENT_TEAM: []})
    _record(conn)
    assert _lead_fan_out(conn) is None
    team_sql, team_params = next((q, p) for q, p in conn.statements if EVENT_TEAM in q)
    assert team_params == ("ev-1", "org-1")  # scoped to the producing org


def test_only_creators_who_lead_the_event_are_chosen(fake_teams):
    leads, calls = fake_teams
    leads["team-t"] = {"lead-a", "someone-else"}
    conn = _RecordingConn(replies={LEAD_CREATORS: [("lead-a",), ("lead-b",)],
                                   EVENT_TEAM: [("team-t",)], OWNERS: []})
    _record(conn)
    assert calls == ["team-t"]
    event_id, org_id, chosen, event_type = _lead_fan_out(conn)
    assert (org_id, chosen, event_type) == ("org-1", ["lead-a"], "order.paid")
    assert event_id == conn.statements[0][1][0]


def test_creator_who_is_now_an_org_owner_leads_a_teamed_event(fake_teams):
    leads, _ = fake_teams
    leads["team-t"] = set()
    conn = _RecordingConn(replies={LEAD_CREATORS: [("lead-b",)], EVENT_TEAM: [("team-t",)],
                                   OWNERS: [("lead-b",)]})
    _record(conn)
    assert _lead_fan_out(conn)[2] == ["lead-b"]


def test_no_creator_leads_means_no_lead_fan_out(fake_teams):
    leads, _ = fake_teams
    leads["team-t"] = {"other"}
    conn = _RecordingConn(replies={LEAD_CREATORS: [("lead-a",)], EVENT_TEAM: [("team-t",)], OWNERS: []})
    _record(conn)
    assert _lead_fan_out(conn) is None


@pytest.mark.parametrize("bad", ["", 42, ["ev"], b"ev"])
def test_bad_ticketing_event_id_raises_before_any_sql(bad):
    conn = _RecordingConn()
    with pytest.raises(ValueError):
        asyncio.run(record_event(conn, org_id="o", event_type="order.paid", data={},
                                 ticketing_event_id=bad))
    assert conn.statements == []


def test_ticketing_event_id_is_keyword_only():
    with pytest.raises(TypeError):
        asyncio.run(record_event(_RecordingConn(), "o", "order.paid", {}, "ev"))  # type: ignore[misc]


def test_module_imports_no_database_driver():
    assert "psycopg" not in vars(events)
