# Door area — as built

Owner: door writer (branch `area-door`). Spec section: "API: check-in, attendees, CSV and cover images".

## Built

### Cover images (piece 1)

| Route | Who | Result |
| --- | --- | --- |
| `PUT /api/orgs/{orgId}/events/{eventId}/cover` | owner, staff | `multipart/form-data` with one `file` part → `200 {"cover_url": "/api/events/{eventId}/cover"}`; a new upload replaces the old one |
| `GET /api/events/{eventId}/cover` | anyone, no auth | published event with a cover → `200` image bytes; unknown, malformed, draft, cancelled or no cover → `404 not_found` |

- **Type.** Decided from the first bytes only: the 8-byte PNG signature → `image/png`, `FF D8 FF` → `image/jpeg`. Anything else → `400 unsupported_media_type`. The filename and the part's `Content-Type` are ignored and never stored or echoed.
- **Size.** A file over 5,242,880 bytes → `413 payload_too_large`; exactly 5,242,880 is accepted.
- **Malformed.** Not `multipart/form-data` (or no boundary), a malformed or truncated body, no `file` part, two `file` parts, `file` sent as a plain field (no filename), an empty file → `400 validation_error`. Extra non-file fields are ignored.
- **Order.** 401 → 404 (non-member, unknown org, unknown event, another org's event) → 400/413 (the upload) → 409 `event_cancelled`. Owner and staff may both upload, so there is no 403 case.
- **Serving.** Stored bytes with the stored type, `Content-Disposition: inline`, `Content-Security-Policy: default-src 'none'; sandbox`, plus the global `X-Content-Type-Options: nosniff` and `Cache-Control: no-store`.
- **`cover_url` on event objects.** `event_json` returns `/api/events/{id}/cover` when `events.has_cover`, else `null` (shared contract 7: only the column list and that one line of `app/routes/events.py` changed).

### Check-in, attendees and CSV (piece 2)

| Route | Who | Result |
| --- | --- | --- |
| `POST /api/orgs/{orgId}/events/{eventId}/check-in` | owner, staff | body `{"code"}` → `200 {"ticket": {...}}` with `status` `checked_in` and `checked_in_at` |
| `GET /api/orgs/{orgId}/events/{eventId}/attendees` | owner, staff | `200 {"items", "next_cursor"}`: tickets of the event oldest first, `?q=`, `?limit=`, `?cursor=` |
| `POST /api/orgs/{orgId}/events/{eventId}/attendees/import` | owner, staff | multipart `file` → `200 {"imported": n, "errors": [{"row", "reason"}]}` |
| `GET /api/orgs/{orgId}/events/{eventId}/attendees.csv` | owner, staff | `200 text/csv; charset=utf-8`, `Content-Disposition: attachment; filename="attendees.csv"` |

- **Check-in.** Unknown code or a ticket of another event → 404; second check-in → 409 `already_checked_in`; void ticket → 409 `ticket_void` (also on a cancelled event, whose tickets the cascade voids); only a still-valid ticket on a cancelled event → 409 `event_cancelled` (CANCEL-LOCK fallback). Body: `code` a string of 1–256 characters without control characters, no other field, else 400. Twenty simultaneous scans of one code → one 200 and nineteen 409. In the same transaction one `ticket.checked_in` webhook event is recorded (`record_event`, with `ticketing_event_id` = the event id, contract T6), carrying the ticket object without its code.
- **Attendee list.** Items are the ticket objects (`app.orders.ticket_json`) without `code`. `q` (at most 200 characters, no control characters) matches a case-insensitive substring of holder name or email; `%`, `_` and `\` match literally. Pagination is the shared contract (`app.pagination`); the cursor scope is `event-attendees:{eventId}:{q}`, so a cursor is refused on another event or another `q`.
- **Import.** UTF-8 with or without BOM, LF or CRLF, csv quoting. Header: the three names `email`, `name`, `ticket_type` in any order (case and surrounding spaces ignored), nothing else. Cells are trimmed. Blank lines are skipped and not counted. Row errors (`row` counts data rows from 1): wrong column count, email failing the registration rule, name blank, whitespace-only or over 200 characters, unknown ticket type, a name matching two ticket types. Valid rows each issue one complimentary ticket (`order_id` null, `price_cents` 0, no ledger entry, fresh `secrets.token_urlsafe(24)` code). If the valid rows need more than `remaining` of any type → 409 `sold_out`, nothing created. Over 1,048,576 bytes or over 1,000 data rows → 413. Not UTF-8, NUL characters, no or wrong header → 400. Cancelled event → 409 `event_cancelled`.
- **Export.** Columns `ticket_id,email,name,ticket_type,status,checked_in_at`, every ticket in every status, oldest first, CRLF lines. Any cell starting with `=`, `+`, `-`, `@`, tab or CR gets a leading `'`; the csv module quotes commas, quotes and newlines.

- **Teams (Addendum A).** Every staff-side door route (check-in, attendee list and search, CSV export, CSV import, cover upload) asks one helper, `app/door_access.py::require_event_access`: org membership (404) → the event exists in this org (404) → the caller covers the event (`app.teams.load_scope(...).covers(events.team_id)`, else the same 404 body as an unknown event). Nothing else about the request is examined first: a hidden event is 404 with a valid ticket code, a malformed body, a bad `q`/cursor/limit, a non-image or an oversized file, and the request changes nothing (ticket stays `valid`, no tickets issued, cover unchanged). Owners, staff in no team and staff covering the event behave as before; unassigned events are covered by every staff member. Writes re-judge coverage inside their transaction with the event row locked (check-in and import `FOR SHARE`, cover `FOR NO KEY UPDATE`) and `team_id` read under that lock; list and export judge it inside their read-only snapshot. The public cover route is unchanged (rule 9).

- **Transfers (Addendum B).** `GET /api/tickets/{ticketId}` and `POST /api/tickets/{ticketId}/transfer` (`app/routes/tickets.py`): only the current holder (the signed-in user whose `email_key` equals the ticket's `holder_email_key`) gets anything; everyone else, the buyer after passing it on and org owners and staff included, gets 404, as does a malformed id. GET returns the ticket with its code. Transfer: 401 → holder 404 (before the body) → body shape 400 → one transaction: event row `FOR SHARE` → ticket row `FOR NO KEY UPDATE` → holder re-read (404) → `to_email` invalid or the holder's own, by email key (400) → `ticket_void` / `ticket_checked_in` (409) → `transfer_closed` (event not published, or `starts_at` reached) → `transfer_limit_reached` (already 3) → holder email and key set, `holder_name` set to `''`, a new code (`secrets.token_urlsafe(24)`), `transfer_count + 1`; id, order, seat and money untouched → `ticket.transferred` webhook (ticket without code, `from_email`, `to_email`, `ticketing_event_id`) in the same transaction. Response `200 {ticket}` without `code`. The old code is unknown to check-in at once. A recipient without an account becomes the holder when they register with that email.
- **Seats and money in the door views (Addendum B).** Check-in, attendee list and export show `seat` and the current holder; the export columns are `ticket_id,email,name,ticket_type,seat,status,checked_in_at` (`seat` empty for unseated tickets). CSV import: a row naming a seated ticket type is a row error ("ticket_type is seated; seated tickets cannot be imported"); imported tickets have `price_cents`, `price_paid_cents`, `fee_cents` and `tax_cents` all 0.

## How it holds together

- **Storage** (`app/migrations/0007_event_covers.sql`): `event_covers(event_id PK → events, content_type, data bytea, byte_size, updated_at)` and `events.has_cover boolean NOT NULL DEFAULT false`. Postgres holds the bytes because the API is stateless with a read-only filesystem.
- **Bounded reading** (`app/uploads.py`, reused by the CSV import): a declared `Content-Length` over the file limit + 64 KiB framing allowance is refused before reading; the stream is counted while Starlette's `MultiPartParser` parses it (so chunked uploads with no `Content-Length` are capped too) and parsing stops at the first byte over; the `file` part itself is then measured exactly. Before a 413 or an early 401/404/400 the rest of the body is drained with `app.http.discard_body` (up to 16 MiB / 5 s), so write-everything-then-read clients still get the error. `request.form()` is not used (no total limit). python-multipart's own logger is silenced because its warnings quote request bytes.
- **Write** (`app/routes/covers.py`): access is checked on a short-lived connection, the body is read with no pooled connection held, then one transaction re-checks the membership `FOR SHARE`, locks the event row `FOR NO KEY UPDATE`, refuses a cancelled event, upserts `event_covers` and sets `has_cover`. Concurrent uploads serialize on the event row; the last to commit wins and the served bytes always match the served type.
- **Check-in** (`app/routes/checkin.py`): access on a short connection, body parsed, then one transaction in the global lock order: membership `FOR SHARE` → event row `FOR SHARE` with its status read → ticket row by code (unique index, scoped to the event) `FOR NO KEY UPDATE`, status re-read and judged (404, then `ticket_void`, `already_checked_in`, then `event_cancelled` for a still-valid ticket of a cancelled event) → `UPDATE ... WHERE id = %s AND status = 'valid'` → `record_event`. Refunds lock the ticket row the same way, so a check-in racing a void has one winner. Deadlock victims are retried (`app.txretry`).
- **Import** (`app/routes/attendees.py`, `app/csvio.py`): access checked (body drained on 401/404), the whole upload read and parsed with no connection held, the ticket types the upload names resolved, and their overdue holds drained with order creation's own pre-step `app.routes.orders.expire_overdue_holds(pool, event_id, ids)` (blocking locks, batches until none is left; finding DOOR-IMPORT-EXPIRY: only the background sweep skips locked rows), then one transaction: membership `FOR SHARE` → event row `FOR SHARE`, status re-read (cancelled → 409) → ticket types of the event resolved by name → needed ticket-type rows `FOR NO KEY UPDATE` in ascending id, `remaining` read under that lock → all checks → `sold = sold + n` per type → one multi-row ticket insert. The database CHECK `sold + held <= quantity` backs the check. `issue_tickets` from `app.orders` was not used: it takes one holder per call and inserts one row per statement; an import has a different holder on every row (up to 1,000), so the module inserts with its own `executemany`.
- **List and export** check membership, the event and read the rows in ONE `REPEATABLE READ, READ ONLY` transaction (finding EVENT-LIST-AUTH): a member removed before the snapshot gets 404, never rows created after the removal. 404 comes before the 400 for a bad `q`, `limit` or cursor. One indexed query per list page, always on `tickets (event_id, seq)`: the event id is bound as `(SELECT %s::text)`, which keeps the planner from walking the global `seq` index and filtering other events' rows (EXPLAIN ANALYZE, 10,000 + 20,000 tickets, bound parameters: list page = Index Scan on `tickets_event_seq_idx`, 0.2–0.7 ms, was 3–13 ms on `tickets_seq_key`; `q` search and export = Bitmap Index Scan on the same index, reading only this event's rows; the export's ticket-type join uses `ticket_types_event_seq_idx`); the export reads every row inside the snapshot and closes it before sending, so a slow client holds no transaction. No row locks.
- **Read**: one query joining `events` (status `published`) and `event_covers`.
- **Routes**: every door route is listed in `app/routes/door.py` (`DOOR_ROUTES`), added to `app.routes.api_routes` with one line.
- **Dependency**: `python-multipart==0.0.34` (required by Starlette's multipart parser).

## How to test

```sh
APP_BASE_URL=http://127.0.0.1:18086 \
GATEHOUSE_PSQL='docker compose -p gatehouse-c-dev -f docker-compose.yml -f <override> exec -T db psql -U gatehouse -d gatehouse' \
.venv/bin/python -m pytest -q tests/test_door_covers.py tests/test_door_checkin.py tests/test_door_attendees.py
```

`tests/door_helpers.py` refuses to run without `APP_BASE_URL`. Tests named `test_db_assisted_*` (cancelled event, staff membership, void ticket, webhook outbox row, cancellation race, exported cells written by other paths) need `GATEHOUSE_PSQL` and skip without it.

## Not built yet

- Structural PNG/JPEG validation beyond the signature (finding COVER-FORMAT, waiting for Arjun's decision).
- A check-in racing a real refund, and a real event cancellation racing imports and check-ins. They are tested with database-assisted stand-ins until the refunds-waitlist routes reach this branch.
- p95 latency of the attendee list with 10,000 tickets: not measured (host busy); query plans checked with EXPLAIN instead (above).
