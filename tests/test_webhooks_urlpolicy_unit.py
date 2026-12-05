"""Unit tests for app.webhooks.urlpolicy (stdlib only; no stack, no DNS)."""

from __future__ import annotations

import asyncio
import ipaddress

import pytest

from app.webhooks import urlpolicy
from app.webhooks.urlpolicy import (
    UrlRejected, check_registration_url, is_allowed_host, is_blocked_address, parse_webhook_url,
)

BLOCKED = [
    "127.0.0.1", "127.255.255.254", "10.0.0.1", "172.16.0.1", "172.31.255.255", "192.168.1.1",
    "169.254.169.254", "169.254.0.1", "100.64.0.1", "100.100.100.200", "0.0.0.0", "0.1.2.3",
    "224.0.0.1", "239.255.255.250", "255.255.255.255", "240.0.0.1", "192.0.0.192", "198.18.0.1",
    "192.0.2.1", "::", "::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:169.254.169.254",
    "::127.0.0.1", "fe80::1", "fc00::1", "fd00:ec2::254", "ff02::1", "64:ff9b::7f00:1",
    "2002:7f00:1::", "2001::1", "2001:db8::1", "fec0::1",
]
ALLOWED = ["93.184.215.14", "8.8.8.8", "1.1.1.1", "2606:4700:4700::1111", "::ffff:8.8.8.8"]


@pytest.mark.parametrize("text", BLOCKED)
def test_blocked_addresses(text):
    assert is_blocked_address(ipaddress.ip_address(text))


@pytest.mark.parametrize("text", ALLOWED)
def test_global_addresses_pass(text):
    assert not is_blocked_address(ipaddress.ip_address(text))


@pytest.mark.parametrize("url", [
    "ftp://example.com/x", "file:///etc/passwd", "gopher://example.com", "javascript:alert(1)",
    "example.com/hook", "//example.com/hook", "http://", "http:///path", "https://:443/",
    "http://user:pass@example.com/", "http://user@example.com/", "http://@example.com/",
    "http://exa mple.com/", "http://example.com/ x", "http://example.com\\@evil.test/",
    "http://exämple.com/", "http://example.com:0/", "http://example.com:65536/",
    "http://example.com:port/", "http://[::1/", "http://[fe80::1%25eth0]/", "http://ex*ample.com/",
    "http://" + "a" * 64 + ".com/", "https://example.com/" + "a" * 2030, "", 42, None,
    "http://08/", "http://1.2.3.256/",
])
def test_syntax_rejections(url):
    with pytest.raises(UrlRejected):
        parse_webhook_url(url)


def test_exactly_2048_characters_is_accepted():
    url = "https://example.com/" + "a" * (2048 - len("https://example.com/"))
    assert len(url) == 2048
    assert parse_webhook_url(url).host == "example.com"


@pytest.mark.parametrize("url,host,port,target,host_header", [
    ("https://Example.COM/hook?a=1#frag", "example.com", 443, "/hook?a=1", "example.com"),
    ("http://example.com", "example.com", 80, "/", "example.com"),
    ("HTTP://example.com:8080/x", "example.com", 8080, "/x", "example.com:8080"),
    ("http://[2606:4700::1]:81/h", "2606:4700::1", 81, "/h", "[2606:4700::1]:81"),
])
def test_parsed_parts(url, host, port, target, host_header):
    parsed = parse_webhook_url(url)
    assert (parsed.host, parsed.port, parsed.target, parsed.host_header) == (host, port, target, host_header)


@pytest.mark.parametrize("host", ["2130706433", "0x7f000001", "0177.0.0.1", "127.1", "0x7f.1", "0", "127.0.0.1."])
def test_numeric_ipv4_forms_are_read_as_inet_aton_does(host):
    parsed = parse_webhook_url(f"http://{host}/hook")
    assert parsed.literal is not None and is_blocked_address(parsed.literal)


def test_allow_list_is_exact_and_case_insensitive():
    allowed = ("receiver.test",)
    assert is_allowed_host("RECEIVER.test", allowed)
    assert not is_allowed_host("receiver.test.", allowed)
    assert not is_allowed_host("evil-receiver.test", allowed)
    assert not is_allowed_host("sub.receiver.test", allowed)


def _check(url, allowed=()):
    return asyncio.run(check_registration_url(url, allowed))


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/", "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://169.254.169.254/latest",
    "http://2130706433/", "http://0x7f.1/", "http://0.0.0.0:8080/", "http://100.64.0.1/", "http://[fd00:ec2::254]/",
])
def test_registration_rejects_blocked_literals_without_dns(url, monkeypatch):
    monkeypatch.setattr(urlpolicy, "_getaddrinfo", lambda *a: pytest.fail("no DNS for literals"))
    with pytest.raises(UrlRejected):
        _check(url)


def test_registration_rejects_a_name_if_any_address_is_blocked(monkeypatch):
    answer = [ipaddress.ip_address("93.184.215.14"), ipaddress.ip_address("10.0.0.5")]
    monkeypatch.setattr(urlpolicy, "_getaddrinfo", lambda host, port: answer)
    with pytest.raises(UrlRejected):
        _check("https://mixed.example/hook")


def test_registration_accepts_a_name_with_only_global_addresses(monkeypatch):
    monkeypatch.setattr(urlpolicy, "_getaddrinfo", lambda host, port: [ipaddress.ip_address("93.184.215.14")])
    assert _check("https://public.example/hook").host == "public.example"


def test_registration_accepts_a_name_that_does_not_resolve(monkeypatch):
    def fail(host, port):
        raise OSError("no such name")
    monkeypatch.setattr(urlpolicy, "_getaddrinfo", fail)
    assert _check("https://nowhere.invalid/hook").host == "nowhere.invalid"


def test_allow_listed_host_skips_the_address_check(monkeypatch):
    monkeypatch.setattr(urlpolicy, "_getaddrinfo", lambda host, port: [ipaddress.ip_address("127.0.0.1")])
    assert _check("http://Receiver.Test:9000/hook", ("receiver.test",)).port == 9000
    with pytest.raises(UrlRejected):
        _check("http://receiver.test.evil:9000/hook", ("receiver.test",))


def test_allow_list_does_not_exempt_syntax_rules():
    with pytest.raises(UrlRejected):
        _check("ftp://receiver.test/hook", ("receiver.test",))
    with pytest.raises(UrlRejected):
        _check("http://u:p@receiver.test/hook", ("receiver.test",))


def test_slow_resolver_times_out_and_is_treated_as_unresolved(monkeypatch):
    import time

    def slow(host, port):
        time.sleep(1.0)
        return [ipaddress.ip_address("127.0.0.1")]
    monkeypatch.setattr(urlpolicy, "_getaddrinfo", slow)

    async def run():
        with pytest.raises(urlpolicy.ResolutionFailed):
            await urlpolicy.resolve_host("slow.example", 80, timeout=0.1)
    asyncio.run(run())
