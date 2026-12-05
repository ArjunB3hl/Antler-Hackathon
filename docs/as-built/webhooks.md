# Webhooks — as built

Owner: webhooks writer (branch `area-webhooks`). Spec section: "Webhooks" and the `WEBHOOK_*` rows of "Environment variables". Everything lives in `app/webhooks/`; migration `0008_webhooks.sql`.

## Built

### Producer API (shared contract 2)

```python
from app.webhooks.events import record_event
async with conn.transaction():
    ...  # the producer's own change
    await record_event(conn, org_id=org_id, event_type="order.paid", data={"order": order_json})
```

- It runs **inside the producer's transaction, on the producer's connection**. It writes one `webhook_events` row, the logical event. Its `body` is the exact JSON every attempt sends, `{"id","type","created_at","data"}`, serialized once (compact, ASCII). It also writes one `webhook_deliveries` row per live (not deleted) webhook of that org subscribed to that type, created by a single `INSERT … SELECT` with `UNIQUE (webhook_id, event_id)`. Both commit or roll back with the producer's change.
- **Duplicates are prevented per generated event id, not per business transition.** Every call creates a new event with a new id, and that event gets exactly one delivery row per subscribed webhook. Producers call `record_event` once, on the winning state transition (for example inside the transaction whose conditional `UPDATE … WHERE status = 'pending'` succeeded). A producer that called it twice would emit two events.
- **Ticket codes are never sent.** Every key named `code`, at any depth and inside lists, is removed from a deep copy of `data` before the body is serialized and stored. The caller's dict, and so its HTTP response, is not changed.
- Programming errors raise before any SQL runs: an unknown type or non-dict `data` raises `ValueError`, and a connection not inside an open transaction raises `RuntimeError`, so an event can never be silently detached from its change. Values that are not JSON (`datetime`, `NaN`) raise `TypeError`/`ValueError`.
- It does no network I/O, no commit and no explicit locks, and logs nothing. Its foreign-key inserts take only `FOR KEY SHARE` on `organizations` and `webhooks`, which is compatible with producers' `FOR NO KEY UPDATE` locks.

### Addendum A: ticketed event and recipients

- Producers pass `ticketing_event_id=<events.id>` (keyword-only, optional): the Gatehouse event the order, ticket or waitlist entry belongs to, not the notification id. It is stored on `webhook_events.ticketing_event_id`.
- Recipients are chosen once, in the producing transaction, and stored as `webhook_deliveries` rows, so a retry never reaches a webhook that was not chosen when the event fired, and nothing is backfilled:
  - **owner-created** webhooks subscribed to the type: always (as before);
  - a **lead-created** webhook: only if its creator leads the ticketed event at that moment, meaning the creator is in `app.teams.lead_user_ids(conn, events.team_id)` (a lead of the event's team or an ancestor) or is an org owner now. An event with no team, an event of another org, or `ticketing_event_id=None` reaches no lead-created webhook (fail closed).
- Cost: with no ticketed event, one statement after the event insert (owner fan-out). With one, the owner fan-out and a probe for subscribed lead-created webhooks share a single statement; the event's team, its leads and current owners are read only when that probe finds a creator.
- `webhooks.created_by` and `webhooks.created_as` (`owner` | `lead`, migration `0017_webhook_creator.sql`) record who created a webhook and in which capacity, fixed at creation. Rows from before 0017 are owner-created with `created_by` NULL.

### Routes (owner; team leads for their own webhooks)

| Route | Result |
| --- | --- |
| `POST /api/orgs/{orgId}/webhooks` `{url, events}` | `201 {"webhook": {...}, "secret": "..."}`. The secret is shown only here. |
| `GET /api/orgs/{orgId}/webhooks` | `200 {"items": [webhook...], "next_cursor"}`, oldest first, without secrets |
| `DELETE /api/orgs/{orgId}/webhooks/{webhookId}` | `204`. Afterwards the webhook is 404 on every route and its pending deliveries stop. |
| `GET /api/orgs/{orgId}/webhooks/{webhookId}/deliveries` | `200 {"items": [attempt...], "next_cursor"}`, every HTTP attempt, oldest first |

- Webhook object: `{"id", "org_id", "url", "events", "created_at"}`. `events` must be a non-empty list of the spec's five types or Addendum B's `ticket.transferred` (`app.webhooks.events.EVENT_TYPES`). An unknown value gives 400, and duplicates are collapsed (first occurrence order kept).
- Attempt object: `{"id", "event_id", "event_type", "attempt", "status_code", "created_at"}`. `status_code` is `null` when there was no response (timeout, refused connection, blocked or unresolvable address).
- Order: 401 → 404 (unknown or malformed org, non-member, unknown, deleted or other-org webhook) → 403 (staff) → 400 (body, URL policy). A staff member asking for an unknown webhook gets 404, and a staff member's POST gets 403 before the body is read.
- Addendum A (`app.teams.load_scope`, `scope.is_lead`): an org owner manages every webhook, as before. A staff member who leads a team creates lead-created webhooks and lists and deletes only those they created; any other webhook (an owner's, another lead's) is 404 to them, the same body as unknown. Other staff, including a lead who has left their last lead role, get 403. The deliveries history stays owner-only: a lead gets 403 on their own webhook and 404 on anyone else's. Create checks the capacity before the body and again, under the membership lock, in the inserting transaction, and records the capacity held then. The list filter is applied in SQL in the same snapshot as the membership and scope check, on every page.
- The secret is `secrets.token_urlsafe(32)` (256 bits). It is stored in `webhooks.secret` because it keys the HMAC and must be recoverable. It never appears in a list, a log line or an error.
- Lists use the shared `app.pagination` (`read_page`/`finish_page`) with scopes `org-webhooks:{org_id}` and `webhook-deliveries:{webhook_id}`.
- Delete soft-deletes (`deleted_at`) because attempts and deliveries reference the row. In one transaction (membership locked `FOR SHARE`) it also closes the webhook's pending deliveries as `failed` and clears their leases, so a send already in flight cannot record its outcome.

### URL policy (`app/webhooks/urlpolicy.py`): one policy, used at registration and at delivery

- **Syntax:** printable ASCII, at most 2,048 characters, no whitespace or backslash; `http`/`https`; a host; no userinfo; port 1..65535; the host is an IP literal or a DNS-style name.
- **Addresses:** only global unicast addresses pass. An explicit network list decides first (so behaviour does not depend on the Python version's `ipaddress` tables), and `is_global` is a catch-all. Blocked: loopback, RFC 1918, ULA, link-local (cloud metadata `169.254.169.254`, AWS IPv6 `fd00:ec2::254`), CGNAT `100.64/10` (Alibaba `100.100.100.200`), `0.0.0.0/8`, `::`, multicast, reserved, documentation, benchmark and `192.0.0.0/24` (Oracle metadata). IPv4-mapped IPv6 is judged by its IPv4 address. IPv4-compatible, NAT64, 6to4 and Teredo are blocked outright, as are scoped (zone id) IPv6 addresses.
- **Numeric IPv4 forms** (`2130706433`, `0x7f.1`, `0177.0.0.1`, `127.1`, `0`) are converted with `inet_aton`, the same reading the resolver applies, then judged and connected to as that address. They never depend on DNS.
- **Explicit tri-state verdict:**
  - `FORBIDDEN`: bad syntax or scheme, a forbidden literal, or ANY forbidden DNS answer.
  - `PERMITTED`: every answer vetted global, or the hostname is exactly (case-insensitively) in `WEBHOOK_ALLOWED_HOSTS`.
  - `UNVERIFIED`: NXDOMAIN, resolver error or timeout.
- **Registration** resolves in a dedicated 16-thread pool with a 2-second bound, so a slow DNS server cannot stall the event loop. **Delivery** runs each lookup in its own short-lived thread with a 2-second bound that starts when the lookup starts, so it never queues behind another tenant's slow names. It holds no database connection meanwhile and re-checks the owner role, locked, before inserting. `FORBIDDEN` → 400. `PERMITTED` and `UNVERIFIED` → 201. No verdict is stored or cached anywhere.
- **Delivery** resolves afresh on every attempt (bounded), vets every answer, and connects only to the `PERMITTED` addresses. `UNVERIFIED` or `FORBIDDEN` sends nothing and is recorded as a failed attempt with `status_code: null`, then retried on the schedule (fail closed). An allow-listed host is resolved at delivery too, to get an address, but its answers are not vetted.

### Delivery (`app/webhooks/delivery.py`)

- **One background loop per API worker process**, started by one lifespan line (`start_delivery_worker()`), with its **own pool** (1–4 connections), so deliveries never starve request handlers and request load never stalls deliveries. The loop never raises into the server. Every error is logged as a fixed message with the exception type only, then it backs off (0.5 s doubling to 10 s) and continues, which covers database outages and restarts.
- **Claim:** one short transaction selects due rows (`status = 'pending' AND next_attempt_at <= clock_timestamp() AND (lease_until IS NULL OR lease_until < clock_timestamp())`) `ORDER BY next_attempt_at … FOR NO KEY UPDATE SKIP LOCKED`, sets `lease_until = clock_timestamp() + 15 s`, and commits. Rows are claimed only while one of 16 in-flight slots is free, and claiming is continuous, so one slow send never delays other due deliveries.
- **Send:** outside any transaction, with no pooled connection held, in a sender thread. It is a `POST` of the stored body bytes with `Content-Type: application/json`, `X-Gatehouse-Timestamp` (Unix seconds at send time) and `X-Gatehouse-Signature: sha256=<hex HMAC-SHA256(secret, timestamp + "." + raw_body)>`.
  - **Pinned address:** `socket.connect` goes to the vetted IP itself. For https, TLS wraps that socket with `ssl.create_default_context()` (certificate and hostname verification on) and `server_hostname` = the URL's hostname (SNI). The `Host` header is the URL's host. There is no second lookup between vetting and connecting.
  - **Redirects** are never followed. `http.client` does not follow them, and a 3xx is recorded as a failed attempt with its status.
  - **Timeout:** at most 5 seconds in total for connect, TLS, send and response. Socket timeouts are set to the remaining budget, and a timer shuts the socket down at the deadline, so a trickling server cannot stretch it. The resolution before it has its own 2-second bound.
  - At most 4 KiB of the response body is read, then ignored.
- **Record:** one transaction updates the delivery, fenced on `lease_until = <the lease this worker set> AND attempts = <the count it saw>`, and inserts the `webhook_attempts` row (`UNIQUE (delivery_id, attempt)`). A worker that lost its lease (webhook deleted, or lease expired) records nothing.
- **Outcome:** 2xx → `delivered`. Otherwise attempt n (1..4) → next attempt after `WEBHOOK_RETRY_BASE_SECONDS × 2^(n−1)`, measured from when the outcome is recorded. After the 5th failure → `failed` for good.
- **Restarts:** a worker that dies mid-send leaves its lease, which expires after 15 s, and the delivery is claimed again with the same event id and byte-identical body. The logical delivery stays one row per (webhook, event). The receiver may see that one event twice (at least once).
- **Why the standard library:** `http.client` over a socket we connect ourselves gives exact control over which IP is connected (the vetted one), SNI and Host, no redirect following, and no proxy or environment surprises, with no new dependency.
- **Logs:** fixed messages only (`webhook delivery: cycle failed (<Type>)`). Never a URL, query string, secret, body or status.

### Compose

`docker-compose.yml`, service `api`, adds:

```yaml
    extra_hosts:
      - "host.docker.internal:host-gateway"
```

This makes a receiver on the Docker host reachable as `host.docker.internal` on Linux too (Docker Desktop already provides the name). It grants nothing by itself: that host's address is private, so it is reachable only when `WEBHOOK_ALLOWED_HOSTS` lists it.

## How to test

Run the dev stack with a small retry base and the host receiver allow-listed:

```sh
dc(){ docker compose -p gatehouse-d-dev -f docker-compose.yml -f <override> "$@"; }
WEBHOOK_ALLOWED_HOSTS=host.docker.internal WEBHOOK_RETRY_BASE_SECONDS=0.5 dc up -d --build
APP_BASE_URL=http://127.0.0.1:18087 \
GATEHOUSE_COMPOSE='docker compose -p gatehouse-d-dev -f docker-compose.yml -f <override>' \
WEBHOOK_TEST_RETRY_BASE=0.5 .venv/bin/python -m pytest -q tests/test_webhooks_*.py
```

| File | Kind | Covers |
| --- | --- | --- |
| `tests/test_webhooks_events_unit.py` | unit | event types; deep `code` stripping without mutating the input; body keys, order and bytes; unknown type, non-dict data, or no open transaction → raise before SQL |
| `tests/test_webhooks_urlpolicy_unit.py` | unit | every blocked address class (v4, v6, mapped, NAT64, 6to4, Teredo, metadata); syntax rules; numeric IPv4 forms; allow-list exactness and case; FORBIDDEN / PERMITTED / UNVERIFIED; resolver timeout bounded; registration verdict not reused at delivery |
| `tests/test_webhooks_delivery_unit.py` | unit (local receiver) | retry schedule; outcome table; signature against an independent HMAC; exact body and headers; non-2xx; redirect not followed; timeout → `None`; refused; blocked or rebinding address → nothing sent; NXDOMAIN and resolver timeout → no connection; https connects to the vetted IP with SNI = the original hostname and exactly one lookup |
| `tests/test_webhooks_events_db.py` | database-assisted | real `record_event` in the api container: fan-out only to live subscribed same-org webhooks; rollback → no rows; unknown type; refused outside a transaction; 50 concurrent producers → 50 events and 100 unique deliveries |
| `tests/test_webhooks_routes.py` | HTTP (+ database-assisted parts) | create shape; secret once, absent from lists and logs; allow-list case-insensitive; ~30 blocked or malformed URLs → 400; body validation; 401/404/403 on every route; tenant isolation; delete; pagination and foreign cursors; attempts list shape |
| `tests/test_webhooks_delivery_db.py` | database-assisted, end to end | signed delivery verified independently, stored bytes = sent bytes, no codes; 5 attempts on the schedule (lower bounds) then stop; redirect not followed; 5-second timeout → `null` then retry; only subscribed same-org webhooks receive; delete stops deliveries; 50 concurrent events → each delivered exactly once per webhook; blocked addresses at delivery (`127.0.0.1:8080`, `db:5432`) never contacted; `restart api` mid-delivery → one logical delivery with identical bytes; logs hold no URL, secret or body |
| `tests/test_webhooks_teams.py` | HTTP (+ database-assisted parts) | Addendum A: owner and two leads each manage only what is theirs; staff who lead no team 403 (before body validation), outsiders 404; lead create keeps the URL policy and one-time secret; deliveries history owner-only; a lead who leaves their last team keeps but cannot manage their webhooks; a lead's webhook receives only events they lead (child teams included); a removed lead gets nothing while ineligible and nothing is backfilled; an already chosen delivery still retries; a lead promoted to owner receives teamed events but not unassigned ones; owner webhooks and events without a ticketed event behave as before |
| `tests/test_webhooks_producers.py` | HTTP, end to end through the real producers | `order.paid` (pay), `order.refunded` + `waitlist.promoted` (refund), `ticket.checked_in`, `event.cancelled` with its refunds; each `data` equals the object the triggering route returned (ticket codes removed); a zero-total order fires no `order.paid` (as built); a receiver that stalls 7 s never slows pay, refund or check-in; event cancel (Arjun, 15:45 ET): each `order.refunded` carries `{"refund", "order"}` with the direct refund's key set, `amount_cents` = price + fee + tax of the tickets it voided (= the order's refund ledger entry), its `ticket_ids`, and the order `refunded`; a repeat cancel (409 `event_cancelled`) adds no event, delivery or ledger entry |
| `tests/test_webhooks_transfer.py` | HTTP through `POST /api/tickets/{id}/transfer` (+ one database-assisted test) | Addendum B `ticket.transferred`: subscription accepted; one signed event whose `data` is the ticket without its code plus `from_email` and `to_email`, with neither the old nor the new code anywhere; recipients at the moment of transfer; failed transfers fire nothing; a retry resends identical bytes; rollback after the event row leaves nothing |
| `tests/test_webhooks_pagination.py` | HTTP + database-assisted setup | webhook list and deliveries list: default page 50, `limit` above 100 clamped to 100 (101 rows each) |

Every test module that talks to a stack skips unless `APP_BASE_URL` is set (it never falls back to port 8080), and database-assisted tests skip unless `GATEHOUSE_COMPOSE` is set. Timing assertions are lower bounds and ordering only, so they hold on a slow host.

## Not built / limits

- No per-org cap on the number of webhooks, and no manual redelivery route. Neither is in the spec.
- Delivery is at least once. After a crash mid-send, the receiver can see the same event id twice, as one logical delivery.
- Attempts and events are kept indefinitely (no retention sweep).
- `order.refunded` has one shape on every path: `data = {"refund": ..., "order": ...}`, the refund object being the refund route's 201 `refund` (`id, order_id, amount_cents, ticket_ids, created_at`). On an event cancel that refund is a real refund row written by the cascade (`app/event_cancel.py`, refunds lane), fees included (Arjun, 15:45 ET).
- A zero-total order (every line priced 0) is `paid` at creation and fires **no** `order.paid` (as built; the order route has no producer on that path, `app/routes/orders.py`). Open with Arjun: the alternative fires `order.paid` with the order as `data`. Pinned by `test_zero_total_order_fires_no_order_paid_as_built`.
- The secret is stored in plaintext in the database, because HMAC signing needs the key itself. Encrypting it with a key held in the same database would add nothing.
- IDN (non-ASCII) hostnames are rejected. Use the punycode form.
