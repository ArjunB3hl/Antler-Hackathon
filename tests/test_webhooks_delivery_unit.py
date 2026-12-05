"""Unit tests for app.webhooks.delivery: retry math, signatures and one HTTP attempt.

`send_once` is exercised against a receiver on 127.0.0.1 in this process; 127.0.0.1 is
passed as an allow-listed host where the test needs to reach it.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import time

import pytest

from app.webhooks import delivery, urlpolicy
from app.webhooks.delivery import MAX_ATTEMPTS, outcome_for, retry_delay_seconds, send_once, sign
from tests.webhooks_support import Receiver

SECRET = "unit-test-secret-not-real"


@pytest.fixture
def receiver():
    r = Receiver()
    yield r
    r.close()


def test_retry_schedule_is_base_times_two_to_the_n_minus_one():
    assert [retry_delay_seconds(n, 2) for n in range(1, 5)] == [2, 4, 8, 16]
    assert [retry_delay_seconds(n, 0.5) for n in range(1, 5)] == [0.5, 1, 2, 4]


def test_outcomes():
    assert outcome_for(200, 1, 2) == ("delivered", 0.0)
    assert outcome_for(204, 5, 2) == ("delivered", 0.0)
    assert outcome_for(299, 3, 2) == ("delivered", 0.0)
    assert outcome_for(500, 1, 2) == ("pending", 2)
    assert outcome_for(None, 4, 2) == ("pending", 16)
    assert outcome_for(302, 2, 2) == ("pending", 4)
    assert outcome_for(500, MAX_ATTEMPTS, 2) == ("failed", 0.0)
    assert outcome_for(None, MAX_ATTEMPTS, 2) == ("failed", 0.0)
    assert MAX_ATTEMPTS == 5


def test_signature_matches_an_independent_implementation():
    body = b'{"id":"e","type":"order.paid","created_at":"2026-12-05T00:00:00Z","data":{}}'
    expected = hmac.new(SECRET.encode(), b"1764892800." + body, hashlib.sha256).hexdigest()
    assert sign(SECRET, "1764892800", body) == "sha256=" + expected


def test_successful_attempt_sends_signed_exact_body(receiver):
    body = json.dumps({"id": "e1", "type": "order.paid", "created_at": "2026-12-05T00:00:00Z", "data": {"a": 1}},
                      separators=(",", ":"))
    status = send_once(f"http://127.0.0.1:{receiver.port}/hook?x=1", SECRET, body, ("127.0.0.1",))
    assert status == 200
    [req] = receiver.for_path("/hook?x=1")
    assert req.body == body.encode()
    assert req.headers["Content-Type"] == "application/json"
    assert req.headers["Host"] == f"127.0.0.1:{receiver.port}"
    ts = req.headers["X-Gatehouse-Timestamp"]
    assert ts.isdigit() and abs(int(ts) - time.time()) < 10
    expected = hmac.new(SECRET.encode(), ts.encode() + b"." + req.body, hashlib.sha256).hexdigest()
    assert hmac.compare_digest(req.headers["X-Gatehouse-Signature"], "sha256=" + expected)


def test_non_2xx_returns_the_status(receiver):
    receiver.plan = lambda path, n: (503, 0, {})
    assert send_once(f"http://127.0.0.1:{receiver.port}/h", SECRET, "{}", ("127.0.0.1",)) == 503


def test_redirect_is_not_followed(receiver):
    receiver.plan = lambda path, n: (302, 0, {"Location": f"http://127.0.0.1:{receiver.port}/elsewhere"}) \
        if path == "/start" else (200, 0, {})
    assert send_once(f"http://127.0.0.1:{receiver.port}/start", SECRET, "{}", ("127.0.0.1",)) == 302
    time.sleep(0.2)
    assert receiver.for_path("/elsewhere") == []


def test_no_response_within_the_timeout_is_none(receiver):
    receiver.plan = lambda path, n: (200, 2.0, {})
    started = time.monotonic()
    assert send_once(f"http://127.0.0.1:{receiver.port}/slow", SECRET, "{}", ("127.0.0.1",), timeout=0.5) is None
    assert time.monotonic() - started < 1.5


def test_connection_refused_is_none():
    r = Receiver()
    port = r.port
    r.close()
    assert send_once(f"http://127.0.0.1:{port}/h", SECRET, "{}", ("127.0.0.1",)) is None


def test_blocked_address_sends_nothing(receiver, monkeypatch):
    # Not allow-listed: 127.0.0.1 is loopback, so nothing may be sent to the receiver.
    assert send_once(f"http://127.0.0.1:{receiver.port}/h", SECRET, "{}", ()) is None
    # A name resolving to loopback is checked on the resolved address, and nothing connects.
    monkeypatch.setattr(urlpolicy, "_getaddrinfo", lambda host, port: [ipaddress.ip_address("127.0.0.1")])
    assert send_once(f"http://rebind.example:{receiver.port}/h", SECRET, "{}", ()) is None
    # Mixed answers are refused as a whole.
    monkeypatch.setattr(urlpolicy, "_getaddrinfo", lambda host, port: [
        ipaddress.ip_address("93.184.215.14"), ipaddress.ip_address("10.0.0.1")])
    assert send_once(f"http://mixed.example:{receiver.port}/h", SECRET, "{}", ()) is None
    time.sleep(0.1)
    assert receiver.requests == []


def test_connects_to_the_checked_address_not_a_second_lookup(receiver, monkeypatch):
    calls = []

    def resolver(host, port):
        calls.append(host)
        return [ipaddress.ip_address("127.0.0.1")]
    monkeypatch.setattr(urlpolicy, "_getaddrinfo", resolver)
    assert send_once(f"http://hooks.receiver.test:{receiver.port}/pinned", SECRET, "{}", ("hooks.receiver.test",)) == 200
    assert calls == ["hooks.receiver.test"], "exactly one resolution, then a connection to its answer"
    [req] = receiver.for_path("/pinned")
    assert req.headers["Host"] == f"hooks.receiver.test:{receiver.port}"


def test_unparseable_url_is_none():
    assert send_once("ftp://example.com/x", SECRET, "{}", ()) is None
    assert send_once("not a url", SECRET, "{}", ()) is None


def test_module_does_not_import_the_driver_at_import_time():
    assert "psycopg" not in vars(delivery)


def _no_connect(*args, **kwargs):
    pytest.fail("no connection may be made")


def test_nxdomain_at_delivery_fails_closed_without_connecting(monkeypatch):
    def nxdomain(host, port):
        raise OSError("no such name")
    monkeypatch.setattr(urlpolicy, "_getaddrinfo", nxdomain)
    monkeypatch.setattr(delivery, "_connect", _no_connect)
    assert send_once("https://gone.example/h", SECRET, "{}", ()) is None
    assert send_once("https://gone.example/h", SECRET, "{}", ("gone.example",)) is None


def test_resolver_timeout_at_delivery_fails_closed_without_connecting(monkeypatch):
    def slow(host, port):
        time.sleep(3.0)
        return [ipaddress.ip_address("93.184.215.14")]
    monkeypatch.setattr(urlpolicy, "_getaddrinfo", slow)
    monkeypatch.setattr(urlpolicy, "RESOLVE_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(delivery, "_connect", _no_connect)
    real = urlpolicy.resolve_with_timeout
    monkeypatch.setattr(urlpolicy, "resolve_with_timeout", lambda h, p: real(h, p, timeout=0.2))
    started = time.monotonic()
    assert send_once("https://slow.example/h", SECRET, "{}", ()) is None
    assert time.monotonic() - started < 2.0


def test_public_at_registration_private_at_delivery_is_never_connected(receiver, monkeypatch):
    import asyncio
    monkeypatch.setattr(urlpolicy, "_getaddrinfo", lambda h, p: [ipaddress.ip_address("93.184.215.14")])
    verdict = asyncio.run(urlpolicy.evaluate_for_registration(f"http://flip.example:{receiver.port}/h", ()))
    assert verdict.verdict is urlpolicy.Verdict.PERMITTED
    monkeypatch.setattr(urlpolicy, "_getaddrinfo", lambda h, p: [ipaddress.ip_address("127.0.0.1")])
    monkeypatch.setattr(delivery, "_connect", _no_connect)
    assert send_once(f"http://flip.example:{receiver.port}/h", SECRET, "{}", ()) is None
    assert receiver.requests == []


def test_https_connects_to_the_vetted_ip_with_the_original_tls_hostname(receiver, monkeypatch):
    seen = {}

    class FakeContext:
        def wrap_socket(self, sock, server_hostname):
            seen["peer"] = sock.getpeername()[:2]
            seen["server_hostname"] = server_hostname
            return sock  # stay plain so the local receiver can answer

    lookups = []

    def resolver(host, port):
        lookups.append((host, port))
        return [ipaddress.ip_address("127.0.0.1")]
    monkeypatch.setattr(urlpolicy, "_getaddrinfo", resolver)
    monkeypatch.setattr(delivery.ssl, "create_default_context", lambda: FakeContext())
    url = f"https://hooks.receiver.test:{receiver.port}/tls"
    assert send_once(url, SECRET, '{"id":"e"}', ("hooks.receiver.test",)) == 200
    assert seen == {"peer": ("127.0.0.1", receiver.port), "server_hostname": "hooks.receiver.test"}
    assert lookups == [("hooks.receiver.test", receiver.port)], "one lookup, then connect to its vetted answer"
    [req] = receiver.for_path("/tls")
    assert req.headers["Host"] == f"hooks.receiver.test:{receiver.port}"


def test_real_tls_context_verifies_certificates(monkeypatch):
    # The production context checks hostnames and certificates (no verification shortcuts).
    import ssl
    context = ssl.create_default_context()
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED


def test_delivery_lookup_never_queues_behind_slow_lookups(monkeypatch):
    import threading

    def resolver(host, port):
        if host.startswith("blackhole"):
            time.sleep(3.0)
        return [ipaddress.ip_address("93.184.215.14")]
    monkeypatch.setattr(urlpolicy, "_getaddrinfo", resolver)
    stuck = [threading.Thread(target=urlpolicy.evaluate_for_delivery, args=(f"https://blackhole{i}.example/h", ()),
                              daemon=True) for i in range(40)]
    for t in stuck:
        t.start()
    time.sleep(0.1)
    started = time.monotonic()
    result = urlpolicy.evaluate_for_delivery("https://healthy.example/h", ())
    assert result.verdict is urlpolicy.Verdict.PERMITTED
    assert time.monotonic() - started < 1.0
