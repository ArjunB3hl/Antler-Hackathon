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

## Not built yet

See the end of this file once pieces 2 and 3 land.
