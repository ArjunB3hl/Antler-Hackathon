# Orders: Addendum B as built

Scope: checkout with promo codes and reserved seats, the per-unit price snapshot, payment from
the stored total, release on unpaid cancel and expiry, buyer views with the code-disclosure
policy, and the ledger's fee and tax figures. Source of truth: [Addendum B](../../event/addendum-b-promo-transfers-seats-fees.md).

## Prices (`app/pricing.py`, the only place they are calculated)

Per ticket: discount `percent` = floor(price × value / 100), `amount` = min(value, price), only
on the promo's eligible types and never on the fee; paid = price − discount; tax =
(paid + fee) × bps / 10,000 rounded to the nearest cent, halves up, per ticket, then summed.
The addendum's example: 1,001c at 50 %, fee 4c, 10 % tax: discount 500, paid 501, tax 51,
total 556. An order is free only when its total is 0 (a 0-price ticket with a fee is not).

The quote is taken once, inside the create-order transaction, and stored per unit on the order
line (`unit_discount_cents`, `unit_fee_cents`, `unit_tax_cents`) and in the order totals
(`subtotal_cents`, `discount_cents`, `fees_cents`, `tax_cents`, `total_cents`). Tickets copy it
at issue (`price_paid_cents`, `fee_cents`, `tax_cents`). Pay charges the stored `total_cents`;
editing a price, fee or tax rate later changes nothing already ordered.

## Checkout (`POST /api/events/{eventId}/orders`)

Body: `items` (each line `ticket_type_id` plus exactly one of `quantity` or `seats`) and an
optional `promo_code`. Order of checks: 401 -> exact replay (same key and fingerprint; before
anything, after the event check, and again under the key lock) -> 404 event -> 400
`validation_error` / `max_per_order_exceeded` -> 400 `invalid_promo_code` -> 409
`idempotency_conflict` -> 409 `sales_closed` -> 409 `sold_out` / `seat_unavailable` -> 409
`promo_code_already_used` -> 409 `promo_code_exhausted`. Every check runs before any write.

- Codes and labels (Arjun, 2026-12-05): one rule in `app.validation`, shared with the
  management routes: NFC first, then Unicode letters, ASCII digits and hyphens, length in NFC
  characters. `canonical_promo_code` = `str.upper()` of the valid NFC text (café-10 -> CAFÉ-10),
  else None, and only that value is ever bound (a NUL code is 400 `invalid_promo_code`, never a
  500); `seat_label_key` = casefold of the NFC label (ASCII: lower(), so old keys are unchanged).
- Seat lists of one seated type merge by label key (case-insensitive); a repeat after merging,
  or a line with neither or both of `quantity` / `seats`, is a held 400 that can never replay.
- Fingerprint: lines merged per type and sorted, seat keys lower-cased and sorted, promo
  upper-cased. A body with no promo and no seats hashes exactly as before Addendum B, so keys
  stored before the upgrade still replay.
- Pre-step: every overdue pending order of the event that holds a requested type, or that
  redeemed the requested promo code, is expired first (redemption and seats released), so an
  expired hold never answers a false `sold_out`, `seat_unavailable`, `promo_code_already_used`
  or `promo_code_exhausted`.
- Lock order: idempotency advisory lock -> event `FOR SHARE` -> promo row -> ticket types
  ascending (`FOR NO KEY UPDATE`). The seated type's row lock is the only seat lock. The order
  row is inserted before seats are held or sold.

## Release

Unpaid cancel and expiry (request pre-step, pay's own check, the background sweep) delete the
order's redemption and decrement the code by exactly the rows deleted
(`app.inventory.release_promo_redemptions`, promo rows locked ascending before any ticket
type), free the order's seats, and release held units through `release_inventory(..., *,
seat_ids=None)` and the waitlist hook.

## Views and the code policy (`app.orders.may_see_code`)

A ticket's `code` is shown only to its current holder, or to an org owner or staff member
through an organizer route. The buyer's `GET /api/orders/{id}` and `GET /api/me/orders` list
every ticket of the order (each `/me/orders` order carries `tickets`), and omit `code` on
tickets someone else now holds. An org member who is not the buyer gets the organizer view
(every code). The org order list carries no tickets.

## Ledger

The payment entry is the order's `total_cents`, with its `fee_cents` and `tax_cents` parts
stored on the entry (migration `0020`, not shown in the entry JSON). The summary adds
`fees_cents` and `tax_cents`: payments' parts minus refunds' parts, in the same statement over
the same scoped entries as `gross_cents` and `refunded_cents`.

## Open readings (left as built)

- A line with `quantity` set and an explicit `seats: null` is accepted as a quantity line.
- A zero-total order fires no `order.paid`.
- The ledger follows the event's current team (Addendum A reading, with Arjun).
- A buyer who is also an org member gets the buyer view on `GET /api/orders/{id}`.

## Tests

`tests/test_pricing_unit.py`, `tests/test_orders_addendum_b.py` (prices, races, release, the
two review regressions, legacy fingerprint), `tests/test_orders_addendum_b_views.py` (views
after a transfer, ledger identities after a refund and an event cancel, plain-order lifecycle),
`tests/test_orders_checkout_hardening.py` (NUL codes, 100,000-label lines),
`tests/test_addendum_b_unicode_and_offsets.py` (Unicode codes and labels, promo offsets).
