"""The ONE webhook URL policy, applied at registration and again at delivery time.

Syntax (`parse_webhook_url`), checked without any network access:
- printable ASCII only, at most 2,048 characters, no whitespace or backslash;
- scheme `http` or `https`; a host is required; no userinfo (`user:pass@`);
- the port, when given, is 1..65535;
- the host is an IP literal or a DNS-style name (letters, digits, `-`, `_`, `.`).

Addresses (`is_blocked_address`): only global unicast addresses pass. Blocked: loopback,
private (RFC 1918, ULA), link-local (which holds cloud metadata 169.254.169.254),
CGNAT 100.64/10 (Alibaba metadata 100.100.100.200), `0.0.0.0/8` and `::`, multicast,
reserved, documentation and benchmark ranges, and IPv6 forms that embed or tunnel to
an IPv4 address (IPv4-mapped is judged by its IPv4 address; IPv4-compatible, NAT64,
6to4 and Teredo are blocked outright). An explicit network list decides first, so the
result does not depend on the Python version's `ipaddress` tables; `is_global` is a
final catch-all.

Resolution (`resolve_host`): the host is resolved with the system resolver in a small
dedicated thread pool, with a short timeout, so a slow DNS server cannot stall the event
loop or starve other threads. IPv4 literals in decimal, hex, octal or short forms
(`2130706433`, `0x7f.1`, `0177.0.0.1`, `127.1`) are converted with `inet_aton`, the same
reading the resolver applies, and judged (and connected to) as that address.

Exemption: a hostname listed in WEBHOOK_ALLOWED_HOSTS (exact match, case-insensitive) skips
the address check, both at registration and at delivery.

Error messages are fixed text: they never echo the URL.
"""

from __future__ import annotations

import asyncio
import enum
import ipaddress
import re
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from urllib.parse import urlsplit

MAX_URL_LENGTH = 2048
RESOLVE_TIMEOUT_SECONDS = 2.0

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class UrlRejected(ValueError):
    """The URL breaks the policy. The message is fixed text, safe to return to the client."""


_BLOCKED_V4 = tuple(
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",          # "this network", including 0.0.0.0
        "10.0.0.0/8",         # private
        "100.64.0.0/10",      # CGNAT (and Alibaba Cloud metadata)
        "127.0.0.0/8",        # loopback
        "169.254.0.0/16",     # link-local, cloud metadata 169.254.169.254
        "172.16.0.0/12",      # private
        "192.0.0.0/24",       # IETF protocol assignments (Oracle metadata 192.0.0.192)
        "192.0.2.0/24",       # documentation
        "192.88.99.0/24",     # 6to4 relay anycast
        "192.168.0.0/16",     # private
        "198.18.0.0/15",      # benchmarking
        "198.51.100.0/24",    # documentation
        "203.0.113.0/24",     # documentation
        "224.0.0.0/4",        # multicast
        "240.0.0.0/4",        # reserved, including 255.255.255.255
    )
)

_BLOCKED_V6 = tuple(
    ipaddress.ip_network(n)
    for n in (
        "::/96",              # unspecified, loopback and IPv4-compatible (::a.b.c.d)
        "::ffff:0:0/96",      # IPv4-mapped (::ffff:a.b.c.d), listed explicitly (audit 29)
        "64:ff9b::/96",       # NAT64
        "64:ff9b:1::/48",     # local-use NAT64
        "100::/64",           # discard-only
        "2001::/23",          # IETF protocol assignments, including Teredo 2001::/32
        "2001:db8::/32",      # documentation
        "2002::/16",          # 6to4
        "3fff::/20",          # documentation
        "5f00::/16",          # SRv6 SIDs
        "fc00::/7",           # unique local (AWS metadata fd00:ec2::254)
        "fe80::/10",          # link-local
        "fec0::/10",          # site-local (deprecated)
        "ff00::/8",           # multicast
    )
)

_HOST_NAME = re.compile(r"[a-z0-9_-]+(\.[a-z0-9_-]+)*\.?")
# Numeric host forms that inet_aton (and so the system resolver) reads as IPv4 addresses:
# 1 to 4 parts, each decimal, octal (leading 0) or hex (0x).
_NUMERIC_HOST = re.compile(r"(0x[0-9a-f]*|[0-9]+)(\.(0x[0-9a-f]*|[0-9]+)){0,3}\.?")


def is_blocked_address(address: IPAddress) -> bool:
    """True unless `address` is a global unicast address a webhook may be sent to."""
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return is_blocked_address(address.ipv4_mapped)
        if address.scope_id:
            return True
        if any(address in net for net in _BLOCKED_V6):
            return True
    elif any(address in net for net in _BLOCKED_V4):
        return True
    return (
        not address.is_global
        or address.is_multicast
        or address.is_loopback
        or address.is_link_local
        or address.is_private
        or address.is_reserved
        or address.is_unspecified
    )


@dataclass(frozen=True)
class WebhookUrl:
    """A syntactically valid webhook URL, split for delivery."""

    url: str
    scheme: str           # "http" or "https"
    host: str             # lowercased; IPv6 without brackets
    port: int             # explicit, or 80/443
    target: str           # path and query to send, at least "/"
    host_header: str      # the Host header value, as in the URL (brackets kept for IPv6)
    literal: IPAddress | None  # set when the host is an IP literal in standard notation


def parse_webhook_url(url: object) -> WebhookUrl:
    """Check the URL's syntax (no network access) or raise UrlRejected."""
    if not isinstance(url, str):
        raise UrlRejected("url must be a string")
    if not 1 <= len(url) <= MAX_URL_LENGTH:
        raise UrlRejected("url must be 1 to 2,048 characters")
    if not url.isascii() or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url) or "\\" in url:
        raise UrlRejected("url must be printable ASCII without spaces or backslashes")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise UrlRejected("url is not a valid URL") from None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise UrlRejected("url must use http or https")
    if not parts.netloc:
        raise UrlRejected("url must include a host")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise UrlRejected("url must not include credentials")
    host = (parts.hostname or "").lower()
    if not host:
        raise UrlRejected("url must include a host")
    if port is not None and not 1 <= port <= 65535:
        raise UrlRejected("url has an invalid port")

    literal: IPAddress | None = None
    bracketed = parts.netloc.rsplit(":", 1)[0] if port is not None else parts.netloc
    if bracketed.startswith("["):
        if "%" in host:
            raise UrlRejected("url host is not valid")
        try:
            literal = ipaddress.IPv6Address(host)
        except ValueError:
            raise UrlRejected("url host is not valid") from None
    else:
        if _HOST_NAME.fullmatch(host) is None or len(host) > 253:
            raise UrlRejected("url host is not valid")
        if any(len(label) > 63 for label in host.rstrip(".").split(".")):
            raise UrlRejected("url host is not valid")
        if _NUMERIC_HOST.fullmatch(host):
            # Decimal, hex, octal and short forms (2130706433, 0x7f.1, 0177.0.0.1, 127.1) are
            # interpreted here exactly as inet_aton does, so the policy never depends on DNS.
            try:
                literal = ipaddress.IPv4Address(socket.inet_aton(host.rstrip(".")))
            except (OSError, ValueError):
                raise UrlRejected("url host is not valid") from None

    netloc_host = f"[{host}]" if isinstance(literal, ipaddress.IPv6Address) else host
    host_header = netloc_host if port is None else f"{netloc_host}:{port}"
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    return WebhookUrl(
        url=url,
        scheme=scheme,
        host=host,
        port=port if port is not None else (443 if scheme == "https" else 80),
        target=target,
        host_header=host_header,
        literal=literal,
    )


def is_allowed_host(host: str, allowed_hosts: tuple[str, ...] | frozenset[str]) -> bool:
    """Exact, case-insensitive match against WEBHOOK_ALLOWED_HOSTS (already lowercased)."""
    return host.lower() in allowed_hosts


class ResolutionFailed(Exception):
    """The host did not resolve (no such name, resolver error, or timeout)."""


class Verdict(enum.Enum):
    """The policy's answer for one URL at one moment. Nothing about it is stored or cached."""

    PERMITTED = "permitted"    # every resolved answer vetted global, or the host is allow-listed
    FORBIDDEN = "forbidden"    # bad syntax or scheme, a forbidden literal, or ANY forbidden answer
    UNVERIFIED = "unverified"  # the name could not be resolved (NXDOMAIN, timeout, resolver error)


@dataclass(frozen=True)
class PolicyResult:
    verdict: Verdict
    target: WebhookUrl | None = None
    # The vetted addresses to connect to (PERMITTED with resolution only). Empty otherwise.
    addresses: tuple[IPAddress, ...] = ()
    reason: str = ""


_RESOLVER = ThreadPoolExecutor(max_workers=16, thread_name_prefix="webhook-dns")


def _getaddrinfo(host: str, port: int) -> list[IPAddress]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    addresses: list[IPAddress] = []
    for family, _type, _proto, _canon, sockaddr in infos:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        text = sockaddr[0]
        address = ipaddress.ip_address(text.split("%", 1)[0])
        if family == socket.AF_INET6 and len(sockaddr) >= 4 and sockaddr[3]:
            address = ipaddress.IPv6Address(f"{address}%{sockaddr[3]}")
        if address not in addresses:
            addresses.append(address)
    return addresses


def resolve_host_blocking(host: str, port: int) -> list[IPAddress]:
    """Resolve in the calling thread, with no timeout of its own. Raises ResolutionFailed."""
    try:
        addresses = _getaddrinfo(host, port)
    except (OSError, UnicodeError, ValueError):
        raise ResolutionFailed() from None
    if not addresses:
        raise ResolutionFailed()
    return addresses


MAX_DELIVERY_LOOKUPS = 64
_DELIVERY_LOOKUPS = threading.BoundedSemaphore(MAX_DELIVERY_LOOKUPS)
MAX_REGISTRATION_LOOKUPS = 64  # running plus queued on the 16-thread registration resolver
_REGISTRATION_LOOKUPS = threading.BoundedSemaphore(MAX_REGISTRATION_LOOKUPS)


def resolve_with_timeout(host: str, port: int, timeout: float = RESOLVE_TIMEOUT_SECONDS) -> list[IPAddress]:
    """Resolve from a plain (non-async) thread, giving up after `timeout`. Raises ResolutionFailed.

    Each lookup runs in its own short-lived daemon thread, so it never queues behind other
    lookups (a tenant's black-holed names cannot use up a healthy receiver's attempts) and the
    clock starts when the lookup starts. A lookup that outlives the timeout finishes on its own.
    """
    outcome: dict[str, object] = {}
    # At most MAX_DELIVERY_LOOKUPS lookup threads exist at once (security audit, finding 2):
    # lookups that outlive their timeout keep their slot until getaddrinfo returns, so stalled
    # names cannot pile up threads without bound. With no slot free the name counts as
    # unresolved for this attempt (the delivery is retried on its normal schedule).
    if not _DELIVERY_LOOKUPS.acquire(blocking=False):
        raise ResolutionFailed()

    def lookup() -> None:
        try:
            outcome["addresses"] = resolve_host_blocking(host, port)
        except ResolutionFailed:
            outcome["failed"] = True
        except Exception:
            outcome["failed"] = True
        finally:
            _DELIVERY_LOOKUPS.release()

    thread = threading.Thread(target=lookup, name="webhook-dns-delivery", daemon=True)
    try:
        thread.start()
    except BaseException:
        _DELIVERY_LOOKUPS.release()
        raise
    thread.join(timeout)
    addresses = outcome.get("addresses")
    if thread.is_alive() or not addresses:
        raise ResolutionFailed()
    return addresses  # type: ignore[return-value]


async def resolve_host(host: str, port: int, timeout: float = RESOLVE_TIMEOUT_SECONDS) -> list[IPAddress]:
    """Resolve without blocking the event loop. Raises ResolutionFailed (also on timeout)."""
    loop = asyncio.get_running_loop()
    # Bounded queue (finding 2): slow lookups hold their slot until getaddrinfo returns; with
    # none free the name counts as unresolved now instead of queueing without limit.
    if not _REGISTRATION_LOOKUPS.acquire(blocking=False):
        raise ResolutionFailed()

    def lookup() -> list[IPAddress]:
        try:
            return resolve_host_blocking(host, port)
        finally:
            _REGISTRATION_LOOKUPS.release()

    try:
        future = loop.run_in_executor(_RESOLVER, lookup)
    except BaseException:
        _REGISTRATION_LOOKUPS.release()
        raise
    try:
        return await asyncio.wait_for(future, timeout)
    except (TimeoutError, asyncio.TimeoutError):
        raise ResolutionFailed() from None


_FORBIDDEN_ADDRESS = "url must not point to a loopback, private, link-local or metadata address"


def check_addresses(addresses: list[IPAddress]) -> None:
    """Raise UrlRejected if ANY address is blocked (a mixed answer is rejected as a whole)."""
    if any(is_blocked_address(a) for a in addresses):
        raise UrlRejected(_FORBIDDEN_ADDRESS)


def _parse(url: object, allowed_hosts) -> tuple[PolicyResult | None, WebhookUrl | None]:
    """Syntax and literal checks shared by both callers. Returns (final result or None, target)."""
    try:
        target = parse_webhook_url(url)
    except UrlRejected as exc:
        return PolicyResult(Verdict.FORBIDDEN, reason=str(exc)), None
    if target.literal is not None:
        if not is_allowed_host(target.host, allowed_hosts) and is_blocked_address(target.literal):
            return PolicyResult(Verdict.FORBIDDEN, target, reason=_FORBIDDEN_ADDRESS), target
        return PolicyResult(Verdict.PERMITTED, target, (target.literal,)), target
    return None, target


def _judge_answers(target: WebhookUrl, addresses: list[IPAddress], allowed_hosts) -> PolicyResult:
    if not is_allowed_host(target.host, allowed_hosts) and any(is_blocked_address(a) for a in addresses):
        return PolicyResult(Verdict.FORBIDDEN, target, reason=_FORBIDDEN_ADDRESS)
    return PolicyResult(Verdict.PERMITTED, target, tuple(addresses))


async def evaluate_for_registration(url: object, allowed_hosts: tuple[str, ...]) -> PolicyResult:
    """Registration: syntax, then every DNS answer, resolved off the event loop (bounded).

    An allow-listed hostname is PERMITTED without a lookup (its address is not checked).
    A name that cannot be resolved is UNVERIFIED: the route accepts it (an open product
    decision; see docs/decisions/webhooks.md), but UNVERIFIED approves nothing: no verdict
    is stored, and delivery resolves and vets afresh on every attempt, failing closed.
    """
    early, target = _parse(url, allowed_hosts)
    if early is not None:
        return early
    assert target is not None
    if is_allowed_host(target.host, allowed_hosts):
        return PolicyResult(Verdict.PERMITTED, target)
    try:
        addresses = await resolve_host(target.host, target.port)
    except ResolutionFailed:
        return PolicyResult(Verdict.UNVERIFIED, target)
    return _judge_answers(target, addresses, allowed_hosts)


def evaluate_for_delivery(url: object, allowed_hosts: tuple[str, ...]) -> PolicyResult:
    """Delivery (runs in a worker thread): ALWAYS a fresh, bounded resolution; vet every answer.

    Only PERMITTED carries addresses, and the caller connects to those exact addresses, so
    no second lookup happens between vetting and connecting. UNVERIFIED and FORBIDDEN send
    nothing (fail closed). An allow-listed hostname is resolved too (to have an address to
    connect to) but its answers are not vetted.
    """
    early, target = _parse(url, allowed_hosts)
    if early is not None:
        return early
    assert target is not None
    try:
        addresses = resolve_with_timeout(target.host, target.port)
    except ResolutionFailed:
        return PolicyResult(Verdict.UNVERIFIED, target)
    return _judge_answers(target, addresses, allowed_hosts)
