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

## How it holds together

- **Storage** (`app/migrations/0007_event_covers.sql`): `event_covers(event_id PK → events, content_type, data bytea, byte_size, updated_at)` and `events.has_cover boolean NOT NULL DEFAULT false`. Postgres holds the bytes because the API is stateless with a read-only filesystem.
- **Bounded reading** (`app/uploads.py`, reused by the CSV import): a declared `Content-Length` over the file limit + 64 KiB framing allowance is refused before reading; the stream is counted while Starlette's `MultiPartParser` parses it (so chunked uploads with no `Content-Length` are capped too) and parsing stops at the first byte over; the `file` part itself is then measured exactly. Before a 413 or an early 401/404/400 the rest of the body is drained with `app.http.discard_body` (up to 16 MiB / 5 s), so write-everything-then-read clients still get the error. `request.form()` is not used (no total limit). python-multipart's own logger is silenced because its warnings quote request bytes.
- **Write** (`app/routes/covers.py`): access is checked on a short-lived connection, the body is read with no pooled connection held, then one transaction re-checks the membership `FOR SHARE`, locks the event row `FOR NO KEY UPDATE`, refuses a cancelled event, upserts `event_covers` and sets `has_cover`. Concurrent uploads serialize on the event row; the last to commit wins and the served bytes always match the served type.
- **Read**: one query joining `events` (status `published`) and `event_covers`.
- **Routes**: every door route is listed in `app/routes/door.py` (`DOOR_ROUTES`), added to `app.routes.api_routes` with one line.
- **Dependency**: `python-multipart==0.0.34` (required by Starlette's multipart parser).

## How to test

```sh
APP_BASE_URL=http://127.0.0.1:18086 \
GATEHOUSE_PSQL='docker compose -p gatehouse-c-dev -f docker-compose.yml -f <override> exec -T db psql -U gatehouse -d gatehouse' \
.venv/bin/python -m pytest -q tests/test_door_covers.py
```

`tests/door_helpers.py` refuses to run without `APP_BASE_URL`. Tests named `test_db_assisted_*` (cancelled event, staff membership) need `GATEHOUSE_PSQL` and skip without it.

## Not built yet

Check-in, attendee list, CSV import and CSV export (piece 2).
