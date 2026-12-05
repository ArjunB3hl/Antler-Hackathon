# As built: refunds, waitlist, event cancellation (refunds-waitlist area)

Branch `area-refunds-waitlist`. Spec: "API: refunds, ledger and waitlist" (refunds and waitlist;
the ledger read route belongs to the orders area) and "Cancelling an event".

## Refunds — `POST /api/orgs/{orgId}/orders/{orderId}/refunds` (owner)

Files: `app/routes/refunds.py` (handler order and idempotency), `app/refunds.py` (the refund
transaction, `refund_json`), `app/migrations/0009_refunds.sql` (`refunds` table).

Handler order: 401 -> caller's current membership (404) -> order of an event of this org (404)
-> owner (403) -> replay of a stored record with the same fingerprint -> held 400s -> one
transaction. A replay is never served before authorization (REFUND-REPLAY).

The transaction, under `with_deadlock_retry`: advisory lock on (caller, key) -> membership
`FOR SHARE` -> idempotency record re-checked -> event `FOR SHARE` -> order `FOR NO KEY UPDATE`
-> 400 for any id that is not a ticket of this order -> 409 `idempotency_conflict` ->
409 `invalid_order_state` -> ticket types `FOR NO KEY UPDATE` ascending -> tickets
`FOR NO KEY UPDATE` ascending, statuses re-read from the locked rows -> 409 `already_refunded`
(void) -> 409 `ticket_checked_in`. Then: `UPDATE tickets SET status='void' ... AND
status='valid' RETURNING ticket_type_id, price_cents` (row count asserted), `sold = sold - n`
per type, the release hook `app.waitlist.on_inventory_released` per type (ticket-type rows
still locked), order -> `refunded` (no un-voided ticket left) or `partially_refunded`, one
`refund` ledger entry for the summed `price_cents` (0 for free tickets, still written), the
refund row, `record_event(order.refunded, {"order", "refund"})`, the idempotency record.

Refund object: `{"id", "order_id", "amount_cents", "ticket_ids", "created_at"}`; response
`201 {"refund", "order"}`.

Idempotency keys share `idempotency_keys` (and its advisory lock) with create-order: keys are
per user across both routes. The fingerprint is `{"op": "refund", org_id, order_id, sorted
ticket_ids}`.

## How to test

    APP_BASE_URL=http://127.0.0.1:18088 \
    GATEHOUSE_COMPOSE='docker compose -p gatehouse-e-dev -f docker-compose.yml -f <override>' \
    .venv/bin/python -m pytest -q tests/test_refunds_waitlist_*.py

`tests/refunds_waitlist_support.py` refuses to run without `APP_BASE_URL`. Paid orders with
a price use `POST /api/orders/{id}/pay` when the stack has it, otherwise they are marked paid
in the database exactly as the pay route does (skipped without `GATEHOUSE_COMPOSE`).
Checked-in tickets are made with a database update (the door area owns check-in).

## Waitlist — `POST|DELETE /api/events/{eventId}/ticket-types/{ttId}/waitlist`, `GET .../waitlist/me`

Files: `app/waitlist.py` (release hook, positions), `app/routes/waitlist.py`,
`app/migrations/0014_waitlist.sql` (`waitlist_entries`, UNIQUE (ticket_type_id, user_id)).

- Unpublished/unknown event or a type of another event → 404 on all three (401 first).
- Join: overdue holds on the type are expired first; then one transaction: event `FOR SHARE`,
  ticket type `FOR NO KEY UPDATE`, clock read after the locks → 409 `sales_closed` (started),
  409 `not_sold_out` (remaining > 0), 409 `already_on_waitlist`; → `201 {"position": n}`.
- Position = number of entries of the type with seq ≤ the caller's (one statement).
- Leave: same two locks, delete → 204, or 404 when not on the list.
- `on_inventory_released(conn, ticket_type_id, units)`: called inside every releasing
  transaction with the type row locked and counters already decremented, the event held
  `FOR SHARE` by the caller; it never locks the event. If the event is published and not
  started, for each released unit (capped at `remaining`) it deletes the first entry and
  creates a `pending` order for 1 holding the unit (`held + 1`, `expires_at` =
  clock_timestamp() + ORDER_HOLD_SECONDS), or for a 0-price type a `paid` order with its ticket
  (`sold + 1`), and records `waitlist.promoted` `{"order", "ticket_type_id"}`.
- Callers today: refunds. Order cancel and expiry are wired by the orders area (one call
  after each `release_inventory` in `app/inventory.py`).

## Event cancel — `POST /api/orgs/{orgId}/events/{eventId}/cancel` (owner)

Files: `app/routes/event_cancel.py`, `app/event_cancel.py` (`cancel_event_cascade`).

401 → membership 404 → event of this org 404 → owner 403 → one transaction: membership
`FOR SHARE`, event `FOR NO KEY UPDATE`, already cancelled → 409 `event_cancelled`, then the
cascade: lock the event's orders (ascending id) and ticket types (ascending id); then fresh
set-based statements keyed by the event: void every non-void ticket (checked-in and
complimentary included) returning per-order sums; `paid`/`partially_refunded` → `refunded`;
one `refund` ledger entry per such order for the tickets voided now with amount > 0;
`pending` → `cancelled`; `sold = held = 0` without the release hook; waitlist entries deleted;
event `cancelled`; `order.refunded` per refunded order, then `event.cancelled`. Constant
statement count except `record_event`, which runs once per refunded order.

## Not built / open

- Order cancel and expiry don't promote until the orders area adds the hook call.
- `refund_idempotency_keys` (0014) is created but unused: it is ready if Arjun chooses
  separate key namespaces for refunds.
- Open decisions: see `docs/decisions/refunds-waitlist.md` (rows marked "open").
