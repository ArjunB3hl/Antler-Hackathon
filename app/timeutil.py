"""Time-zone and timestamp rules for events and ticket types. Standard library only.

Local wall-clock times (`starts_at_local`, `ends_at_local`) are interpreted in an
IANA zone and converted to UTC:
- the zone must be an exact member of `zoneinfo.available_timezones()`; an
  unchecked string never reaches `ZoneInfo`;
- the text must be `YYYY-MM-DDTHH:MM` or `YYYY-MM-DDTHH:MM:SS`, no offset;
- a time that does not exist (DST jump forward) is `invalid_local_time`;
- a time that occurs twice (DST fall back) resolves to the EARLIER instant (fold=0).

UTC timestamps (`sales_start`, `sales_end`) must carry `Z` or an explicit offset.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, available_timezones

# Computed once per process. Membership is exact and case-sensitive.
KNOWN_ZONES: frozenset[str] = frozenset(available_timezones())

_LOCAL = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2})(?::([0-9]{2}))?")
_INSTANT = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:\.([0-9]{1,6}))?)?"
    r"(Z|[+-][0-9]{2}:[0-9]{2})"
)


class TimeInputError(ValueError):
    """A time value was rejected. `code` is the API error code to answer with."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def is_known_zone(name: str) -> bool:
    return name in KNOWN_ZONES


def parse_local(text: str) -> datetime:
    """Parse a wall-clock time with no offset into a naive datetime, or raise ValueError."""
    match = _LOCAL.fullmatch(text)
    if match is None:
        raise ValueError("must look like 2027-03-14T10:00 or 2027-03-14T10:00:00, with no offset")
    year, month, day, hour, minute, second = match.groups()
    try:
        return datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second or 0)
        )
    except ValueError:
        raise ValueError("is not a real calendar date and time") from None


def local_to_utc(local: datetime, zone_name: str) -> datetime:
    """Convert a naive wall-clock time in `zone_name` to an aware UTC datetime.

    Raises TimeInputError("invalid_local_time") for a time skipped by a DST jump,
    and TimeInputError("validation_error") for an unknown zone or a time that
    falls outside the representable range.
    """
    if not is_known_zone(zone_name):
        raise TimeInputError("validation_error", "timezone must be a known IANA time zone")
    zone = ZoneInfo(zone_name)
    try:
        aware = local.replace(tzinfo=zone, fold=0)  # fold=0: the earlier of two occurrences
        utc = aware.astimezone(timezone.utc)
        round_trip = utc.astimezone(zone).replace(tzinfo=None)
    except OverflowError:
        raise TimeInputError("validation_error", "local time is out of range") from None
    if round_trip != local:
        raise TimeInputError(
            "invalid_local_time", "local time does not exist in this time zone (DST gap)"
        )
    return utc


def event_instants(zone_name: str, starts_local: str, ends_local: str) -> tuple[datetime, datetime]:
    """Resolve both local times of an event to UTC and check ends_at > starts_at.

    The local strings must already have passed `parse_local` (the request model does that).
    """
    starts_at = local_to_utc(parse_local(starts_local), zone_name)
    ends_at = local_to_utc(parse_local(ends_local), zone_name)
    if ends_at <= starts_at:
        raise TimeInputError("validation_error", "ends_at must be after starts_at")
    return starts_at, ends_at


def parse_instant(text: str) -> datetime:
    """Parse an ISO 8601 timestamp that carries `Z` or an explicit offset, normalised to UTC.

    Fractional seconds are accepted and dropped, so the stored value is exactly the
    whole-second value every response shows. Raises ValueError otherwise.
    """
    match = _INSTANT.fullmatch(text)
    if match is None:
        raise ValueError(
            "must be an ISO 8601 timestamp with Z or an offset, like 2027-03-14T10:00:00Z"
        )
    year, month, day, hour, minute, second, _fraction, offset = match.groups()
    try:
        if offset == "Z":
            tz = timezone.utc
        else:
            sign = 1 if offset[0] == "+" else -1
            hours, minutes = int(offset[1:3]), int(offset[4:6])
            if hours > 23 or minutes > 59:
                raise ValueError("bad offset")
            tz = timezone(sign * timedelta(hours=hours, minutes=minutes))
        value = datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second or 0), tzinfo=tz
        )
        return value.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ValueError("is not a real timestamp") from None
