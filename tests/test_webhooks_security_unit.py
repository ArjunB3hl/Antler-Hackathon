"""Security audit regressions for the webhook lane (unit, no stack needed)."""

from __future__ import annotations

import pytest

pytest.importorskip("psycopg")

from app import config  # noqa: E402
from app.webhooks import delivery  # noqa: E402


def test_finding_23_lease_outlasts_resolve_send_and_pool_wait():
    budget = 2.0 + delivery.SEND_TIMEOUT_SECONDS + delivery.POOL_WAIT_SECONDS
    assert delivery.LEASE_SECONDS > budget


def test_finding_23_retry_base_is_bounded_and_defaults_unchanged():
    read = lambda raw: config._positive_number(  # noqa: E731
        {"X": raw}, "X", default=2, maximum=config.MAX_WEBHOOK_RETRY_BASE_SECONDS)
    assert read("") == 2 and read("0.5") == 0.5 and read("86400") == 86400
    for bad in ("1e20", "86401", "inf", "nan", "0", "-1", "abc"):
        with pytest.raises(config.ConfigError):
            read(bad)


def test_finding_29_ipv4_mapped_range_is_listed_explicitly():
    import ipaddress

    from app.webhooks import urlpolicy
    assert ipaddress.ip_network("::ffff:0:0/96") in urlpolicy._BLOCKED_V6
