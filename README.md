# Gatehouse

Gatehouse is the backend API for a multi-tenant event ticketing platform. Organizations publish events, attendees reserve and buy tickets, and staff check them in. The organizer’s [build spec](event/spec.md) is the source of truth. This checkout holds the official brief, the agent configuration, and the service built so far: a Compose stack (Postgres plus the API) that answers `GET /api/health`, `POST /api/auth/register`, `GET /api/me`, `POST /api/orgs`, `GET /api/orgs/{orgId}`, event creation, ticket-type creation, publishing and the public event read. The rest of the spec is still to be built; see [Known limitations](#known-limitations-and-submission).

**Start here in T3 Code.** Open this repository, choose Claude Fable 5.2 at high effort, and paste the [Fable kickoff prompt](HARNESS.md#fable-kickoff-prompt). The first handoff is a running API with a persistent user that survives a Compose restart.

## Integration status

This section describes the integrated tree and takes precedence over the older route lists in the introduction and in [Known limitations](#known-limitations-and-submission). It covers the base (boot, registration, `/api/me`, org create and read, event create, ticket types, publishing, the public event read) plus every merged change area. 16 of the spec's 44 routes are mounted.

| Area | Built | Not built yet | Details |
| --- | --- | --- | --- |
| Orders and payments | `POST /api/events/{eventId}/orders` (holds, idempotency, sales windows, zero-total orders) and `GET /api/orders/{orderId}`; migration `0005` | Pay, cancel, buyer and org order lists, `GET /api/me/tickets`, ledger read, background expiry sweep | [As built (slice 3, step A)](#as-built-slice-3-step-a) |
| Identity and events | Signed-cursor pagination (`app/pagination.py`, migration `0006`); `POST /api/auth/login` with the login rate limit (migration `0003`); `POST /api/auth/logout`; `GET /api/orgs` | Member routes; org event list and detail; `PATCH` event and ticket type; public event list | [docs/as-built/identity-events.md](docs/as-built/identity-events.md) |
| Door | Event covers: `PUT /api/orgs/{orgId}/events/{eventId}/cover`, `GET /api/events/{eventId}/cover`, `cover_url` on event objects (migration `0007`) | Check-in, attendee list, CSV import and export | [docs/as-built/door.md](docs/as-built/door.md) |
| Webhooks | Webhook tables and the in-transaction producer API `app.webhooks.events.record_event` (migration `0008`); no route yet | Webhook routes, delivery, signing, retries, attempt history; producers do not call `record_event` yet | No as-built document yet |
| Refunds, waitlist, event cancel | Nothing merged yet | Refunds, waitlist routes, event cancellation and its cascade | — |

Running the full suite against a stack: `APP_BASE_URL` is required, because the newer test files refuse to run without it. Database-assisted tests take their command from `GATEHOUSE_COMPOSE` (older files) and `GATEHOUSE_PSQL` (newer files). Neither has a default, and the tests skip when it is unset:

```sh
export GATEHOUSE_COMPOSE="docker compose -p <project> -f docker-compose.yml -f <override>"
export GATEHOUSE_PSQL="$GATEHOUSE_COMPOSE exec -T db psql -U gatehouse -d gatehouse"
.venv/bin/python -m pip install -r requirements-test.txt -r requirements.txt   # the *_unit.py files that import the app need it
APP_BASE_URL=http://127.0.0.1:<port> .venv/bin/python -m pytest -q tests/
```

## Runtime contract

From a fresh clone, `docker compose up` must bring up all dependencies and serve `GET http://localhost:8080/api/health` with HTTP 200 and `{"status":"ok"}` within 60 seconds. Keep data through `docker compose restart` and support a clean reset with `docker compose down -v` followed by `up`. Set the specified Compose defaults for `ORDER_HOLD_SECONDS` (600), `WEBHOOK_RETRY_BASE_SECONDS` (2) and `WEBHOOK_ALLOWED_HOSTS` (empty).

## Architecture and build order

### As built (slice 1)

**Services.** `docker compose up` starts two containers. `db` is Postgres 17; it sits only on an internal Compose network and publishes no port. `api` is a Starlette app served by uvicorn with 4 worker processes; it is the only published service (`localhost:8080`). The API container runs read-only, as a non-root user, with all Linux capabilities dropped.

**State.** Postgres is the single owner of durable state. The API workers are stateless: each holds only a psycopg 3 async connection pool, so any worker can serve any request and a restart loses nothing. Data lives in the `pgdata` volume and survives `docker compose restart`; `docker compose down -v` erases it.

**Database secret.** No credential is stored in the repo. On first boot the `db` entrypoint writes 32 random bytes (hex) into the `dbsecret` volume, readable only by root and the postgres group. Postgres reads it through `POSTGRES_PASSWORD_FILE`; the API mounts the volume read-only and reads it through `DATABASE_PASSWORD_FILE`. `down -v` removes the secret together with the data.

**Boot.** The API container waits for the database health check, then `python -m app.migrate` applies any pending SQL file in `app/migrations/` (each in its own transaction, under an advisory lock) before uvicorn opens port 8080. If a migration fails, the server never starts. Migrations are `.sql` files or, when SQL cannot express the change, `.py` files exposing `migrate(conn)`. `0002_casefold_email_keys.py` recomputes every email key with the case fold; if two existing accounts would then share a key, it changes nothing, prints only the count and the user ids, and exits non-zero, so the API does not start. To resolve it, an operator looks up those ids (`docker compose exec db psql -U gatehouse -d gatehouse -c "SELECT id, email, created_at FROM users WHERE id IN (...)"`), decides which account keeps the address, deletes the other accounts or changes their `email` and `email_normalized` to an address of their own, and runs `docker compose up -d` again. `GET /api/health` returns 200 only when the database answers `SELECT 1`, otherwise 503.

**Request flow.** `app/routes/` holds one function per route. Every handler runs the same checks, written top to bottom in its body, in the spec's precedence order: authenticate (401) → load the resource (404) → check permission (403) → parse and validate the body (400) → detect state conflicts (409). Bodies are read by an explicit `read_json_object(request, Model)` call (`app/http.py`): at most 1 MiB (otherwise 413), strict UTF-8 JSON, a top-level object, then a strict Pydantic model that forbids unknown fields and wrong types. Every failure is rendered by `app/errors.py` as `{"error": {"code", "message"}}`; validation messages name fields but never echo submitted values. Unknown paths, wrong methods and trailing-slash variants are 404 `not_found`, never redirects.

**Passwords and tokens.** Passwords are hashed with argon2id (19 MiB, 2 passes, 1 lane) in a worker thread, at most two at a time per process, so the event loop never blocks. Registration inserts the user and their first session in one transaction; a unique index on the email's comparison key (Unicode case fold with NFC normalization, from `app.identity.email_key`, the only function that derives it) makes concurrent duplicate registrations end in exactly one 201 and one 409 `email_taken`. A session token is 256 random bits (`secrets.token_urlsafe(32)`); the database stores only its SHA-256 digest with an expiry 24 hours ahead set by the database clock. `Authorization: Bearer <token>` is checked with one indexed query that also rejects expired and revoked sessions.

**Logging.** `app/logging_setup.py` owns all log output; `python -m app.serve` starts uvicorn (parent and all 4 workers) with its configuration, uvicorn's own access log is off, and the migrator applies the same configuration. Per request, exactly one access line is written by `app.main.AccessLog`: the method (from an allow-list, otherwise `OTHER`), the matched route's path template (for example `/api/me`; parameterised routes show their template, such as `/api/orgs/{org_id}`, never the values), the status and the duration in ms. The template is resolved once per request by running the router's own matching over the route table (`app/route_labels.py`); an unknown path, a wrong method or a trailing-slash variant is logged as the constant `<unmatched>`. No part of the request target as sent (path, path-parameter values, query string) is logged, nor are headers (including `Authorization`), request bodies, passwords, tokens or hashes. Every record is one line: control characters are escaped, and a redaction filter masks `Bearer ...` and `password=`/`password:` values as a second line of defense. An unhandled exception is logged once, by `app.errors.handle_unexpected`, with the method and route template (or `<unmatched>`), its type, the types of chained causes, `file:line:function` frames and a random `error_id`, never its message, source lines or locals; uvicorn does not log it again, and the client gets the fixed 500 body. Records from the database driver (`psycopg`, `psycopg.pool` and their child loggers) are kept from WARNING up and each is replaced by a fixed message plus the exception type only, for example `psycopg.pool: database pool: connection attempt failed (OperationalError)`; connection strings, host and user names and server messages never appear. A failed migration prints one line with a fixed category, the migration version, the exception type and, for database errors, the SQLSTATE, never the error text, statement or connection string; the case-fold refusal from `0002` prints only a count and user ids. Postgres runs with `log_error_verbosity=terse`, `log_min_error_statement=panic`, `log_min_messages=log` and `log_statement` off (its default), so the db log never holds statement text, DETAIL lines (which quote values such as a duplicate key) or ERROR/WARNING messages (which can quote identifiers or values); it keeps LOG, FATAL and PANIC lines such as startup and shutdown.

### As built (slice 2, step 1)

**Routes.** `POST /api/orgs`, `GET /api/orgs/{orgId}`, `POST /api/orgs/{orgId}/events`, `POST /api/orgs/{orgId}/events/{eventId}/ticket-types`, `POST /api/orgs/{orgId}/events/{eventId}/publish` and the public `GET /api/events/{eventId}`. Handlers live in `app/routes/orgs.py` and `app/routes/events.py`; shared field rules in `app/validation.py`.

**Orgs and the membership check.** Creating an org inserts the org and the creator's `owner` membership in one transaction; the unique index on `slug` decides duplicates, so two simultaneous creations of one slug end in one 201 and one 409 `slug_taken`. Every org-scoped handler goes through one helper, `app.orgs.require_member(conn, org_id, user, allowed_roles)`: a path id that is not a well-formed id, an unknown org and an org the caller does not belong to are all the same 404 `not_found`; a member whose role is not allowed gets 403 `forbidden`. It returns the caller's role, so a route where a missing sub-resource must answer 404 before a role check answers 403 can pass every role and check the role afterwards. The org object carries the caller's `role`.

**Event state and the event-row lock.** Postgres owns all state. An event row owns its status (`draft`, `published`, `cancelled`). Every change to an event or to its ticket types runs in one transaction that first re-checks the caller's membership (holding that row `FOR SHARE`), then locks the event row with `SELECT ... FOR NO KEY UPDATE`, then checks the status, then writes. That single lock serializes publish, edits, cancel and ticket-type changes for one event (orders take the same row `FOR SHARE`, which conflicts with it but not with other orders; `NO KEY UPDATE` rather than `UPDATE` so inserts of rows that reference the event by foreign key are not blocked), so, for example, adding a ticket type cannot interleave with a cancel. Handlers check membership and that the event belongs to the org in the path first (404), release the connection, read and validate the body (400), and only then open the write transaction (409), so no pooled connection waits on a slow client. Publishing needs at least one ticket type (409 `no_ticket_types`), returns the event unchanged if it is already published, and refuses a cancelled event (409 `event_cancelled`). The public read returns only published events; draft, cancelled, unknown and malformed ids are all 404, and any `Authorization` header is ignored.

**Inventory counters.** A ticket-type row owns its inventory: `quantity`, plus `sold` and `held` counters with a database `CHECK (sold + held <= quantity)`, so Postgres itself refuses an oversell. `remaining = quantity - sold - held` is computed in SQL. `sold`, `held` and the internal `seq` ordering column are never returned. Prices and quantities are range-checked in the app before the database sees them (strict integers: `true`, `1.5` and `10.0` are rejected).

**Time zones** (`app/timeutil.py`, standard library only, with the zone database pinned through the `tzdata` package). `timezone` must be an exact, case-sensitive member of `zoneinfo.available_timezones()`; no other string reaches `ZoneInfo`. Local times must be `YYYY-MM-DDTHH:MM` or `YYYY-MM-DDTHH:MM:SS` and a real date and time. The local time is attached to the zone with `fold=0`, converted to UTC and back: if the wall time does not survive the round trip it was skipped by a DST jump and the answer is 400 `invalid_local_time` (for example `2027-03-14T02:30` in `America/Toronto`). A repeated fall-back time resolves to the earlier instant (`2027-11-07T01:30` Toronto → `05:30:00Z`). `ends_at` must be after `starts_at`, compared as UTC instants. Local strings are stored and returned exactly as sent; `starts_at`/`ends_at` are returned in UTC. `sales_start`/`sales_end` need `Z` or an explicit offset and are normalised to UTC (fractional seconds are dropped so the stored value equals the returned one).

### As built (slice 3, step A)

**Routes.** `POST /api/events/{eventId}/orders` (needs `Authorization` and exactly one `Idempotency-Key` header) and `GET /api/orders/{orderId}` (the buyer, or any member of the event's org; anyone else 404). Handlers in `app/routes/orders.py`; serializers and ticket issuing in `app/orders.py`; idempotency records in `app/idempotency.py`; hold release and expiry in `app/inventory.py`; tables in `app/migrations/0005_orders.sql`.

**Create-order order of checks.** 401 → replay → 404 → 400 → 409, and every check precedes every write:
1. authenticate; read the key and body, holding any 400;
2. if both parsed and a record exists for (caller, key) with the same fingerprint, return the stored response byte for byte (even if the event has since sold out, or has been cancelled: the record is looked up once more before the hidden-event 404);
3. the event must be well-formed, exist and be published (404), then the held 400 is raised;
4. every overdue pending order of this event holding one of the requested ticket types is expired, in short batches of 100 looped until a batch finds none (each its own transaction: event row `FOR SHARE`, then the due orders in ascending id with blocking `FOR NO KEY UPDATE`, then ticket types ascending), so an expired hold never causes a false `sold_out`, however many other overdue orders the event has and even while another request is busy releasing the same hold; ids naming another event's ticket types touch nothing there (the query binds the path event too);
5. one transaction: a transaction-scoped advisory lock on a 64-bit hash of (caller, key), then the record is looked up again (replay, or a remembered conflict); the event row `FOR SHARE` (still published, else 404); the requested ticket-type rows `FOR NO KEY UPDATE` in ascending id in one statement (an id that is malformed, unknown or of another event → 400 `validation_error`; a summed quantity over `max_per_order` → 400 `max_per_order_exceeded`); then the 409s in order: `idempotency_conflict`, `sales_closed` (read with `clock_timestamp()` after the locks: before `sales_start`, at or after `sales_end`, or at or after the event's start), `sold_out`;
6. only then writes: `held += qty` per type, the order (`pending`, `expires_at = now + ORDER_HOLD_SECONDS`, default 600), its items and the idempotency record holding the exact response text. A zero-total order is `paid` at once: `sold += qty`, one ticket per unit, no ledger entry.

**Lock order.** Everywhere: idempotency advisory lock → organization → membership → event row → order rows (ascending id) → ticket-type rows (ascending id) → ticket rows. Every transaction that touches an event's orders or inventory (create-order, its expiry pre-step, pay; later order cancel and the sweep) takes the event row `FOR SHARE` first, so the event-cancel cascade (event `FOR NO KEY UPDATE`, then orders, then ticket types) can never meet them half-way. Two buyers whose orders name the same two types in opposite order therefore never deadlock (50 opposite-order pairs in the tests, no 5xx). The expiry sweep (`app.inventory.expire_due_orders`) locks due pending orders with `FOR NO KEY UPDATE SKIP LOCKED`, marks them `expired`, then releases the summed units per ticket type across the whole batch in one ascending pass, so it keeps the same order even when the batch's holds cross. As a backstop, both create-order transactions rerun from the start (up to 4 attempts) if Postgres ever aborts one as a deadlock victim or for serialization (`app/txretry.py`). The database `CHECK (sold + held <= quantity)` remains the last line of defence.

**Idempotency.** Keys are scoped per user: the same key from two users makes two orders. The fingerprint is SHA-256 of canonical JSON of the event id and the lines merged per ticket type and sorted, so a replay with lines reordered or split (`[A×2]` vs `[A×1, A×1]`) is the same request. The same key with a different body, or for another event, → 409 `idempotency_conflict`. Only 201s are recorded, in the same transaction as the order; a request that fails (400, 409 `sold_out`, ...) records nothing and does not use up its key. Records are kept indefinitely (the spec asks for at least 24 hours).

**Lines.** There is no cap on the number of raw lines: lines are merged per ticket type first, so one line of 150 and 150 lines of 1 are the same request (the 1 MiB body limit bounds the work); an empty `items` list is 400.

**Reading an order.** `GET /api/orders/{orderId}` reads the order, its items and its tickets in one `REPEATABLE READ, READ ONLY` transaction, so a pay committing at the same moment is seen entirely or not at all.

**Order shape.** `{"order": {...}, "tickets": [...]}`; the order has `id, user_id, event_id, status, items, total_cents, expires_at, card_last4, paid_at, created_at`, and `items` are `{ticket_type_id, quantity, unit_price_cents}` merged per type, listed in ticket-type creation order. Ticket codes are `secrets.token_urlsafe(24)` (192 random bits).

**Ledger.** `ledger_entries` is append-only: a trigger refuses `UPDATE` and `DELETE`, and a unique partial index allows one payment entry per order. Payment and the ledger read arrive in step B; the background expiry sweep, cancel and the buyer and org order lists in step C (today expiry runs only as the per-event pre-step of create-order).

### As built (slice 3, step B)

**Pay.** `POST /api/orders/{orderId}/pay` with `{"card_number": ...}` → `200 {order, tickets}`. Order of checks: 401; unknown or malformed order, or a caller who is neither the buyer nor an owner or staff of the event's org → 404; an owner or staff member who is not the buyer → 403; body not exactly `{card_number}` → 400 `validation_error`; `card_number` anything but the exact string `4242424242424242` or `4000000000000002` (another string, a number, null, a list) → 400 `invalid_card`. Then one transaction (rerun if chosen as a deadlock victim): lock the event row `FOR SHARE`, then the order row `FOR NO KEY UPDATE`; not `pending` → 409 `invalid_order_state` (also for the decline card); `expires_at` at or before `clock_timestamp()` → the order is expired and its hold released, that is committed, and then 409 `invalid_order_state` (pay never relies on the sweep); decline card → 402 `payment_declined`, nothing changes and the hold stays; success card → per item, in ascending ticket-type id, `held -= q, sold += q`; the order becomes `paid` with `paid_at` and `card_last4 = "4242"`; one ticket per unit (holder = the buyer's stored email and name, price = the item's unit price, code `secrets.token_urlsafe(24)`); one `payment` ledger entry for `total_cents` on the event's org. A second pay waits on the row lock, then sees `paid` → 409, so ten racing pays give one 200 and nine 409s with one set of tickets and one ledger entry (and the unique partial index on `ledger_entries(order_id) WHERE type = 'payment'` would refuse a second entry regardless). The card number is never stored (only the last four digits of the success card), never logged and never echoed in an error. The `order.paid` webhook event is recorded with `record_event` inside this same transaction, so it exists exactly when the payment commits (racing pays record one event; its body carries no ticket codes).

**Lock strength.** Every explicit exclusive row lock is `FOR NO KEY UPDATE`. Inserting a ticket takes `FOR KEY SHARE` on its event, order and ticket type, which does not conflict with `FOR NO KEY UPDATE`; so a pay racing "add a ticket type" or "publish" on the same event, and a create-order racing "add a ticket type", never deadlock (50 rounds each in the tests, with Postgres's own `pg_stat_database.deadlocks` counter unchanged).

**Ledger.** `GET /api/orgs/{orgId}/ledger` (owner only; staff 403; non-member, unknown or malformed org 404) → `{"items", "next_cursor", "summary"}`, entries `{id, org_id, order_id, type, amount_cents, created_at}` oldest first through the shared pagination (`app/pagination.py`, scope `org-ledger:{orgId}`), and `summary = {gross_cents, refunded_cents, net_cents}` over the whole org. The membership check, the page and the summary come from one `REPEATABLE READ, READ ONLY` transaction, so the summary agrees with the entries and a just-removed owner sees nothing newer.

**Not built yet in this area.** The background expiry sweep, order cancel and the order lists (step C). Refunds, the waitlist and the event-cancel cascade belong to the refunds-waitlist area; `release_inventory` carries the marked `# WAITLIST:` hook line for them. Open: whether a zero-total order fires `order.paid` (marked in `app/routes/orders.py`).

### Build order

This is the proposed order of work. Replace these design notes with the implemented architecture and measured results as features land.

| Slice | What to implement | What Opus can check through the public API |
| --- | --- | --- |
| 1. Boot, identity and tenancy | Compose, readiness, persistent storage, registration, login/logout, membership, shared errors and cursor pagination. | Create two orgs. Verify that a member lacking permission gets 403 and an outsider gets 404 on the same private resource. Verify restart persistence and token revocation. |
| 2. Events and inventory | Draft, publish, public discovery, ticket types, sales windows and IANA time zones. | Publish with one ticket type, read its remaining quantity, then check a nonexistent local time and the earlier occurrence of an ambiguous time. |
| 3. Orders and payment | Make inventory holds atomic across line items. Normalize and retain successful idempotent requests. Issue tickets and ledger entries in the same transaction as mock payment. | Two buyers request the last unit. One receives 201, the other 409 `sold_out`. On fresh inventory, repeat equivalent requests with the same buyer and key and verify a single order. Check that a second payment cannot issue another ticket. |
| 4. Releases, refunds and cancellation | Expire holds, promote the waitlist, refund specific tickets and reconcile the org’s append-only ledger. Implement event cancellation across pending and paid orders. | A released unit goes to the first waiting buyer. Refunding one ticket changes its status and the ledger summary exactly once. Verify the same totals across pages and after restart. |
| 5. Door and files | Atomic check-in, attendees and search, CSV import/export and cover uploads. | Two scanners submit one code. One gets 200 and the other 409 `already_checked_in`. Verify import capacity, complimentary tickets, file limits and export format. |
| 6. Webhooks and load | Record each logical notification with its triggering transaction. Deliver asynchronously with signing, destination validation, bounded retries and durable attempt history. | Use a local receiver allowed by the test environment. Check signature, stable event ID and attempt history across restart. Measure the specified seven routes with 50 clients against the organizer’s dataset. |

A durable relational store is the proposed common owner for held inventory, orders, tickets, ledger entries and pending notifications. Fable should name the actual transaction boundaries and datastore once chosen. The scorer allocates 40 points to hidden tests, 25 to security, 15 to correctness under load, 10 to architecture and documentation, and 10 to speed. Speed requires at least 80% of hidden tests to pass. Security breaks ties.

## Run the tests

From the repo root, using Python 3.11 or newer:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-test.txt
.venv/bin/python -m pytest -q tests/test_harness.py
```

These tests exercise the HTTP helper against a disposable responder.

The product tests run against the running Compose stack (default `http://127.0.0.1:8080`, override with `APP_BASE_URL`). They create users with fresh random emails, so they can be rerun without resetting the database:

```sh
docker compose up -d --build
APP_BASE_URL=http://127.0.0.1:8080 .venv/bin/python -m pytest -q tests/
```

`tests/test_identity_unit.py`, `tests/test_logging_unit.py`, `tests/test_route_labels_unit.py` and `tests/test_identity_events_pagination_unit.py` need no running stack (the last two need the app requirements, `pip install -r requirements.txt`, and are skipped without them); the other product tests do.

To run against a stack on another address, set `APP_BASE_URL` (loopback only):

```sh
APP_BASE_URL=http://127.0.0.1:8080 .venv/bin/python -m pytest -q tests/
```

`tests/test_events.py` covers orgs, events, ticket types, publishing and the public read. Two of its tests, named `test_db_assisted_*`, write directly to Postgres through `docker compose exec db psql` to reach states the API cannot create yet (a staff membership, a cancelled event). They use the compose command in `GATEHOUSE_COMPOSE` (for example `GATEHOUSE_COMPOSE="docker compose -p myproject -f docker-compose.yml -f my.override.yml"`); there is no default: when it is unset they are skipped with a reason naming the variable, so they never touch a stack other than the one under test (helper: `tests/db_assist.py`). `tests/test_orders.py` and `tests/test_events.py` skip as a whole unless `APP_BASE_URL` is set explicitly, so a forgotten variable never sends them to port 8080. `tests/test_orders.py` covers creating and reading orders (races, replay, all-or-nothing, validation, precedence, sales windows); its `test_db_assisted_*` tests read order, ticket, ledger and counter rows, backdate `expires_at` to reach expiry without waiting 10 minutes, insert overdue orders in bulk and add staff memberships. `tests/test_orders_ledger.py` covers the ledger and the `order.paid` event; `tests/test_orders_pay.py` covers pay, free orders and the lock-strength races (shared helpers in `tests/orders_assist.py`); its database-assisted tests read ledger and ticket rows, add staff memberships, backdate `expires_at`, read `pg_stat_database.deadlocks`, simulate the event-cancel cascade, and count card-number occurrences in `docker compose logs` (the log text never leaves `tests/db_assist.py`; only a count does, and a failure message carries only that count). `tests/test_timeutil_unit.py` needs no running stack.

Result on December 5, 2026 (slice 2 step 1, dev stack): `217 passed` (110 in `tests/test_events.py` including both database-assisted tests, 36 in `tests/test_timeutil_unit.py`, and the 71 earlier tests).

The log-secrecy check (finding A2) runs only against a disposable Compose project that you name; it has no defaults, refuses the project name `gatehouse`, and checks that the project publishes the API on the given port before sending anything. It sends fresh random markers as query strings of a matched and an unmatched route, as an unmatched path segment and as a path-parameter value (when the build has a parameterised route), as a Bearer token, as passwords, email local parts and names in successful, rejected and duplicate registrations, and inside forged CR/LF paths. It then counts markers separately in the `api` container log, the `db` container log and the output of one-off migrator runs, and prints only counts. It also checks that access lines show the route template or `<unmatched>`:

```sh
.venv/bin/python scripts/check_log_markers.py --project gatehouse-logcheck \
    --compose-file docker-compose.yml --compose-file my-port.override.yml \
    --base-url http://127.0.0.1:18081 [--db-outage] [--migrations]
```

`--db-outage` stops the project's `db`, sends a request carrying markers, and checks for exactly one sanitized error record with the route template, that every `psycopg`/`psycopg.pool` line is a fixed message, and that no marker appears. `--migrations` runs `docker compose down -v` on that project (twice) and checks that migrator failures (a collision fixture with marker addresses, an undefined table named with a marker, a unique violation whose DETAIL would quote a marker, a Python migration raising with a marker) leave no marker in the migrator output or the db log; the project ends on a fresh volume.

On December 5, 2026, with `--db-outage --migrations` on a disposable project: the build of `a7ca62a` failed items 1, 2 and 5 (access lines carried the raw path: 2 markers in the api log for item 2, 1 for item 5, and no `<unmatched>` label), item 6 (45 of 45 driver lines were not fixed messages) and item 7 (5 markers in the db log). After the fix, every check passed with 0 markers in the api log, the db log and the migrator output for every item. Item 2's path-parameter case was not applicable on the slice-1 fix branch (no parameterised route); after the merge into slice 2 it was run with `--db-outage` on a disposable dev project: the access line showed `/api/events/{event_id}` and every item had 0 markers in every source, with the suite at `236 passed`.

Result on December 5, 2026 (after finding A2): `71 passed` (51 in `tests/test_identity.py`, 6 in `tests/test_identity_unit.py`, 7 in `tests/test_logging_unit.py`, 7 in `tests/test_harness.py`) on a fresh volume. After finding A1 it was `64 passed`. After the T1 fix the count was `54 passed`. The earlier 1B run gave `52 passed`, both on a database already holding earlier runs and on a fresh one after `docker compose down -v && docker compose up -d`. By hand: a token issued before `docker compose restart` still returned the same user afterwards, and returned 401 after `down -v`.

The event harness defaults to `http://127.0.0.1:8080`. [HTTP helper guide](docs/test-harness.md)

## Addenda and decisions

The initial brief is recorded in [event/spec.md](event/spec.md). Add dated links here as the organizer releases amendments. Use [DECISIONS.md](DECISIONS.md) for judgments about unspecified behavior. [HARNESS.md](HARNESS.md) contains the two kickoff prompts.

## Known limitations and submission

These routes exist: `GET /api/health`, `POST /api/auth/register`, `GET /api/me`, `POST /api/orgs`, `GET /api/orgs/{orgId}`, `POST /api/orgs/{orgId}/events`, `POST /api/orgs/{orgId}/events/{eventId}/ticket-types`, `POST /api/orgs/{orgId}/events/{eventId}/publish` and `GET /api/events/{eventId}`. Still to come: login, logout and the login rate limit; `GET /api/orgs` and the member routes (list, add, change role, remove, `last_owner`); the rest of the events contract (org event list and detail, `PATCH` event and ticket type, cancel, the public list with `?org=`) and pagination with signed cursors; orders, payments, refunds, the ledger, the waitlist, check-in, CSV, covers and webhooks are not built yet, and no performance measurement or clean-clone boot check has been done. A request whose HTTP framing is malformed (for example a non-numeric `Content-Length`) is rejected by uvicorn itself with a plain-text 400, not the JSON error envelope. An oversized JSON body gets its 413 after the server has read and discarded the rest of it, up to 16 MiB and 5 seconds; a client that writes a larger body, or writes it more slowly, before reading the reply may see the connection close instead of the 413. While Postgres is unreachable, a request that needs the database waits about 30 seconds for a pooled connection and then fails with the fixed 500 (health answers 503 at once). Migration configuration errors report only `category=configuration`, not which variable is wrong. Update this section with the remaining gaps before submission.

**Open hardening items** (from Astra's security review, tracked, not yet fixed):

- `A3 (P2)` — the API workers connect with the PostgreSQL bootstrap (superuser) credential from the `dbsecret` volume; planned: a least-privilege application role, with schema ownership and migrations kept on a separate role.
- `A4 (P3)` — the API port is published on all host interfaces (`8080:8080`); a loopback-only binding is under consideration and must not break the contract that the suite reaches `http://localhost:8080`.

The entrant must email the public GitHub repository link to `pierresarrailh@gmail.com` before **7:00 p.m. ET on December 5, 2026**, with their name in the subject. Verify the final push is within the window and that an unauthenticated reviewer can open the repo.
