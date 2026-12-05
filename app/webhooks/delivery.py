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
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from app.webhooks.settings import webhook_settings
from app.webhooks.urlpolicy import Verdict, evaluate_for_delivery

log = logging.getLogger("gatehouse.webhooks")

MAX_ATTEMPTS = 5
SEND_TIMEOUT_SECONDS = 5.0
LEASE_SECONDS = 30  # > resolve (2 s) + send (5 s) + pool wait (10 s) for the record, so a live send keeps its lease
MAX_IN_FLIGHT = 16  # sends per worker process at once; also the sender thread count
PER_ORG_IN_FLIGHT = 4  # of those, the most one organization may hold (a quarter)
CLAIM_WINDOW_FACTOR = 8  # candidate rows looked at per free slot when claiming
IDLE_POLL_SECONDS = 0.2
POOL_MAX_SIZE = 4
POOL_WAIT_SECONDS = 10.0  # < LEASE_SECONDS: a record that waits this long still holds its lease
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


def _wrap_tls(sock: socket.socket, server_hostname: str, timeout: float) -> socket.socket:
    """TLS over the already-connected socket: SNI and certificate check use the URL's hostname."""
    context = ssl.create_default_context()
    sock.settimeout(timeout)
    return context.wrap_socket(sock, server_hostname=server_hostname)


def _scope_index(address) -> int:
    """An IPv6 zone as the integer index socket.connect expects (0 when there is none)."""
    scope = getattr(address, "scope_id", None)
    if not scope:
        return 0
    return int(scope) if str(scope).isdigit() else socket.if_nametoindex(str(scope))


def _connect(addresses: list, port: int, deadline: float) -> socket.socket:
    """Try each vetted address in turn. Each one gets an equal share of the time left (at
    least 1 s, the last one all of it), so an unreachable first address cannot use the whole
    budget. A socket is closed on any failure, and a bad address never ends the loop early."""
    last_error: Exception = OSError("no address")
    for index, address in enumerate(addresses):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        left = len(addresses) - index
        share = remaining if left == 1 else min(remaining, max(1.0, remaining / left))
        sock = None
        try:
            if address.version == 6:
                sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
                target = (str(address).split("%", 1)[0], port, 0, _scope_index(address))
            else:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                target = (str(address), port)
            sock.settimeout(share)
            sock.connect(target)
            sock.settimeout(max(0.001, deadline - time.monotonic()))
            return sock
        except Exception as exc:  # noqa: BLE001  (TypeError, ValueError, OSError: try the next one)
            last_error = exc if isinstance(exc, OSError) else OSError(type(exc).__name__)
            if sock is not None:
                sock.close()
    raise last_error


def send_once(url: str, secret: str, body: str, allowed_hosts: tuple[str, ...],
              timeout: float = SEND_TIMEOUT_SECONDS) -> int | None:
    """Make ONE attempt. Returns the response status code, or None when there was no response.

    The URL policy is applied afresh (`evaluate_for_delivery`: one bounded resolution, every
    answer vetted) and the connection is made to a vetted address itself (Host header and TLS
    SNI/verification use the URL's hostname), so a DNS answer cannot change between the check
    and the connection. FORBIDDEN or UNVERIFIED (NXDOMAIN, timeout, resolver error) returns
    None without connecting or sending anything. Never raises.
    """
    try:
        result = evaluate_for_delivery(url, allowed_hosts)
    except Exception:
        return None
    if result.verdict is not Verdict.PERMITTED or result.target is None or not result.addresses:
        return None  # FORBIDDEN or UNVERIFIED: fail closed, nothing is sent
    target, addresses = result.target, list(result.addresses)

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
            holder["sock"] = sock
            sock = _wrap_tls(sock, target.host, max(deadline - time.monotonic(), 0.001))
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

# Fair claiming (security audit, finding 2). The oldest due rows are read first, but rows of
# organizations this worker is already sending PER_ORG_IN_FLIGHT deliveries for are skipped,
# and within one claim the organizations take turns (each one's oldest row first, then each
# one's second, ...). One tenant's backlog of slow or dead receivers can therefore hold at
# most PER_ORG_IN_FLIGHT of this worker's MAX_IN_FLIGHT slots and can never keep another
# tenant's due delivery from being claimed. A single organization still gets its rows oldest
# first. The candidate window bounds the rows locked for the instant of the claim.
_CLAIM = f"""
WITH cand AS (
    SELECT d.id, d.next_attempt_at, w.org_id
    FROM webhook_deliveries d JOIN webhooks w ON w.id = d.webhook_id
    WHERE d.status = 'pending'
      AND d.next_attempt_at <= clock_timestamp()
      AND (d.lease_until IS NULL OR d.lease_until < clock_timestamp())
      AND w.org_id <> ALL (%s)
    ORDER BY d.next_attempt_at
    LIMIT %s
    FOR NO KEY UPDATE OF d SKIP LOCKED
),
ranked AS (
    SELECT id, next_attempt_at,
           row_number() OVER (PARTITION BY org_id ORDER BY next_attempt_at, id)
             + coalesce(n, 0) AS turn
    FROM cand LEFT JOIN unnest(%s::text[], %s::int[]) AS f (org_id, n) USING (org_id)
),
due AS (
    SELECT id FROM ranked WHERE turn <= %s ORDER BY turn, next_attempt_at, id LIMIT %s
)
UPDATE webhook_deliveries d
SET lease_until = clock_timestamp() + interval '{LEASE_SECONDS} seconds', updated_at = now()
FROM due, webhooks w, webhook_events e
WHERE d.id = due.id AND w.id = d.webhook_id AND e.id = d.event_id
RETURNING d.id, d.webhook_id, d.attempts, d.lease_until, w.url, w.secret, w.deleted_at IS NOT NULL,
          e.body, w.org_id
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
    org_id: str = ""


def outcome_for(status_code: int | None, attempt: int, base: float) -> tuple[str, float]:
    """(new status, seconds until the next attempt) after attempt number `attempt`."""
    if status_code is not None and 200 <= status_code <= 299:
        return "delivered", 0.0
    if attempt >= MAX_ATTEMPTS:
        return "failed", 0.0
    return "pending", retry_delay_seconds(attempt, base)


async def claim_due(pool: Any, limit: int, busy_orgs: Sequence[str] = (),
                    in_flight: Mapping[str, int] | None = None) -> list[Claim]:
    """Lease up to `limit` due deliveries, skipping the organizations in `busy_orgs` and
    letting the others take turns (see _CLAIM)."""
    async with pool.connection(timeout=POOL_WAIT_SECONDS) as conn:
        async with conn.transaction():
            return await claim_on(conn, limit, busy_orgs, in_flight)


async def claim_on(conn: Any, limit: int, busy_orgs: Sequence[str] = (),
                   in_flight: Mapping[str, int] | None = None) -> list[Claim]:
    """The claim statement on an open transaction. An organization already sending `n`
    deliveries in this worker (`in_flight`) gets at most PER_ORG_IN_FLIGHT - n more, so one
    organization never holds more than PER_ORG_IN_FLIGHT slots across claims."""
    per_org = PER_ORG_IN_FLIGHT  # the turn bound; the final LIMIT enforces `limit`
    counts = {org: n for org, n in (in_flight or {}).items() if org and n > 0}
    cur = await conn.execute(
        _CLAIM, (list(busy_orgs), limit * CLAIM_WINDOW_FACTOR, list(counts), list(counts.values()),
                 per_org, limit))
    rows = await cur.fetchall()
    return [Claim(*row) for row in rows]


def in_flight_counts(in_flight_orgs: Iterable[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for org_id in in_flight_orgs:
        if org_id:
            counts[org_id] = counts.get(org_id, 0) + 1
    return counts


def busy_organizations(in_flight_orgs: Iterable[str]) -> list[str]:
    """The organizations that already hold PER_ORG_IN_FLIGHT of this worker's send slots."""
    counts: dict[str, int] = {}
    for org_id in in_flight_orgs:
        if org_id:
            counts[org_id] = counts.get(org_id, 0) + 1
    return sorted(org for org, n in counts.items() if n >= PER_ORG_IN_FLIGHT)


async def record_outcome(pool: Any, claim: Claim, status_code: int | None, base: float) -> bool:
    """Write the attempt and the new state, only if this worker still holds the lease."""
    attempt = claim.attempts + 1
    status, delay = outcome_for(status_code, attempt, base)
    async with pool.connection(timeout=POOL_WAIT_SECONDS) as conn:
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
    async with pool.connection(timeout=POOL_WAIT_SECONDS) as conn:
        async with conn.transaction():
            await conn.execute(_CLOSE_FOR_DELETED, (claim.delivery_id, claim.lease_until))


# --- the loop ----------------------------------------------------------------------------

_SENDERS = ThreadPoolExecutor(max_workers=MAX_IN_FLIGHT, thread_name_prefix="webhook-send")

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


async def _process_logged(pool: Any, claim: Claim) -> None:
    try:
        await process(pool, claim)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # The lease expires and the delivery is claimed again; nothing is lost.
        log.warning("webhook delivery: recording failed (%s)", type(exc).__name__)


async def run_forever(pool_factory: Callable[[], Any]) -> None:
    """Claim, send and record until cancelled. Never raises anything but CancelledError.

    Claiming is continuous: a slow send (a 5-second timeout, a slow resolver) occupies one of
    MAX_IN_FLIGHT slots and never delays other due deliveries. Rows are claimed only when a
    slot is free, so a lease is never taken for work that would wait.
    """
    pool = None
    backoff = 0.5
    in_flight: set[asyncio.Task] = set()
    org_of: dict[asyncio.Task, str] = {}

    def _done(task: asyncio.Task) -> None:
        in_flight.discard(task)
        org_of.pop(task, None)

    try:
        while True:
            try:
                if pool is None:
                    pool = pool_factory()
                    await pool.open(wait=False)
                free = MAX_IN_FLIGHT - len(in_flight)
                busy = busy_organizations(org_of.values())
                counts = in_flight_counts(org_of.values())
                claims = await claim_due(pool, free, busy, counts) if free > 0 else []
                for claim in claims:
                    task = asyncio.create_task(_process_logged(pool, claim))
                    in_flight.add(task)
                    org_of[task] = claim.org_id
                    task.add_done_callback(_done)
                backoff = 0.5
                if claims and len(claims) == free:
                    if in_flight and len(in_flight) >= MAX_IN_FLIGHT:
                        await asyncio.wait(in_flight, return_when=asyncio.FIRST_COMPLETED)
                    continue  # more may be due right now
                if in_flight:
                    await asyncio.wait(in_flight, timeout=IDLE_POLL_SECONDS, return_when=asyncio.FIRST_COMPLETED)
                else:
                    await asyncio.sleep(IDLE_POLL_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("webhook delivery: cycle failed (%s); retrying", type(exc).__name__)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, MAX_ERROR_BACKOFF_SECONDS)
    finally:
        for task in list(in_flight):
            task.cancel()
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
        max_size=POOL_MAX_SIZE,
        open=False,
        check=AsyncConnectionPool.check_connection,
    )


def start_delivery_worker() -> asyncio.Task:
    """Start this process's delivery loop (call from the app lifespan). Never raises."""
    return asyncio.get_running_loop().create_task(run_forever(_default_pool), name="webhook-delivery")
