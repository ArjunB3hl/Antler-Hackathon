# As built: refunds, waitlist, event cancellation (refunds-waitlist area)

Branch `area-refunds-waitlist`. Spec: "API: refunds, ledger and waitlist" (refunds and waitlist;
the ledger read route belongs to the orders area) and "Cancelling an event".

## Refunds — `POST /api/orgs/{orgId}/orders/{orderId}/refunds` (owner, or lead of the order's event)

Files: `app/routes/refunds.py` (handler order and idempotency), `app/refunds.py` (the refund
transaction, `refund_json`), `app/migrations/0009_refunds.sql` (`refunds` table).

Handler order (Addendum A): 401 -> caller's current membership (404) -> order of an event of
this org (404) -> caller covers the order's event (else the same 404) -> org owner or lead of
the event (403) -> held 400s -> one transaction. Steps 2-5 run in one read-only REPEATABLE
READ snapshot. No idempotency record is read before the transaction
(REFUND-REPLAY, MON-REFUND-REPLAY-TOCTOU): a replay is served only after the locked re-checks.

The transaction, under `with_deadlock_retry`: advisory lock on (caller, key) -> membership
`FOR SHARE` (role re-read) -> event `FOR SHARE` with its `team_id` read under the lock
(`app.refunds.lock_event_of_order`) -> scope re-checked (`load_scope` +
`app.refunds.refund_denial`, 404/403) -> idempotency record looked up (same fingerprint ->
stored response verbatim; else remember a conflict) -> order `FOR NO KEY UPDATE`
-> 400 for any id that is not a ticket of this order -> 409 `idempotency_conflict` ->
409 `invalid_order_state` -> ticket types `FOR NO KEY UPDATE` ascending -> tickets
`FOR NO KEY UPDATE` ascending, statuses re-read from the locked rows -> 409 `already_refunded`
(void) -> 409 `ticket_checked_in`. Then: `UPDATE tickets SET status='void' ... AND
status='valid' RETURNING ticket_type_id, price_cents` (row count asserted), `sold = sold - n`
per type, the release hook `app.waitlist.on_inventory_released` per type (ticket-type rows
still locked), order -> `refunded` (no un-voided ticket left) or `partially_refunded`, one
`refund` ledger entry for the summed `price_cents` (0 for free tickets, still written), the
refund row, `record_event(order.refunded, {"order", "refund"})`, the idempotency record.

REF-01 (Arjun 2026-12-05): a body of exactly `{"ticket_ids": []}` with a valid key is not
refused at the held-400 step; it runs the same transaction up to the idempotency lookup, then
`app.refunds.refuse_empty_refund` locks the order: `pending`, `cancelled` or `expired` (Arjun,
final candidate 5 Dec) -> 409 `idempotency_conflict` (reused key, other body) else 409
`invalid_order_state`; any other status (paid, partially refunded, refunded) -> the same 400
`validation_error` as before. Always a refusal: nothing is written or stored, so a failed
request leaves its key available (the same key later succeeds on a refundable order). A real
ticket of another order on a pending/cancelled/expired order stays 400 (not a ticket of this
order). A key consumed by a successful refund: a different valid body -> 409
`idempotency_conflict`; the same body -> the stored 201 verbatim. Check order: 401 -> 404 -> 403 -> 400 (key, malformed body, malformed ids) -> [locked]
404/403 re-check -> REF-01 409 / 400 for `[]`, else the steps above.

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

401 → membership 404 → event of this org 404 → caller covers the event (else the same 404,
Addendum A) → owner 403 (`cancel_denial`) → one transaction: membership `FOR SHARE`, event
`FOR NO KEY UPDATE` with its `team_id`, the denial re-checked, already cancelled → 409 `event_cancelled`, then the
cascade: lock the event's orders (ascending id) and ticket types (ascending id); then fresh
set-based statements keyed by the event: void every non-void ticket (checked-in and
complimentary included) returning per-order sums; `paid`/`partially_refunded` → `refunded`;
one `refund` ledger entry per such order for the tickets voided now with amount > 0;
one `refunds` row per such order (amount 0 included) for the tickets voided now;
`pending` → `cancelled`; `sold = held = 0` without the release hook; waitlist entries deleted;
event `cancelled`; `order.refunded` per refunded order with `data = {"refund", "order"}`
(the refund serialized by `app.refunds.refund_json`, Arjun 2026-12-05), then `event.cancelled`.
Constant statement count except `record_event`, which runs once per refunded order.

## Addendum A (teams) in this area

- Scope comes from `app.teams.load_scope` (owner, covered teams, led teams); the decision for a
  refund lives in one function, `app.refunds.refund_denial`, and for cancel in
  `app.routes.event_cancel.cancel_denial`.
- Refund: owner, or a lead of the order's event's team or of an ancestor team. A caller who
  does not cover the event gets the same 404 as an unknown order; one who covers it without
  leading it (staff in no team, a plain team member, any lead on an unassigned event) → 403.
- Event cancel stays owner-only: covering staff → 403, non-covering staff → 404.
- Waitlist routes are unchanged (any signed-in user).
- Producers pass `ticketing_event_id` to every `record_event` (refund 1, promotion 1,
  cancel 2; `tests/test_refunds_waitlist_producers_unit.py`). The webhooks area does not store
  that column yet; the DB check in `test_refunds_waitlist_teams.py` skips until it does.
- Tests: `tests/test_refunds_waitlist_teams.py` (tree R > C plus S; E in C; one unassigned
  event).

## Addendum B (promo codes, fees and tax, seats, transfers) in this area

- **Refund amount:** per ticket `refunded_cents = price_paid_cents + tax_cents` (the checkout
  snapshot; fees are kept), written in the same UPDATE that voids it (`app.refunds.REFUND_OWED`,
  the one place). The refund's `amount_cents` and its ledger entry are the sum of those; the
  entry's `fee_cents` is 0 and its `tax_cents` the voided tickets' `tax_cents` (R1.1). A refund
  of 0 (price paid 0, tax 0, fee kept) still writes its 0-amount entry, as before. A refund never
  touches a promo redemption. A transferred ticket is refunded exactly like any other: the
  refund is on the buyer's order and the ticket becomes `void` for its current holder.
- **Seats on refund:** after `sold - n`, the exact seats of the voided tickets (`tickets.seat_id`)
  are freed (`app.seats.free_seats`), then `on_inventory_released(conn, tt, n, seat_ids=[...])`.
- **Event cancel:** pending orders → `cancelled` first, their promo redemptions released through
  orders' `release_promo_redemptions` (before any ticket-type lock, R1.2); then every ticket voided
  now gets `refunded_cents = price_paid_cents + fee_cents + tax_cents`; a ticket refunded earlier
  is not touched (built default, the question is with Arjun; the one place is
  `app.event_cancel.CANCEL_OWED_*`, and the alternative is one word). One refund entry per order
  owed > 0, with its fee and tax parts. One `refunds` row per refunded order (Arjun 2026-12-05):
  `amount_cents` = the order's owed sum (= its ledger entry, 0 for a 0-total order, which gets no
  entry), `ticket_ids` = the tickets voided now in ticket order; the `order.refunded` webhook
  carries it as `data.refund`. An order with no ticket voided now (only possible for rows made
  outside the API) keeps `data = {"order"}`, since a refund row needs at least one ticket.
  Every seat of the event becomes `available`, counters `sold = held = 0`, waitlist cleared,
  nobody promoted.
- **Promotion (`app.waitlist.on_inventory_released`):** priced fresh with `app.pricing.quote_unit`
  (current price, fee and tax rate, never a promo); the order stores subtotal/fees/tax/total and
  the line's unit columns. Branches on `quote.total_cents == 0` (R1.4): zero total → `paid` at
  once with its ticket (seated: seat sold, ticket carries the seat); otherwise `pending`, holding
  the unit and, for a seated type, THAT seat. Seated: each freed seat still available goes, in
  seat-map order, to the next waiter; a freed seat nobody waits for stays `available`.
- **Invariant:** `sum(tickets.refunded_cents over void tickets) = sum(refund ledger entries)`;
  every test in `tests/test_refunds_waitlist_addendum_b.py` asserts it
  (`assert_refunds_match_ledger`), plus once over every org this area's tests made, legacy
  backfilled data included.

## Not built / open

- Order cancel and expiry don't promote until the orders area adds the hook call.
- `refund_idempotency_keys` (0014) is created but unused: it is ready if Arjun chooses
  separate key namespaces for refunds.
- Open decisions: see `docs/decisions/refunds-waitlist.md` (rows marked "open").
