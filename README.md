# Gatehouse

Gatehouse is the backend API for a multi-tenant event ticketing platform: organizations publish events, attendees reserve and buy tickets (with promo codes, fees, tax and reserved seats), and staff check them in. It is a Docker Compose stack (Postgres, a one-shot migrator and the API) built from the organizer's [build spec](event/spec.md), [Addendum A: Teams](event/addendum-a-teams.md) and [Addendum B: Promo codes, transfers, seats and fees](event/addendum-b-promo-transfers-seats-fees.md).

**Run it** from the repo root (no `.env`, no override, no manual setup):

```sh
docker compose up
```

Health: `curl http://localhost:8080/api/health` answers `200 {"status":"ok"}`. Port 8080 is published on all host interfaces (see hardening A4).

**Test it** (Python 3.11 or newer; one install command, then the suite against the running stack):

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-test.txt
APP_BASE_URL=http://127.0.0.1:8080 .venv/bin/python -m pytest -q tests/
```

Links: [build spec](event/spec.md) · [Addendum A](event/addendum-a-teams.md) · [Addendum B](event/addendum-b-promo-transfers-seats-fees.md) · [DECISIONS.md](DECISIONS.md) · [Integration status](#integration-status) · [Run the tests](#run-the-tests) · [Known limitations](#known-limitations-and-submission)

[My chat logs](docs/build-chat.md)

## How we built Gatehouse with T3 Code, Claude, and Neon

I worked with Claude Fable 5.2 in T3 Code. Each writer had a separate chat. Fable split up the work and helped the writers agree on details their features shared. When the spec could mean two things, I chose the behavior. For example, I chose to send the same refund and order details whether someone requested a refund or cancelled the whole event. [Decision register](DECISIONS.md)

```mermaid
flowchart TD
    arjun["Arjun decides ambiguous rules"] --> fable["Fable in T3 Code"]
    fable -->|Assigns features and fixes| writers["Five Opus writers in separate worktrees"]
    writers -->|Commits and focused checks| fable
    fable -->|Groups compatible commits| integrator["Opus integrator"]
    integrator -->|Builds and runs the suite| candidate["Candidate commit"]
    candidate -->|Public API| tester["Independent Opus tester"]
    tester -->|Observed results| fable
    candidate -->|SHA and review scope| relay["Arjun approves and Codex relays"]
    relay --> neon["Gemini Neon High on Velocity"]
    neon -->|Findings and retest results via Codex| fable
```

| Role | What it did during the hackathon |
| --- | --- |
| Claude Haiku and the independent Opus tester | Haiku delivered Compose boot and health in `34f984f`. Opus took over implementation. In a separate thread, the tester predicted the identity results from the spec before inspecting the build, then checked the running API. |
| Five Claude Opus 5.5 High writers in T3 | Identity/Events owned accounts, teams and event configuration. Orders owned checkout, payments and ledger reads. Door owned check-in, attendees and transfers. Refunds/Waitlist owned releases and promotion. Webhooks owned notification delivery. Each writer had its own Git worktree, Compose project and port, so one writer could reset fixtures while the others continued. |
| Opus integrator in T3 | Each writer returned a commit and focused test results to Fable. Fable grouped compatible commits for the integrator, which merged them onto `integration`, rebuilt the shared candidate on port 18090, and ran one full suite at a time. |
| Codex and Gemini Neon High in Antigravity | Codex Astra handled the early read-only security reviews. Hydrogen finished the outstanding reviews, then Neon took over. Later, Arjun moved Antigravity runs to the Velocity cluster. Fable supplied a commit and review scope, Arjun approved the run, and Codex relayed the assignment and results. Neon acted as our independent mock judge and defensive reviewer. |

**How verification worked.** The mock judge derived cases from the spec before looking at builder tests. A report identified the candidate commit, the request, the expected and observed response, and a fresh read of the affected state. Fable routed a confirmed defect to the writer who owned that feature. An independent tester reran the failing case against the fix. For the final candidate, Fable also assigned three separate checks covering public API acceptance, a read-only security review, and clean-clone startup with the README instructions. [Judge prompt](docs/gemini-judge.md) · [Findings and retests](HARNESS.md#judge-findings-and-retests)

**One handoff in practice.** On Velocity, 50 concurrent clients exposed a slow organization order list at 598.484 ms p95. The Orders writer changed the query. An independent Velocity run on `cd33cbe` recorded 500 successful responses and 68.325 ms p95 for that route. [Benchmark setup and results](#performance)

The repository contains the [shared agent instructions](AGENTS.md), [Claude writer and tester definitions](.claude/agents/), [Codex configuration](.codex/config.toml), [reusable skills](.agents/skills/), and [handoff procedure](HARNESS.md#handoff).

## How Gatehouse handles a booking

A request to `http://localhost:8080/api` reaches one of four stateless Starlette workers. Each worker uses its own connection pool to the same PostgreSQL database. For organizer routes the server checks the caller’s organization, role, and team scope. For buyer routes it checks the caller’s relationship to the order or ticket. [Runtime contract](#runtime-contract) · [Route handlers](app/routes/) · [Team rules](event/addendum-a-teams.md)

```mermaid
flowchart TD
    client["Buyer, organizer or door staff"] -->|HTTP on port 8080| routes
    subgraph api["API container · four Starlette workers"]
        routes["Route handlers and access checks"]
        expiry["Hold expiry task"]
        delivery["Webhook delivery task"]
    end
    migrate["One-shot migrator"] -->|Prepares schema and runtime role| db[("PostgreSQL")]
    routes -->|Read or commit booking state| db
    expiry -->|Release expired holds| db
    db -->|Claim committed deliveries| delivery
    delivery -->|Record outcome or schedule retry| db
    delivery -->|Signed HTTP POST| receiver["Organization's webhook receiver"]
```

At checkout, PostgreSQL commits the order and its lines together with the inventory holds, any seat and promo reservations, the per-ticket price snapshot, and the successful idempotency result. If a requested seat is taken, the transaction leaves the rest of the basket available. A retry with the same buyer, key, and equivalent basket receives the original order. Payment uses the stored total. When a payment generates a webhook, Gatehouse records the notification in the payment transaction. A worker delivers it after commit and can retry if the receiver is unavailable. [Checkout design](docs/as-built/orders-addendum-b.md) · [Webhook delivery](docs/as-built/webhooks.md)

## How the HTTP test harness works

The pytest harness sends HTTP requests to a running API. Its two-client helper opens separate connections and releases both callers together. Tests check each response and then read the resulting state through the API. For example, two buyers request seat `A1` with different idempotency keys. The test expects one `201` and one `409 seat_unavailable`, then reads the seat map and remaining inventory. Only `A1` should be held, and the other two seats should still be available. [HTTP helpers](docs/test-harness.md) · [Seat race test](tests/test_orders_addendum_b.py)

To run that case from the repository root, start the service with `docker compose up`. In a second terminal, once `curl -fsS http://localhost:8080/api/health` returns `{"status":"ok"}`, run:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt -r requirements-test.txt
APP_BASE_URL=http://127.0.0.1:8080 .venv/bin/python -m pytest -q \
  tests/test_orders_addendum_b.py::test_two_buyers_racing_for_the_same_seat_one_wins_one_gets_seat_unavailable
```

## Integration status

This section describes the integrated tree. It covers the base (boot, registration, `/api/me`, org create and read, event create, ticket types, publishing, the public event read) plus every merged change area. All 44 routes of the base spec are mounted; [Addendum A: Teams](event/addendum-a-teams.md) is complete: migrations `0016_teams` and `0017_webhook_creator`, `team_id` on events, all seven team routes and event team moves, team scope on the door routes, the private event write routes, orders (detail, pay, cancel, org list, lead ledger), refunds, event cancel and webhooks (creator ownership, lead routes, recipients chosen when an event fires). [Addendum B](event/addendum-b-promo-transfers-seats-fees.md) is in progress: migrations `0019_addendum_b` and `0020_ledger_fee_tax`, fees and tax on ticket types and events, seated ticket types with a public seat map, the three promo-code routes, checkout with seats and promo codes (price snapshot per unit), ticket holder routes (`GET /api/tickets/{id}`, `POST /api/tickets/{id}/transfer`) with the `ticket.transferred` webhook, the `seat` column in the CSV export, price-snapshot refunds with fee/tax parts on ledger entries, exact-seat release and seated waitlist promotion are merged. The ledger summary reports `fees_cents` and `tax_cents`, and `GET /api/me/orders` lists each order's tickets. `GET /api/orgs/{orgId}/orders` reads its page and items in one statement (PERF-ORG-ORDERS).

| Area | Built | Not built yet | Details |
| --- | --- | --- | --- |
| Orders and payments | `POST /api/events/{eventId}/orders` (holds, idempotency, sales windows, zero-total orders), `GET /api/orders/{orderId}`, `POST /api/orders/{orderId}/pay` with the `order.paid` webhook event, `POST /api/orders/{orderId}/cancel`, `GET /api/me/orders`, `GET /api/me/tickets`, `GET /api/orgs/{orgId}/orders`, `GET /api/orgs/{orgId}/ledger` with its summary; background expiry sweep; the waitlist release hook on every inventory release; migration `0005` | — | [step A](#as-built-slice-3-step-a), [step B](#as-built-slice-3-step-b), [step C](#as-built-slice-3-step-c) |
| Identity and events | Signed-cursor pagination (`app/pagination.py`, migration `0006`); `POST /api/auth/login` with the login rate limit (migration `0003`); `POST /api/auth/logout`; `GET /api/orgs`; `GET /api/orgs/{orgId}/events`, `GET /api/orgs/{orgId}/events/{eventId}`, `PATCH /api/orgs/{orgId}/events/{eventId}`, `PATCH /api/orgs/{orgId}/events/{eventId}/ticket-types/{ttId}`, public `GET /api/events` (migration `0010`); org-scoped reads in one snapshot (`app/org_reads.py`) ; member routes `GET`/`POST /api/orgs/{orgId}/members`, `PATCH`/`DELETE /api/orgs/{orgId}/members/{userId}` (migration `0015`) | Bounded cleanup of expired login attempts and sessions (`OPS1`) | [docs/as-built/identity-events.md](docs/as-built/identity-events.md) |
| Door | Event covers (`PUT /api/orgs/{orgId}/events/{eventId}/cover`, `GET /api/events/{eventId}/cover`, `cover_url`; migration `0007`); `POST .../check-in` with the `ticket.checked_in` event; `GET .../attendees`; `GET .../attendees.csv`; `POST .../attendees/import` | Structural PNG/JPEG validation beyond the signature (COVER-FORMAT, waiting for Arjun). Check-in racing a refund and an event cancel racing imports and check-ins use the real refund and cancel routes (`tests/test_door_races.py`) | [docs/as-built/door.md](docs/as-built/door.md) |
| Webhooks | `POST`, `GET` and `DELETE /api/orgs/{orgId}/webhooks...` and `GET .../deliveries`; URL policy with `WEBHOOK_ALLOWED_HOSTS`; `record_event` inside the producer's transaction; a delivery loop in every worker with HMAC signing and bounded retries (migration `0008`); Addendum A: creator capacity (migration `0017`), lead-scoped list/delete, lead webhooks receive only events of teams they lead; Addendum B: `ticket.transferred` (no ticket code in any payload) | No retention sweep; delivery is at least once (see the as-built limits) | [docs/as-built/webhooks.md](docs/as-built/webhooks.md) |
| Refunds, waitlist, event cancel | `POST /api/orgs/{orgId}/orders/{orderId}/refunds` (one locked transaction: void tickets, release inventory, ledger refund, `order.refunded`); waitlist join, leave and position (`.../ticket-types/{ttId}/waitlist`, `.../waitlist/me`) with promotion on release (migration `0014`); `POST /api/orgs/{orgId}/events/{eventId}/cancel` and its cascade (one refund per refunded order, and its `order.refunded` carries `{refund, order}` in the same shapes as a direct refund, by Arjun's decision); migration `0009` | The open rows are marked "open — awaiting Arjun" in DECISIONS.md | [docs/as-built/refunds-waitlist.md](docs/as-built/refunds-waitlist.md) |

Running the full suite against a stack: `APP_BASE_URL` is required, because the newer test files refuse to run without it. Database-assisted tests take their command from `GATEHOUSE_COMPOSE` (older files) and `GATEHOUSE_PSQL` (newer files). Neither has a default, and the tests skip when it is unset:

```sh
export GATEHOUSE_COMPOSE="docker compose -p <project> -f docker-compose.yml -f <override>"
export GATEHOUSE_PSQL="$GATEHOUSE_COMPOSE exec -T db psql -U gatehouse -d gatehouse"
.venv/bin/python -m pip install -r requirements-test.txt   # includes requirements.txt (the *_unit.py files import the app)
APP_BASE_URL=http://127.0.0.1:<port> .venv/bin/python -m pytest -q tests/
```

### Performance

**PERF-ORG-ORDERS: closed on candidate `cd33cbe`.** Independent benchmark: 4 app workers, PostgreSQL 17, 100 events / 10,000 tickets / 5,000 ledger entries (verified by public reads), 50 clients, 500 samples per route.

- `GET /api/orgs/{orgId}/orders` (owner, default limit): p95 was 598.484 ms on `e92369a` (target under 500 ms) and is 68.325 ms on `cd33cbe`, 500/500 HTTP 200.
- Fix: the org order list reads its page and items in one statement (orders `a0224e3`, on integration as `cd33cbe`). Authorization before pagination, cursors and response shape are unchanged; no migration.
- All seven scored routes are within target on `cd33cbe` (p95, ms):

| Route | p95 (ms) |
| --- | --- |
| Event list | 243.951 |
| Event detail | 30.073 |
| Order detail | 40.038 |
| Org orders | 68.325 |
| Attendees | 50.246 |
| Ledger | 153.503 |
| Order creation | 334.315 |

**Start here in T3 Code (build kickoff, historical).** Open this repository, choose Claude Fable 5.2 at high effort, and paste the [Fable kickoff prompt](HARNESS.md#fable-kickoff-prompt). The first handoff is a running API with a persistent user that survives a Compose restart.

## Runtime contract

From a fresh clone, `docker compose up` must bring up all dependencies and serve `GET http://localhost:8080/api/health` with HTTP 200 and `{"status":"ok"}` within 60 seconds. Keep data through `docker compose restart` and support a clean reset with `docker compose down -v` followed by `up`. Set the specified Compose defaults for `ORDER_HOLD_SECONDS` (600), `WEBHOOK_RETRY_BASE_SECONDS` (2) and `WEBHOOK_ALLOWED_HOSTS` (empty).

## Architecture and build order

### As built (slice 1)

**Services.** `docker compose up` starts three containers. `db` is Postgres 17; it sits only on an internal Compose network and publishes no port. `migrate` (same image, runs once and exits 0) applies migrations and sets up the API's database role (see hardening A3). `api` is a Starlette app served by uvicorn with 4 worker processes; it is the only published service (port 8080 on all host interfaces, see hardening A4). The API container runs read-only, as a non-root user, with all Linux capabilities dropped.

**State.** Postgres is the single owner of durable state. The API workers are stateless: each holds only a psycopg 3 async connection pool, so any worker can serve any request and a restart loses nothing. Data lives in the `pgdata` volume and survives `docker compose restart`; `docker compose down -v` erases it.

**Database secret.** No credential is stored in the repo. On first boot the `db` entrypoint writes 32 random bytes (hex) into the `dbsecret` volume, readable only by root and the postgres group. Postgres reads it through `POSTGRES_PASSWORD_FILE`; only `db` and the one-shot `migrate` mount that volume. Since A3 the API logs in as its own role, `gatehouse_app`, whose password the migrator generates once into the `appsecret` volume; the API mounts only that volume, read-only. `down -v` removes both secrets together with the data.

**Boot.** The `migrate` container waits for the database health check, then `python -m app.migrate` applies any pending SQL file in `app/migrations/` (each in its own transaction, under an advisory lock) and re-asserts the API's role and grants; the `api` container starts only after `migrate` exits 0 (`service_completed_successfully`). If a migration fails, the server never starts. Migrations are `.sql` files or, when SQL cannot express the change, `.py` files exposing `migrate(conn)`. `0002_casefold_email_keys.py` recomputes every email key with the case fold; if two existing accounts would then share a key, it changes nothing, prints only the count and the user ids, and exits non-zero, so the API does not start. To resolve it, an operator looks up those ids (`docker compose exec db psql -U gatehouse -d gatehouse -c "SELECT id, email, created_at FROM users WHERE id IN (...)"`), decides which account keeps the address, deletes the other accounts or changes their `email` and `email_normalized` to an address of their own, and runs `docker compose up -d` again (the refusal is in `docker compose logs migrate`). `GET /api/health` returns 200 only when the database answers `SELECT 1`, otherwise 503.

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

**Ledger.** `ledger_entries` is append-only: a trigger refuses `UPDATE` and `DELETE`, and a unique partial index allows one payment entry per order. Payment and the ledger read arrived in step B; the background expiry sweep, cancel and the buyer and org order lists in step C.

### As built (slice 3, step B)

**Pay.** `POST /api/orders/{orderId}/pay` with `{"card_number": ...}` → `200 {order, tickets}`. Order of checks: 401; unknown or malformed order, or a caller who is neither the buyer nor an owner or staff of the event's org → 404; an owner or staff member who is not the buyer → 403; body not exactly `{card_number}` → 400 `validation_error`; `card_number` anything but the exact string `4242424242424242` or `4000000000000002` (another string, a number, null, a list) → 400 `invalid_card`. Then one transaction (rerun if chosen as a deadlock victim): lock the event row `FOR SHARE`, then the order row `FOR NO KEY UPDATE`; not `pending` → 409 `invalid_order_state` (also for the decline card); `expires_at` at or before `clock_timestamp()` → the order is expired and its hold released, that is committed, and then 409 `invalid_order_state` (pay never relies on the sweep); decline card → 402 `payment_declined`, nothing changes and the hold stays; success card → per item, in ascending ticket-type id, `held -= q, sold += q`; the order becomes `paid` with `paid_at` and `card_last4 = "4242"`; one ticket per unit (holder = the buyer's stored email and name, price = the item's unit price, code `secrets.token_urlsafe(24)`); one `payment` ledger entry for `total_cents` on the event's org. A second pay waits on the row lock, then sees `paid` → 409, so ten racing pays give one 200 and nine 409s with one set of tickets and one ledger entry (and the unique partial index on `ledger_entries(order_id) WHERE type = 'payment'` would refuse a second entry regardless). The card number is never stored (only the last four digits of the success card), never logged and never echoed in an error. The `order.paid` webhook event is recorded with `record_event` inside this same transaction, so it exists exactly when the payment commits (racing pays record one event; its body carries no ticket codes).

**Lock strength.** Every explicit exclusive row lock is `FOR NO KEY UPDATE`. Inserting a ticket takes `FOR KEY SHARE` on its event, order and ticket type, which does not conflict with `FOR NO KEY UPDATE`; so a pay racing "add a ticket type" or "publish" on the same event, and a create-order racing "add a ticket type", never deadlock (50 rounds each in the tests, with Postgres's own `pg_stat_database.deadlocks` counter unchanged).

**Ledger.** `GET /api/orgs/{orgId}/ledger` (owner: every entry; since Addendum A a team lead sees only the entries of events they lead, see [Addendum A](#as-built-addendum-a-teams-orders); other staff 403; non-member, unknown or malformed org 404) → `{"items", "next_cursor", "summary"}`, entries `{id, org_id, order_id, type, amount_cents, created_at}` oldest first through the shared pagination (`app/pagination.py`, scope `org-ledger:{orgId}`), and `summary = {gross_cents, refunded_cents, net_cents}` over the whole org. The membership check, the page and the summary come from one `REPEATABLE READ, READ ONLY` transaction, so the summary agrees with the entries and a just-removed owner sees nothing newer.

**Owned elsewhere.** Refunds, the waitlist routes and the event-cancel cascade belong to the refunds-waitlist area. Open: whether a zero-total order fires `order.paid` (marked in `app/routes/orders.py`).

### As built (slice 3, step C)

**Order cancel.** `POST /api/orders/{orderId}/cancel` (any body is ignored) → `200 {"order": ...}`. Same visibility as pay: 401; unknown or malformed order, or a caller who is neither the buyer nor an owner or staff of the event's org → 404; an owner or staff member who is not the buyer → 403. One transaction: event row `FOR SHARE`, then the order row `FOR NO KEY UPDATE`; not `pending` → 409 `invalid_order_state`; past `expires_at` → expired and committed, then 409; otherwise `cancelled` and every item released at once through `release_inventory` (ascending ticket-type id). A cancel racing a pay: exactly one wins, the other gets 409.

**Expiry sweep** (`app/expiry.py`). Every API worker runs one background task, started by one line in the lifespan, that every 250 ms finds events with due pending orders and expires them one event per transaction: event row `FOR SHARE`, then up to 100 due orders of that event in ascending id `FOR NO KEY UPDATE SKIP LOCKED` (a pay or cancel holding one judges it itself), then the summed units per ticket type released in ascending id. It survives database outages (one sanitized warning when a failure streak starts, one info line when it ends; the exception type only) and stops by itself once the worker's pool closes at shutdown. Pay, cancel and the create-order pre-step never rely on it. Verified once with `ORDER_HOLD_SECONDS=2` on the dev stack: `expires_at − created_at` was 2 s, and 3.5 s later, with no other request, the order was `expired` and its unit available again.

**Lists** (`app/routes/order_lists.py`, all through the shared pagination, oldest first): `GET /api/me/orders` (the caller's orders, scope `me-orders:{userId}`), `GET /api/me/tickets` (tickets whose holder email key equals the caller's, any status, including tickets without an order; scope `me-tickets:{userId}`), `GET /api/orgs/{orgId}/orders` (owner or staff; orders of every event of the org the caller covers, see [Addendum A](#as-built-addendum-a-teams-orders); scope `org-orders:{orgId}`). Order items are orders without tickets. Each list reads its membership check (if any) and rows in one `REPEATABLE READ, READ ONLY` transaction; a cursor from another list or owner → 400; 404 for a non-member comes before a bad-cursor 400.

**Waitlist release hook.** `release_inventory` (`app/inventory.py`) decrements `held` and then calls `app.waitlist.on_inventory_released(conn, ticket_type_id, units)` in the same transaction, still holding the ticket-type row lock, with the event row held `FOR SHARE` by every caller (pay's expiry path, order cancel, the sweep, the create-order pre-step and door's CSV-import pre-step); the hook never takes the event lock. So a cancelled or expired unit goes to the first waiting buyer (price > 0: a pending order holding it; price 0: a paid order with its ticket) before any public order can take it, and returns to public sale only when the waitlist is empty. A promoted order that is cancelled or expires passes the unit to the next waiter. Refunds call the hook themselves; event cancel resets counters without it. Tests: `tests/test_orders_promotion.py`.

**Frozen helper names.** Others import these, so they are never renamed, removed or given different parameters (adding is fine): in `app/inventory.py` `release_inventory(conn, ticket_type_id, units)`, `release_order_holds(conn, order_id)`, `expire_order(conn, order_id)`, `expire_due_orders(conn, *, event_id, limit=100)` (same as `expire_due_orders_of_event`), `expire_due_orders_of_event(conn, *, event_id, limit=100)`, `expire_due_holds_for(conn, *, event_id, ticket_type_ids, limit=100)`; in `app/routes/orders.py` `expire_overdue_holds(pool, event_id, ticket_type_ids)`.

**Log check.** `scripts/log_markers_orders.py` (standard library; `APP_BASE_URL` and `GATEHOUSE_COMPOSE`, no defaults; refuses frozen projects; restarts nothing) plants fresh markers in card numbers, idempotency keys, bodies, query strings, tokens and runtime ticket codes across pay success, decline, invalid card, replay, rollback, cancel and the lists, then counts them in the api, db and migrator output. Exit 1 if any count is above 0.

### As built (Addendum A, teams: orders)

`app/order_scope.py` is the one place each order handler decides team scope; it only calls `app.teams` (`load_scope`, `COVERS_SQL`, `LEADS_SQL`) and runs inside the same snapshot as the rows it guards. Staff in no team behave exactly as before (rule 3); the base order, pay, list and ledger tests pass unmodified.

- `GET /api/orders/{orderId}`: the buyer always reads their own order (rule 9). Anyone else: 401 → not an org member 404 → does not cover the order's event 404 (the same body as an unknown id) → 200.
- `POST /api/orders/{orderId}/pay` and `/cancel`: still buyer-only. Non-buyer: not a member 404 → does not cover the event 404 → covers it 403. The buyer's own order is never affected by teams.
- `GET /api/orgs/{orgId}/orders`: 401 → 404 → 400. Rows are filtered in SQL by coverage of the order's event (`COVERS_SQL` on `events.team_id`) before cursor and limit, in one `REPEATABLE READ, READ ONLY` snapshot with the membership check and `load_scope`; always staff visibility, even for orders the caller bought. Re-evaluated on every page, so an old cursor after a membership change returns only what the caller covers now.
- `GET /api/orgs/{orgId}/ledger`: 401 → 404 → staff who lead nothing 403 → 400. Owner: every entry. A lead: only entries whose order's event they lead (`LEADS_SQL`), and `summary` over exactly those entries, page and summary in one snapshot. Each entry has one order and one event, so overlapping led subtrees never repeat an entry or double an amount; unassigned events are excluded for leads.
- `GET /api/me/orders`, `GET /api/me/tickets` and idempotent order replays are unchanged.
- `order.paid` passes `ticketing_event_id` (the order's event) to `record_event`, which chooses lead-created webhook recipients.

Tests: `tests/test_orders_teams.py` (tree Toronto > Music > Jazz, Toronto > Sports, plus an unassigned event).

### As built (Addendum B: orders)

Checkout with promo codes and reserved seats, the per-unit price snapshot (`app/pricing.py` is the only place prices are calculated; pay charges the stored `total_cents`), release of promo redemptions and seats on unpaid cancel and expiry, buyer views under the code-disclosure policy (`app.orders.may_see_code`: a ticket's `code` only for its current holder or an organizer route), and the ledger's `fees_cents` / `tax_cents`. Order of checks, lock order, fingerprint rules and open readings: [docs/as-built/orders-addendum-b.md](docs/as-built/orders-addendum-b.md). Tests: `tests/test_pricing_unit.py`, `tests/test_orders_addendum_b.py`, `tests/test_orders_addendum_b_views.py`.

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
.venv/bin/python -m pip install -r requirements.txt -r requirements-test.txt
.venv/bin/python -m pytest -q tests/test_harness.py
```

`requirements-test.txt` includes `requirements.txt`, so this one install command is enough for every test file (the `*_unit.py` files import the app). `tests/test_harness.py` exercises the HTTP helper against a disposable responder.

The product tests run against a running Compose stack and need `APP_BASE_URL` (no default; the newer files refuse to run without it). They create users with fresh random emails, so they can be rerun without resetting the database. Set `APP_BASE_URL` to the stack's loopback address:

```sh
docker compose up -d --build
APP_BASE_URL=http://127.0.0.1:8080 .venv/bin/python -m pytest -q tests/
```

The `tests/*_unit.py` files need no running stack (they import the app, whose requirements the one install command brings); the other product tests do.

`tests/test_events.py` covers orgs, events, ticket types, publishing and the public read. Two of its tests, named `test_db_assisted_*`, write directly to Postgres through `docker compose exec db psql` to reach states that are slow or awkward to create through the API (a staff membership, a cancelled event). They use the compose command in `GATEHOUSE_COMPOSE` (for example `GATEHOUSE_COMPOSE="docker compose -p myproject -f docker-compose.yml -f my.override.yml"`); there is no default: when it is unset they are skipped with a reason naming the variable, so they never touch a stack other than the one under test (helper: `tests/db_assist.py`). `tests/test_orders.py` and `tests/test_events.py` skip as a whole unless `APP_BASE_URL` is set explicitly, so a forgotten variable never sends them to port 8080. `tests/test_orders.py` covers creating and reading orders (races, replay, all-or-nothing, validation, precedence, sales windows); its `test_db_assisted_*` tests read order, ticket, ledger and counter rows, backdate `expires_at` to reach expiry without waiting 10 minutes, insert overdue orders in bulk and add staff memberships. `tests/test_orders_lifecycle.py` covers order cancel, the expiry sweep and the order and ticket lists; `tests/test_orders_ledger.py` covers the ledger and the `order.paid` event; `tests/test_orders_pay.py` covers pay, free orders and the lock-strength races (shared helpers in `tests/orders_assist.py`); its database-assisted tests read ledger and ticket rows, add staff memberships, backdate `expires_at`, read `pg_stat_database.deadlocks`, simulate the event-cancel cascade, and count card-number occurrences in `docker compose logs` (the log text never leaves `tests/db_assist.py`; only a count does, and a failure message carries only that count). `tests/test_timeutil_unit.py` needs no running stack.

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

The initial brief is recorded in [event/spec.md](event/spec.md). Add dated links here as the organizer releases amendments. Addenda so far: [Addendum A: Teams](event/addendum-a-teams.md) (December 5, 2026); [Addendum B: Promo codes, transfers, seats and fees](event/addendum-b-promo-transfers-seats-fees.md) (December 5, 2026). Use [DECISIONS.md](DECISIONS.md) for judgments about unspecified behavior. [HARNESS.md](HARNESS.md) contains the two kickoff prompts.

## Known limitations and submission

On December 5, 2026, the clean-clone check ran plain `docker compose up` on commit `cc982db` in an isolated Docker host. From the command to the first HTTP 200 at `http://localhost:8080/api/health`, startup took **53.8 seconds with an empty image and build cache** and **4.3 seconds with cached images and fresh volumes**. Both runs met the 60-second requirement.

Known limits: webhook delivery is at least once (receivers may see the same event id twice); there is no retention sweep for webhook history; open product questions are listed in [DECISIONS.md](DECISIONS.md) as "open — awaiting Arjun". A request whose HTTP framing is malformed (for example a non-numeric `Content-Length`) is rejected by uvicorn itself with a plain-text 400, not the JSON error envelope. An oversized JSON body gets its 413 after the server has read and discarded the rest of it, up to 16 MiB and 5 seconds; a client that writes a larger body, or writes it more slowly, before reading the reply may see the connection close instead of the 413. While Postgres is unreachable, a request that needs the database waits about 30 seconds for a pooled connection and then fails with the fixed 500 (health answers 503 at once). Migration configuration errors report only `category=configuration`, not which variable is wrong.

**Security hardening round (December 5, 2026, late).** A second defensive review was worked through before submission. Fixed, each with a focused regression test: ticket inserts are batched and large order reads (order detail and `/api/me/orders`) stream their tickets instead of holding them all in the worker's memory; webhook delivery lets organizations take turns (at most 4 of a worker's 16 send slots per organization) and DNS lookups are bounded; a staff member's team scope is locked for the whole write; a lead adds only users already in the target team's own subtree; the waitlist promotes nobody for a ticket type outside its sales window and never promotes the user whose own order released the unit; the CSV export neutralizes formulas hidden behind leading whitespace, a no-break space or a byte order mark and is built in batches; the CSV import is parsed lazily; an over-long password is refused without counting as a failed login and expired login attempts are swept; registering a taken email answers 409 before any password hashing; the fallback 500 carries the security headers; cover responses forbid framing; uploads close partial files on every error; deleting a webhook blanks its stored secret; the delivery lease (30 s) now exceeds the longest attempt.

Known limitation kept for this submission: **cover validation checks the file signature only.** A file that starts with a PNG or JPEG signature is accepted as that type even if the rest is not a decodable image (it is served with `nosniff`, a sandboxing CSP and `frame-ancestors 'none'`). The spec asks for real PNG or JPEG content, so a structural check is the next step; it was not added hours before the deadline because it would refuse some uploads that succeed today.

**Hardening items A3 and A4** (from the earlier security review): A3 is fixed in the commit that introduced the `migrate` service; A4 is settled by Arjun's decision for the scored submission.

- `A3 (P2), fixed` — the API no longer holds the PostgreSQL bootstrap credential. Design: the bootstrap owner (`gatehouse`, a superuser created by the postgres image) owns the schema and runs migrations in the one-shot `migrate` service, the only container besides `db` that mounts `dbsecret`. After the migrations, on every boot, the migrator creates or re-asserts the runtime role `gatehouse_app` (`app/runtime_role.py`): LOGIN, NOSUPERUSER, NOCREATEDB, NOCREATEROLE, NOREPLICATION, NOBYPASSRLS, member of no role, owner of nothing; CONNECT, USAGE on schema `public`, SELECT/INSERT/UPDATE/DELETE on every table except `schema_migrations`, USAGE/SELECT on sequences, the same through `ALTER DEFAULT PRIVILEGES` for later migrations, and CREATE on the schema and TEMPORARY on the database revoked from PUBLIC. Its password is generated once into the `appsecret` volume (mode 0400, uid 10001) and re-asserted unchanged on every boot, so `docker compose restart` never breaks a running API; the statement that sets it carries only a SCRAM-SHA-256 verifier computed client-side (`PGconn.encrypt_password`), never the plaintext. The `api` container has no `dbsecret` mount, no owner user or password in its environment, and no `group_add`. Existing volumes upgrade on the next `up` with no manual step. `tests/test_identity_events_runtime_role.py` asserts the role's login, attributes, ownership and refused DDL.
- `A4 (P3), decided` — Arjun's decision for the scored submission (December 5, 2026): the API is published on all host interfaces on port 8080 (`"8080:8080"`), so other machines that can reach the host may reach the published API port. To restrict it to loopback for a deployment, change the api publish line in `docker-compose.yml` to `"127.0.0.1:8080:8080"`. That is not the default because, with an IPv4-loopback-only publish, a client that resolves `localhost` to `::1` only (no IPv4 fallback) is refused; the clean-clone check saw busybox `wget` refused this way. Publishing `[::1]:8080` as well would stop the container from starting on a host with IPv6 disabled.

Measured results (writer, December 5, 2026, host load 23 to 27):
- Upgrade in place of an existing dev volume (4,935 users, 3,941 orgs, 4,546 events, 456 orders, 8 tickets): every count identical after the rebuild, a token issued before the upgrade still valid, API healthy 7 s after `up`.
- Fresh project: first `200` 13.5 s after `up` with the images present (47 s including building the project's image from cached layers); the `migrate` one-shot itself ran 1.9 s on an empty database (all migrations plus the role). `docker compose restart`: `200` after 7.4 s, a token from before the restart still valid, `migrate` exited 0 again.
- The API's 20 pooled connections all log in as `gatehouse_app`; as that role CREATE TABLE, ALTER TABLE, DROP TABLE, CREATE TEMP TABLE and TRUNCATE are refused, SELECT and INSERT work.

First boot on a new machine: `docker compose up` must pull two base images (`postgres:17-alpine`, `python:3.13-slim`) and about 6 MB of Python wheels, so the first boot time depends on the host's network (the clean-clone check measured a 178 s cold image build, 171.7 s of it downloading wheels; nothing is compiled). With the images present, the clean-clone check saw health answer about 23 s after `up` under heavy host load.

The entrant must email the public GitHub repository link to `pierresarrailh@gmail.com` before **7:00 p.m. ET on December 5, 2026**, with their name in the subject. Verify the final push is within the window and that an unauthenticated reviewer can open the repo.
