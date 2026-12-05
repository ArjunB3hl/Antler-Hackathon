# Gatehouse

Gatehouse is the backend API for a multi-tenant event ticketing platform. Organizations publish events, attendees reserve and buy tickets, and staff check them in. The organizer’s [build spec](event/spec.md) is the source of truth. This checkout holds the official brief, the agent configuration, and the first slice of the service: a Compose stack (Postgres plus the API) that answers `GET /api/health`, `POST /api/auth/register` and `GET /api/me`. The rest of the spec is still to be built; see [Known limitations](#known-limitations-and-submission).

**Start here in T3 Code.** Open this repository, choose Claude Fable 5.2 at high effort, and paste the [Fable kickoff prompt](HARNESS.md#fable-kickoff-prompt). The first handoff is a running API with a persistent user that survives a Compose restart.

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
.venv/bin/python -m pytest -q tests/
```

`tests/test_identity_unit.py`, `tests/test_logging_unit.py` and `tests/test_route_labels_unit.py` need no running stack (the last needs the app requirements, `pip install -r requirements.txt`, and is skipped without them); the other product tests do.

The log-secrecy check (finding A2) runs only against a disposable Compose project that you name; it has no defaults, refuses the project name `gatehouse`, and checks that the project publishes the API on the given port before sending anything. It sends fresh random markers as query strings of a matched and an unmatched route, as an unmatched path segment and as a path-parameter value (when the build has a parameterised route), as a Bearer token, as passwords, email local parts and names in successful, rejected and duplicate registrations, and inside forged CR/LF paths. It then counts markers separately in the `api` container log, the `db` container log and the output of one-off migrator runs, and prints only counts. It also checks that access lines show the route template or `<unmatched>`:

```sh
.venv/bin/python scripts/check_log_markers.py --project gatehouse-logcheck \
    --compose-file docker-compose.yml --compose-file my-port.override.yml \
    --base-url http://127.0.0.1:18081 [--db-outage] [--migrations]
```

`--db-outage` stops the project's `db`, sends a request carrying markers, and checks for exactly one sanitized error record with the route template, that every `psycopg`/`psycopg.pool` line is a fixed message, and that no marker appears. `--migrations` runs `docker compose down -v` on that project (twice) and checks that migrator failures (a collision fixture with marker addresses, an undefined table named with a marker, a unique violation whose DETAIL would quote a marker, a Python migration raising with a marker) leave no marker in the migrator output or the db log; the project ends on a fresh volume.

On December 5, 2026, with `--db-outage --migrations` on a disposable project: the build of `a7ca62a` failed items 1, 2 and 5 (access lines carried the raw path: 2 markers in the api log for item 2, 1 for item 5, and no `<unmatched>` label), item 6 (45 of 45 driver lines were not fixed messages) and item 7 (5 markers in the db log). After the fix, every check passed with 0 markers in the api log, the db log and the migrator output for every item. Item 2's path-parameter case is not applicable on this branch, which has no parameterised route.

Result on December 5, 2026 (after finding A2): `71 passed` (51 in `tests/test_identity.py`, 6 in `tests/test_identity_unit.py`, 7 in `tests/test_logging_unit.py`, 7 in `tests/test_harness.py`) on a fresh volume. After finding A1 it was `64 passed`. After the T1 fix the count was `54 passed`. The earlier 1B run gave `52 passed`, both on a database already holding earlier runs and on a fresh one after `docker compose down -v && docker compose up -d`. By hand: a token issued before `docker compose restart` still returned the same user afterwards, and returned 401 after `down -v`.

The event harness defaults to `http://127.0.0.1:8080`. [HTTP helper guide](docs/test-harness.md)

## Addenda and decisions

The initial brief is recorded in [event/spec.md](event/spec.md). Add dated links here as the organizer releases amendments. Use [DECISIONS.md](DECISIONS.md) for judgments about unspecified behavior. [HARNESS.md](HARNESS.md) contains the two kickoff prompts.

## Known limitations and submission

Only `GET /api/health`, `POST /api/auth/register` and `GET /api/me` exist. Login, logout, the login rate limit, orgs and members, pagination, events, orders, payments, refunds, the ledger, the waitlist, check-in, CSV, covers and webhooks are not built yet, and no performance measurement or clean-clone boot check has been done. A request whose HTTP framing is malformed (for example a non-numeric `Content-Length`) is rejected by uvicorn itself with a plain-text 400, not the JSON error envelope. An oversized JSON body gets its 413 after the server has read and discarded the rest of it, up to 16 MiB and 5 seconds; a client that writes a larger body, or writes it more slowly, before reading the reply may see the connection close instead of the 413. While Postgres is unreachable, a request that needs the database waits about 30 seconds for a pooled connection and then fails with the fixed 500 (health answers 503 at once). Migration configuration errors report only `category=configuration`, not which variable is wrong. Update this section with the remaining gaps before submission.

**Open hardening items** (from Astra's security review, tracked, not yet fixed):

- `A3 (P2)` — the API workers connect with the PostgreSQL bootstrap (superuser) credential from the `dbsecret` volume; planned: a least-privilege application role, with schema ownership and migrations kept on a separate role.
- `A4 (P3)` — the API port is published on all host interfaces (`8080:8080`); a loopback-only binding is under consideration and must not break the contract that the suite reaches `http://localhost:8080`.

The entrant must email the public GitHub repository link to `pierresarrailh@gmail.com` before **7:00 p.m. ET on December 5, 2026**, with their name in the subject. Verify the final push is within the window and that an unauthenticated reviewer can open the repo.
