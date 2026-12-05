"""The login rate-limit policy, in one place. Standard library only.

"More than 10 failed logins for one email within 60 seconds returns 429 for that
email until the window passes, even with the right password." Which attempt is
the first 429 is decided by `is_blocked` alone (Arjun's O1: after ten completed
failures inside the rolling window, attempt eleven is 429 whatever the password).
Only completed credential mismatches are recorded (app/routes/auth.py).
"""

from __future__ import annotations

import math
from collections.abc import Sequence

LOGIN_FAILURE_LIMIT = 10
LOGIN_WINDOW_SECONDS = 60


def is_blocked(failures_in_window: int) -> bool:
    """True when the next attempt must be refused with 429 before any password check."""
    return failures_in_window >= LOGIN_FAILURE_LIMIT


def retry_after_seconds(seconds_until_expiry: Sequence[float]) -> int:
    """Whole seconds until enough failures leave the window for an attempt to be allowed.

    `seconds_until_expiry` holds, oldest first, how long each failure in the
    window has left before it ages out. The block lifts when the count drops
    below the limit, i.e. when the (count - limit + 1)-th oldest leaves. At least 1.
    """
    count = len(seconds_until_expiry)
    if count < LOGIN_FAILURE_LIMIT:
        return 1
    remaining = seconds_until_expiry[count - LOGIN_FAILURE_LIMIT]
    return max(1, math.ceil(remaining))
