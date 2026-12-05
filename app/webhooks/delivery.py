"""Durable, asynchronous webhook delivery: one background loop per API worker process.

Started by ONE lifespan line (`start_delivery_worker()` in app.main). The loop never raises
into the server and survives database outages: any error is logged as a fixed message with
the exception TYPE only, then the loop backs off and tries again. Requests never wait for it;
`record_event` only writes rows, and this loop finds them.

Each cycle:
1. CLAIM, one short transaction on the loop's own small pool: due deliveries
   (`status = 'pending'`, `next_attempt_at` reached, no live lease) are selected
   `FOR NO KEY UPDATE SKIP LOCKED`, given a lease (`lease_until`, LEASE_SECONDS ahead), and
   committed. Workers in every process can claim concurrently; SKIP LOCKED and the lease
   keep them from taking the same row.
2. SEND, outside any transaction and with no pooled connection held, in a thread
   (`send_once`): the URL policy is applied again to the addresses actually used, and the
   request goes to the checked IP itself.
3. RECORD, one transaction: the attempt row and the outcome, fenced on the lease this worker
   set (and the attempt count it saw). A worker that lost its lease (the webhook was deleted,
   or the lease expired) records nothing. A worker that dies mid-send leaves a lease that
   expires, and the delivery is claimed again: at least once, always with the same event id
   and the same body bytes.

Outcome: any 2xx is delivered. Any other status, a redirect (never followed), or no response
within SEND_TIMEOUT_SECONDS in total (connect, TLS, send and response) is a failed attempt;
`status_code` is NULL when there was no response, including a blocked address (nothing is
sent then). Up to MAX_ATTEMPTS attempts; after failed attempt n (n < MAX_ATTEMPTS) the next
is due WEBHOOK_RETRY_BASE_SECONDS * 2^(n-1) seconds later; after the last, `failed` for good.

The loop has its own small connection pool, so deliveries can never starve request handlers
of connections, and request load cannot stall deliveries.

Nothing about a delivery is logged beyond fixed messages: no URL, secret, body or status.
Standard library HTTP (http.client over a socket this module connects itself) is used so
the checked address is exactly the connected address; see docs/as-built/webhooks.md.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import http.client
import logging
import socket
import ssl
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from app.webhooks.settings import webhook_settings
from app.webhooks.urlpolicy import (
    ResolutionFailed,
    UrlRejected,
    check_addresses,
    is_allowed_host,
    parse_webhook_url,
    resolve_host_blocking,
)

log = logging.getLogger("gatehouse.webhooks")

MAX_ATTEMPTS = 5
SEND_TIMEOUT_SECONDS = 5.0
RESOLVE_TIMEOUT_SECONDS = 2.0
LEASE_SECONDS = 15  # > resolve + send budget, so a live send never loses its lease
CLAIM_BATCH = 10
IDLE_POLL_SECONDS = 0.2
MAX_ERROR_BACKOFF_SECONDS = 10.0
MAX_RESPONSE_BYTES = 4096
USER_AGENT = "Gatehouse-Webhooks/1"


def retry_delay_seconds(failed_attempt: int, base: float) -> float:
    """Wait after failed attempt n (1-based): base * 2^(n-1)."""
    return base * (2 ** (failed_attempt - 1))


def sign(secret: str, timestamp: str, body: bytes) -> str:
    """The X-Gatehouse-Signature value: sha256=HMAC-SHA256(secret, timestamp + "." + body)."""
    digest = hmac.new(secret.encode("utf-8"), timestamp.encode("ascii") + b"." + body, hashlib.sha256)
    return "sha256=" + digest.hexdigest()


# --- one HTTP attempt (runs in a thread) --------------------------------------------------


class _PinnedConnection(http.client.HTTPConnection):
    """An HTTPConnection over a socket this module already connected to a checked address."""

    def __init__(self, sock: socket.socket, timeout: float) -> None:
        super().__init__("unused.invalid", timeout=timeout)
        self.sock = sock

    def connect(self) -> None:  # never reconnect to anything else
        raise http.client.NotConnected()


_RESOLVER = ThreadPoolExecutor(max_workers=4, thread_name_prefix="webhook-resolve")


def _resolve_with_timeout(host: str, port: int) -> list:
    future = _RESOLVER.submit(resolve_host_blocking, host, port)
    try:
        return future.result(timeout=RESOLVE_TIMEOUT_SECONDS)
    except TimeoutError:
        raise ResolutionFailed() from None


def _connect(addresses: list, port: int, deadline: float) -> socket.socket:
    last_error: Exception = OSError("no address")
    for address in addresses:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.settimeout(remaining)
        try:
            target = (str(address), port, 0, address.scope_id or 0) if family == socket.AF_INET6 else (str(address), port)
            sock.connect(target)
            return sock
        except OSError as exc:
            last_error = exc
            sock.close()
    raise last_error


def send_once(url: str, secret: str, body: str, allowed_hosts: tuple[str, ...],
              timeout: float = SEND_TIMEOUT_SECONDS) -> int | None:
    """Make ONE attempt. Returns the response status code, or None when there was no response.

    The URL policy is applied to every address the host resolves to, and the connection is
    made to the checked address itself (Host header and TLS SNI/verification use the URL's
    hostname), so a DNS answer cannot change between the check and the connection. A blocked
    address returns None without sending anything. Never raises.
    """
    try:
        target = parse_webhook_url(url)
        if target.literal is not None:
            addresses = [target.literal]
        else:
            addresses = _resolve_with_timeout(target.host, target.port)
        if not is_allowed_host(target.host, allowed_hosts):
            check_addresses(addresses)
    except (UrlRejected, ResolutionFailed):
        return None
    except Exception:
        return None

    payload = body.encode("utf-8")
    deadline = time.monotonic() + timeout
    sock: socket.socket | None = None
    # A hard stop for the whole exchange: socket timeouts are per operation, so a server that
    # trickles bytes could otherwise exceed the total. At the deadline the socket is shut down.
    expired = threading.Event()
    holder: dict[str, socket.socket] = {}

    def stop() -> None:
        expired.set()
        s = holder.get("sock")
        if s is not None:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    timer = threading.Timer(timeout, stop)
    timer.daemon = True
    timer.start()
    try:
        sock = _connect(addresses, target.port, deadline)
        if target.scheme == "https":
            context = ssl.create_default_context()
            sock.settimeout(max(deadline - time.monotonic(), 0.001))
            sock = context.wrap_socket(sock, server_hostname=target.host)
        holder["sock"] = sock
        if expired.is_set():
            return None
        sock.settimeout(max(deadline - time.monotonic(), 0.001))
        timestamp = str(int(time.time()))
        conn = _PinnedConnection(sock, timeout=max(deadline - time.monotonic(), 0.001))
        conn.request(
            "POST",
            target.target,
            body=payload,
            headers={
                "Host": target.host_header,
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
                "X-Gatehouse-Timestamp": timestamp,
                "X-Gatehouse-Signature": sign(secret, timestamp, payload),
            },
        )
        response = conn.getresponse()
        status = response.status
        if expired.is_set():
            return None
        try:
            response.read(MAX_RESPONSE_BYTES)  # the body is ignored; never read past a few KiB
        except Exception:
            pass
        return status
    except Exception:
        return None
    finally:
        timer.cancel()
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


# --- claim and record (database) -------------------------------------------------------

_CLAIM = f"""
WITH due AS (
    SELECT d.id
    FROM webhook_deliveries d
    WHERE d.status = 'pending'
      AND d.next_attempt_at <= clock_timestamp()
      AND (d.lease_until IS NULL OR d.lease_until < clock_timestamp())
    ORDER BY d.next_attempt_at
    LIMIT %s
    FOR NO KEY UPDATE SKIP LOCKED
)
UPDATE webhook_deliveries d
SET lease_until = clock_timestamp() + interval '{LEASE_SECONDS} seconds', updated_at = now()
FROM due, webhooks w, webhook_events e
WHERE d.id = due.id AND w.id = d.webhook_id AND e.id = d.event_id
RETURNING d.id, d.webhook_id, d.attempts, d.lease_until, w.url, w.secret, w.deleted_at IS NOT NULL, e.body
"""

_RECORD_OUTCOME = """
UPDATE webhook_deliveries
SET attempts = %s,
    status = %s,
    next_attempt_at = clock_timestamp() + make_interval(secs => %s),
    lease_until = NULL,
    updated_at = now()
WHERE id = %s AND status = 'pending' AND lease_until = %s AND attempts = %s
RETURNING id
"""

_INSERT_ATTEMPT = """
INSERT INTO webhook_attempts (id, webhook_id, delivery_id, attempt, status_code)
VALUES (gen_random_uuid()::text, %s, %s, %s, %s)
ON CONFLICT (delivery_id, attempt) DO NOTHING
"""

_CLOSE_FOR_DELETED = """
UPDATE webhook_deliveries SET status = 'failed', lease_until = NULL, updated_at = now()
WHERE id = %s AND status = 'pending' AND lease_until = %s
"""


@dataclass(frozen=True)
class Claim:
    delivery_id: str
    webhook_id: str
    attempts: int
    lease_until: Any
    url: str = field(repr=False)
    secret: str = field(repr=False)
    webhook_deleted: bool
    body: str = field(repr=False)


def outcome_for(status_code: int | None, attempt: int, base: float) -> tuple[str, float]:
    """(new status, seconds until the next attempt) after attempt number `attempt`."""
    if status_code is not None and 200 <= status_code <= 299:
        return "delivered", 0.0
    if attempt >= MAX_ATTEMPTS:
        return "failed", 0.0
    return "pending", retry_delay_seconds(attempt, base)


async def claim_due(pool: Any, limit: int = CLAIM_BATCH) -> list[Claim]:
    async with pool.connection(timeout=5) as conn:
        async with conn.transaction():
            cur = await conn.execute(_CLAIM, (limit,))
            rows = await cur.fetchall()
    return [Claim(*row) for row in rows]


async def record_outcome(pool: Any, claim: Claim, status_code: int | None, base: float) -> bool:
    """Write the attempt and the new state, only if this worker still holds the lease."""
    attempt = claim.attempts + 1
    status, delay = outcome_for(status_code, attempt, base)
    async with pool.connection(timeout=5) as conn:
        async with conn.transaction():
            cur = await conn.execute(
                _RECORD_OUTCOME,
                (attempt, status, delay, claim.delivery_id, claim.lease_until, claim.attempts),
            )
            if await cur.fetchone() is None:
                return False
            await conn.execute(_INSERT_ATTEMPT, (claim.webhook_id, claim.delivery_id, attempt, status_code))
    return True


async def close_for_deleted_webhook(pool: Any, claim: Claim) -> None:
    async with pool.connection(timeout=5) as conn:
        async with conn.transaction():
            await conn.execute(_CLOSE_FOR_DELETED, (claim.delivery_id, claim.lease_until))


# --- the loop ----------------------------------------------------------------------------

_SENDERS = ThreadPoolExecutor(max_workers=CLAIM_BATCH, thread_name_prefix="webhook-send")

Sender = Callable[[str, str, str, tuple[str, ...]], "int | None"]


async def process(pool: Any, claim: Claim, sender: Sender = send_once) -> None:
    settings = webhook_settings()
    if claim.webhook_deleted:
        await close_for_deleted_webhook(pool, claim)
        return
    loop = asyncio.get_running_loop()
    status_code = await loop.run_in_executor(
        _SENDERS, sender, claim.url, claim.secret, claim.body, settings.allowed_hosts
    )
    await record_outcome(pool, claim, status_code, settings.retry_base_seconds)


async def run_forever(pool_factory: Callable[[], Any]) -> None:
    """Claim, send and record until cancelled. Never raises anything but CancelledError."""
    pool = None
    backoff = 0.5
    try:
        while True:
            try:
                if pool is None:
                    pool = pool_factory()
                    await pool.open(wait=False)
                claims = await claim_due(pool)
                if claims:
                    results = await asyncio.gather(
                        *(process(pool, c) for c in claims), return_exceptions=True
                    )
                    for result in results:
                        if isinstance(result, Exception):
                            log.warning("webhook delivery: recording failed (%s)", type(result).__name__)
                else:
                    await asyncio.sleep(IDLE_POLL_SECONDS)
                backoff = 0.5
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("webhook delivery: cycle failed (%s); retrying", type(exc).__name__)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, MAX_ERROR_BACKOFF_SECONDS)
    finally:
        if pool is not None:
            try:
                await pool.close()
            except BaseException:
                pass


def _default_pool() -> Any:
    from psycopg_pool import AsyncConnectionPool

    from app.config import load_settings
    from app.db import conninfo_for

    return AsyncConnectionPool(
        conninfo_for(load_settings().database),
        min_size=1,
        max_size=3,
        open=False,
        check=AsyncConnectionPool.check_connection,
    )


def start_delivery_worker() -> asyncio.Task:
    """Start this process's delivery loop (call from the app lifespan). Never raises."""
    return asyncio.get_running_loop().create_task(run_forever(_default_pool), name="webhook-delivery")
