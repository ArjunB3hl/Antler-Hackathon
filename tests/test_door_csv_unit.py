"""Unit tests for app/csvio.py (no server needed)."""

from __future__ import annotations

import app.routes  # noqa: F401  (load order the app uses; csvio imports app.routes.auth)
from app.csvio import safe_cell

PADDED_FORMULAS = [
    " =1+1",
    " +1+1",
    " -1+1",
    " @SUM(1,1)",
    " =1+1",  # no-break space
    "﻿=1+1",  # byte order mark (a Unicode format character)
]


def test_formulas_behind_whitespace_or_format_characters_are_neutralized():
    for value in PADDED_FORMULAS:
        assert safe_cell(value) == "'" + value, repr(value)


def test_cells_neutralized_before_are_unchanged_and_plain_cells_stay_as_typed():
    for value in ("=1+1", "+1", "-2+3", "@cmd", "\tx", "\rx"):
        assert safe_cell(value) == "'" + value, repr(value)
    for value in ("Jane Doe", " Jane", "﻿Jane", "A-12", "", "   "):  # controls
        assert safe_cell(value) == value, repr(value)
