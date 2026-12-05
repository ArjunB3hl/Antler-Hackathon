"""Unit tests for the pure parts of app.webhooks.events (no stack needed)."""

from __future__ import annotations

import asyncio
import copy
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.webhooks import events
from app.webhooks.events import EVENT_TYPES, build_event_body, record_event, without_codes


def test_event_types_are_the_spec_list():
    assert EVENT_TYPES == (
        "order.paid", "order.refunded", "ticket.checked_in", "waitlist.promoted", "event.cancelled",
    )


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

    def __init__(self, status: int = 2) -> None:
        self.statements: list[tuple[str, tuple]] = []
        self.info = self._Info()
        self.info.transaction_status = status

    async def execute(self, sql, params=()):
        self.statements.append((sql, params))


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
    event_id, org_id, event_type, body, created_at = insert_params
    assert (org_id, event_type) == ("org-1", "order.paid")
    parsed = json.loads(body)
    assert parsed["id"] == event_id
    assert parsed["data"] == {"order": {"id": "o1", "tickets": [{"id": "t1"}]}}
    assert created_at.microsecond == 0
    assert "INSERT INTO webhook_deliveries" in fan_sql and "deleted_at IS NULL" in fan_sql
    assert fan_params == (event_id, "org-1", "order.paid")


def test_ticketing_event_id_is_accepted_and_changes_nothing_yet():
    with_id, without = _RecordingConn(), _RecordingConn()
    asyncio.run(record_event(with_id, org_id="org-1", event_type="order.paid", data={},
                             ticketing_event_id="ev-42"))
    asyncio.run(record_event(without, org_id="org-1", event_type="order.paid", data={}))
    assert [sql for sql, _ in with_id.statements] == [sql for sql, _ in without.statements]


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
