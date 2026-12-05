# Gatehouse

Gatehouse is the backend API for a multi-tenant event ticketing platform. Organizations publish events, attendees reserve and buy tickets, and staff check them in. The organizer’s [build spec](event/spec.md) is the source of truth. This checkout starts with the official brief, agent configuration and reusable HTTP tests. The service and its Compose deployment are pending implementation.

**Start here in T3 Code.** Open this repository, choose Claude Fable 5.2 at high effort, and paste the [Fable kickoff prompt](HARNESS.md#fable-kickoff-prompt). The first handoff is a running API with a persistent user that survives a Compose restart.

## Runtime contract

From a fresh clone, `docker compose up` must bring up all dependencies and serve `GET http://localhost:8080/api/health` with HTTP 200 and `{"status":"ok"}` within 60 seconds. Keep data through `docker compose restart` and support a clean reset with `docker compose down -v` followed by `up`. Set the specified Compose defaults for `ORDER_HOLD_SECONDS` (600), `WEBHOOK_RETRY_BASE_SECONDS` (2) and `WEBHOOK_ALLOWED_HOSTS` (empty).

## Architecture and build order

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

These tests exercise the HTTP helper against a disposable responder. Add product tests against the Compose service and publish their commands and results here. The event harness defaults to `http://127.0.0.1:8080`. [HTTP helper guide](docs/test-harness.md)

## Addenda and decisions

The initial brief is recorded in [event/spec.md](event/spec.md). Add dated links here as the organizer releases amendments. Use [DECISIONS.md](DECISIONS.md) for judgments about unspecified behavior. [HARNESS.md](HARNESS.md) contains the two kickoff prompts.

## Known limitations and submission

At kickoff the service, product tests, performance measurements and clean-clone boot verification are outstanding. Update this section with the remaining gaps before submission.

The entrant must email the public GitHub repository link to `pierresarrailh@gmail.com` before **7:00 p.m. ET on December 5, 2026**, with their name in the subject. Verify the final push is within the window and that an unauthenticated reviewer can open the repo.
