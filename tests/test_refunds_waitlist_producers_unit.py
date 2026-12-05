"""Static check (no stack): every record_event call in the refunds-waitlist modules passes
`ticketing_event_id` (Addendum A, contract T6), so webhook recipients can be chosen by event."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1] / "app"
PRODUCERS = {"refunds.py": 1, "waitlist.py": 1, "event_cancel.py": 2}


@pytest.mark.parametrize("module", sorted(PRODUCERS))
def test_every_record_event_call_passes_the_ticketing_event_id(module):
    tree = ast.parse((APP / module).read_text(encoding="utf-8"))
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "record_event"
    ]
    assert len(calls) == PRODUCERS[module]
    for call in calls:
        assert "ticketing_event_id" in {kw.arg for kw in call.keywords}
