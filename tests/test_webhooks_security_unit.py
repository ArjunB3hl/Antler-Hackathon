"""Security audit regressions for the webhook lane (unit, no stack needed)."""

from __future__ import annotations

import pytest

from app import config
from app.webhooks import delivery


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


def test_finding_22_bad_scoped_ipv6_and_dead_first_address_fall_through_to_the_next():
    import ipaddress
    import socket
    import time

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    port = listener.getsockname()[1]
    try:
        # A zone name that does not exist: before the fix a TypeError aborted the loop.
        addresses = [ipaddress.ip_address("fe80::1%nosuchzone0"), ipaddress.ip_address("127.0.0.1")]
        sock = delivery._connect(addresses, port, time.monotonic() + 5.0)
        assert sock.getpeername()[1] == port
        sock.close()
        # An unroutable first address no longer uses the whole 5 s budget.
        start = time.monotonic()
        addresses = [ipaddress.ip_address("10.255.255.1"), ipaddress.ip_address("127.0.0.1")]
        sock = delivery._connect(addresses, port, time.monotonic() + 5.0)
        assert sock.getpeername()[1] == port
        assert time.monotonic() - start < 4.0
        sock.close()
    finally:
        listener.close()


def test_finding_22_a_failed_address_closes_its_socket(monkeypatch):
    import ipaddress
    import socket
    import time

    made = []
    real = socket.socket

    class Tracking(real):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            made.append(self)

    monkeypatch.setattr(delivery.socket, "socket", Tracking)
    with pytest.raises(OSError):
        delivery._connect([ipaddress.ip_address("fe80::1%nosuchzone0")], 9, time.monotonic() + 1.0)
    assert made and all(s.fileno() == -1 for s in made)
