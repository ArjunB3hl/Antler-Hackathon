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


def test_export_written_in_batches_is_byte_for_byte_one_export():
    from app.csvio import export_csv, export_header_bytes, export_rows_bytes

    rows = [(f"id{i}", f"e{i}@example.test", n, "GA", "", "valid", "")
            for i, n in enumerate(["Doe, Jane", 'Say "hi"', "=1+1", " -2", "multi\nline", "Ünï"])]
    batched = export_header_bytes() + export_rows_bytes(rows[:4]) + export_rows_bytes(rows[4:])
    assert batched == export_csv(rows).encode("utf-8")
    assert export_header_bytes() == b"ticket_id,email,name,ticket_type,seat,status,checked_in_at\r\n"


def test_a_mebibyte_of_newlines_is_refused_without_building_a_list_of_rows():
    import time
    import tracemalloc

    import pytest

    from app.csvio import MAX_IMPORT_BYTES, parse_import
    from app.errors import ApiError

    data = b"\n" * MAX_IMPORT_BYTES
    tracemalloc.start()
    started = time.perf_counter()
    with pytest.raises(ApiError) as refused:
        parse_import(data)
    elapsed = time.perf_counter() - started
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert (refused.value.status_code, refused.value.code) == (400, "validation_error")
    assert peak < 8 * MAX_IMPORT_BYTES  # was about 69 MiB when every row was kept
    assert elapsed < 5.0


def test_too_many_rows_and_a_wrong_header_keep_their_answers():
    import pytest

    from app.csvio import MAX_IMPORT_ROWS, parse_import
    from app.errors import ApiError

    many = ("email,name,ticket_type\n" + "a@example.test,A,GA\n" * (MAX_IMPORT_ROWS + 1)).encode()
    with pytest.raises(ApiError) as too_many:
        parse_import(many)
    assert (too_many.value.status_code, too_many.value.code) == (413, "payload_too_large")
    wrong = ("email,name\n" + "a@example.test,A\n" * (MAX_IMPORT_ROWS + 5)).encode()
    with pytest.raises(ApiError) as bad_header:
        parse_import(wrong)
    assert bad_header.value.status_code == 400 and "header" in str(bad_header.value.message)
    exact = ("\n\nemail,name,ticket_type\n\n" + "a@example.test,A,GA\n" * MAX_IMPORT_ROWS).encode()
    assert len(parse_import(exact).rows) == MAX_IMPORT_ROWS
