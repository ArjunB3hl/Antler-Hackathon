"""app.login_limit: the one blocking decision and Retry-After. No running stack needed."""

from __future__ import annotations

from app.login_limit import (
    LOGIN_FAILURE_LIMIT,
    LOGIN_WINDOW_SECONDS,
    is_blocked,
    retry_after_seconds,
)


def test_constants():
    assert LOGIN_FAILURE_LIMIT == 10
    assert LOGIN_WINDOW_SECONDS == 60


def test_ten_failures_block_the_eleventh_attempt():
    assert [is_blocked(n) for n in range(12)] == [False] * 10 + [True, True]


def test_retry_after_waits_for_the_oldest_counted_row():
    left = [0.2, 5.0, 9.5, 10, 11, 12, 13, 14, 15, 16]  # oldest first, ten rows
    assert retry_after_seconds(left) == 1  # 0.2 rounds up to 1
    assert retry_after_seconds([30.01] + left[1:]) == 31
    assert retry_after_seconds([59.0] * 10) == 59


def test_retry_after_with_more_rows_than_the_limit():
    # Twelve rows (not reachable with the current writer, but defined): the block lifts when
    # the third oldest leaves, i.e. when nine remain.
    left = [1, 2, 3.5] + [40] * 9
    assert retry_after_seconds(left) == 4


def test_retry_after_is_at_least_one():
    assert retry_after_seconds([0.0] * 10) == 1
    assert retry_after_seconds([-0.5] * 10) == 1
    assert retry_after_seconds([]) == 1
