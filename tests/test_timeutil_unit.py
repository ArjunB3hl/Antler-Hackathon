"""app.timeutil: local-time conversion and timestamp parsing. No running stack needed."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.timeutil import (
    TimeInputError,
    event_instants,
    is_known_zone,
    local_to_utc,
    parse_instant,
    parse_local,
)

UTC = timezone.utc


def test_normal_conversion_uses_the_zone_offset():
    # March 20, 2027 is after the jump: Toronto is on EDT (UTC-4).
    assert local_to_utc(parse_local("2027-03-20T10:00"), "America/Toronto") == datetime(
        2027, 3, 20, 14, 0, tzinfo=UTC
    )
    # January: EST (UTC-5).
    assert local_to_utc(parse_local("2027-01-15T10:00:30"), "America/Toronto") == datetime(
        2027, 1, 15, 15, 0, 30, tzinfo=UTC
    )


def test_dst_gap_is_invalid_local_time():
    with pytest.raises(TimeInputError) as caught:
        local_to_utc(parse_local("2027-03-14T02:30"), "America/Toronto")
    assert caught.value.code == "invalid_local_time"


def test_times_beside_the_gap_are_valid():
    assert local_to_utc(parse_local("2027-03-14T01:59"), "America/Toronto") == datetime(
        2027, 3, 14, 6, 59, tzinfo=UTC
    )
    assert local_to_utc(parse_local("2027-03-14T03:00"), "America/Toronto") == datetime(
        2027, 3, 14, 7, 0, tzinfo=UTC
    )


def test_ambiguous_fall_back_time_resolves_to_the_earlier_instant():
    # 01:30 on Nov 7, 2027 happens twice in Toronto: EDT (05:30Z) and then EST (06:30Z).
    assert local_to_utc(parse_local("2027-11-07T01:30"), "America/Toronto") == datetime(
        2027, 11, 7, 5, 30, tzinfo=UTC
    )


@pytest.mark.parametrize(
    "zone", ["Mars/Olympus", "america/toronto", "", "../etc/passwd", "America/Toronto ", "EST5EDT\n"]
)
def test_unknown_zone_is_rejected(zone):
    assert not is_known_zone(zone)
    with pytest.raises(TimeInputError) as caught:
        local_to_utc(parse_local("2027-01-01T10:00"), zone)
    assert caught.value.code == "validation_error"


def test_known_zones_include_common_names():
    assert is_known_zone("America/Toronto")
    assert is_known_zone("UTC")
    assert is_known_zone("Asia/Kolkata")


@pytest.mark.parametrize(
    "text",
    [
        "2027-03-14",
        "2027-03-14T10",
        "2027-03-14 10:00",
        "2027-03-14T10:00Z",
        "2027-03-14T10:00:00+01:00",
        "2027-03-14T10:00:00.5",
        "2027-02-30T10:00",
        "2027-13-01T10:00",
        "2027-03-14T24:00",
        "2027-03-14T10:60",
        "0000-01-01T00:00",
        "２０２７-03-14T10:00",
        "2027-03-14T10:00\n",
        "",
    ],
)
def test_bad_local_formats_are_rejected(text):
    with pytest.raises(ValueError):
        parse_local(text)


def test_out_of_range_conversion_is_a_validation_error_not_a_crash():
    with pytest.raises(TimeInputError) as caught:
        local_to_utc(parse_local("0001-01-01T00:00"), "Asia/Tokyo")
    assert caught.value.code == "validation_error"
    with pytest.raises(TimeInputError) as caught:
        local_to_utc(parse_local("9999-12-31T23:00"), "America/Toronto")
    assert caught.value.code == "validation_error"


def test_event_instants_requires_end_after_start():
    with pytest.raises(TimeInputError) as caught:
        event_instants("America/Toronto", "2027-01-01T10:00", "2027-01-01T10:00")
    assert caught.value.code == "validation_error"
    start, end = event_instants("America/Toronto", "2027-01-01T10:00", "2027-01-01T10:01")
    assert end > start


def test_parse_instant_normalises_offsets_to_utc():
    assert parse_instant("2027-03-14T10:00:00Z") == datetime(2027, 3, 14, 10, tzinfo=UTC)
    assert parse_instant("2027-03-14T10:00Z") == datetime(2027, 3, 14, 10, tzinfo=UTC)
    assert parse_instant("2027-03-14T10:00:00-04:00") == datetime(2027, 3, 14, 14, tzinfo=UTC)
    assert parse_instant("2027-03-14T10:00:00.999+00:00") == datetime(2027, 3, 14, 10, tzinfo=UTC)


@pytest.mark.parametrize(
    "text",
    [
        "2027-03-14T10:00:00",
        "2027-03-14",
        "2027-03-14T10:00:00+24:00",
        "2027-03-14T10:00:00+0100",
        "2027-02-30T10:00:00Z",
        "2027-03-14T10:00:00z",
        "tomorrow",
        "2027-03-14T10:00:00Z\n",
    ],
)
def test_parse_instant_rejects_timestamps_without_zone_or_malformed(text):
    with pytest.raises(ValueError):
        parse_instant(text)
