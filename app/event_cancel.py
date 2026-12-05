"""Event cancellation: the whole cascade, as one function inside the caller's transaction.

`cancel_event_cascade(conn, event_row)` is called with the event row already locked FOR NO KEY
UPDATE (after the caller's membership check) and the event known not to be cancelled. Every
path that touches an event's orders, tickets or inventory (create-order, pay, order cancel,
refund, waitlist join/leave, expiry) first takes that event row FOR SHARE, so by the time the
cascade holds its lock every in-flight release, promotion and payment has committed, and none
can start until the cascade commits and they see `cancelled`.

Lock order: event (caller) -> the event's orders in ascending id -> the promo codes of its
pending orders in ascending id (`app.inventory.release_promo_redemptions`) -> its ticket types
in ascending id -> tickets (taken by the set-based UPDATE).
Seats have no lock of their own: the ticket-type locks cover them (contract B2). Every write below is a fresh
set-based statement keyed by the event, run after all those locks are held, never derived
from ids collected earlier (defence in depth against a promotion that slipped past):

0. every `pending` order becomes `cancelled`, and their promo redemptions are released
   through orders' `release_promo_redemptions` (rows deleted, `redemptions - n`) BEFORE any
   ticket-type lock (contract R1.2); paid redemptions stay used;
1. void every ticket of the event that is not void yet (checked-in and complimentary tickets
   included), adding to each ticket's `refunded_cents` what the cancel owes for it
   (`CANCEL_OWED_*`, the ONE place: Addendum B, `price_paid_cents + fee_cents + tax_cents`
   for a ticket voided now, 0 for a ticket refunded earlier), returning per order the sums;
2. every `paid` / `partially_refunded` order becomes `refunded`;
3. ONE `refund` ledger entry per order whose sum from step 1 is > 0, with its fee and tax
   parts (contract R1.1); and ONE `refunds` row per order moved to `refunded` in step 2
   (amount = that order's sum from step 1, possibly 0; ticket_ids = its tickets voided now), so
   its `order.refunded` carries `{"refund", "order"}` like a direct refund (Arjun, 2026-12-05);
4. (pending orders: done in step 0);
5. every seat of the event becomes `available`, and the event's ticket types get `sold = 0,
   held = 0` (every ticket is void and no order is pending any more) WITHOUT calling the
   release hook: nobody is promoted;
6. the event's waitlist entries are deleted (under the ticket-type locks, so no later
   promotion can find one);
7. the event becomes `cancelled`;
8. webhook events: `order.refunded` (`{"refund": ..., "order": ...}`, the refund serialized by
   `app.refunds.refund_json` as the refund route's 201) for each order moved to `refunded` here,
   then `event.cancelled` (`{"event": ...}`) last.

Steps 1-7 are a constant number of statements whatever the event's size. Step 8 calls
`record_event` once per refunded order (two statements each).
"""

from __future__ import annotations

import json
from collections import defaultdict
from typing import Any

from psycopg import AsyncConnection

from app.inventory import release_promo_redemptions
from app.orders import ITEM_SEATS_SQL, ORDER_COLUMNS, order_json
from app.refunds import REFUND_COLUMNS, refund_json
from app.routes.events import EVENT_COLUMNS, event_json
from app.webhooks.events import EVENT_CANCELLED, ORDER_REFUNDED, record_event

_LOCK_ORDERS = "SELECT count(*) FROM (SELECT id FROM orders WHERE event_id = %s ORDER BY id FOR NO KEY UPDATE) o"
_LOCK_TYPES = (
    "SELECT count(*) FROM (SELECT id FROM ticket_types WHERE event_id = %s ORDER BY id "
    "FOR NO KEY UPDATE) t"
)
# What an event cancel pays back per ticket, on top of what the ticket already got back (its
# `refunded_cents`), split into price, fee and tax parts. THE ONE PLACE ("extra owed at
# cancel"). Built default: a ticket voided now gets everything it cost, fees included; a ticket
# refunded before the cancel (already void) gets nothing more, so its retained fee stays. The
# alternative reading (return that retained fee too) is one line: CANCEL_OWED_FEE's
# `ELSE 0` -> `ELSE fee_cents` (step 3 then writes that order's extra ledger entry; the tickets'
# refunded_cents and the ledger stay equal). Tickets of no order (CSV import) owe nothing, so
# the ticket side and the ledger side agree by construction.
CANCEL_OWED_PRICE = "CASE WHEN status <> 'void' THEN price_paid_cents ELSE 0 END"
CANCEL_OWED_FEE = "CASE WHEN status <> 'void' THEN fee_cents ELSE 0 END"
CANCEL_OWED_TAX = "CASE WHEN status <> 'void' THEN tax_cents ELSE 0 END"
_VOID_ALL = f"""
WITH owed AS (
    SELECT id, seq, order_id, status <> 'void' AS fresh,
           CASE WHEN order_id IS NULL THEN 0 ELSE {CANCEL_OWED_PRICE} END AS price,
           CASE WHEN order_id IS NULL THEN 0 ELSE {CANCEL_OWED_FEE} END AS fee,
           CASE WHEN order_id IS NULL THEN 0 ELSE {CANCEL_OWED_TAX} END AS tax
    FROM tickets WHERE event_id = %s
), voided AS (
    UPDATE tickets t
    SET status = 'void', refunded_cents = t.refunded_cents + o.price + o.fee + o.tax
    FROM owed o
    WHERE t.id = o.id AND (t.status <> 'void' OR o.price + o.fee + o.tax > 0)
    RETURNING o.id, o.seq, o.fresh, o.order_id, o.price, o.fee, o.tax
)
SELECT order_id, sum(price + fee + tax)::bigint, sum(fee)::bigint, sum(tax)::bigint,
       coalesce(array_agg(id ORDER BY seq) FILTER (WHERE fresh), '{{}}')
FROM voided
WHERE order_id IS NOT NULL
GROUP BY order_id
"""
_REFUND_PAID = f"""
UPDATE orders SET status = 'refunded'
WHERE event_id = %s AND status IN ('paid', 'partially_refunded')
RETURNING {ORDER_COLUMNS}
"""
_LEDGER = """
INSERT INTO ledger_entries (id, org_id, order_id, type, amount_cents, fee_cents, tax_cents)
SELECT gen_random_uuid()::text, %s, x.order_id, 'refund', x.amount, x.fee, x.tax
FROM unnest(%s::text[], %s::bigint[], %s::bigint[], %s::bigint[]) AS x(order_id, amount, fee, tax)
WHERE x.amount > 0
"""
# One refund row per order that gets `order.refunded` (Arjun, 2026-12-05: the webhook carries
# `{"refund", "order"}` like a direct refund). Same table and columns as the refund route;
# amount = what this cancellation pays back for the order; ticket_ids = its tickets voided now
# (ticket creation order). One statement whatever the event's size.
_INSERT_REFUNDS = f"""
INSERT INTO refunds (id, org_id, order_id, amount_cents, ticket_ids)
SELECT gen_random_uuid()::text, %s, x.order_id, x.amount,
       ARRAY(SELECT jsonb_array_elements_text(x.ticket_ids))
FROM jsonb_to_recordset(%s::jsonb) AS x(order_id text, amount bigint, ticket_ids jsonb)
RETURNING {REFUND_COLUMNS}
"""
_FREE_SEATS = """
UPDATE seats SET status = 'available', order_id = NULL
WHERE status <> 'available'
  AND ticket_type_id IN (SELECT id FROM ticket_types WHERE event_id = %s)
"""
_CANCEL_PENDING = (
    "UPDATE orders SET status = 'cancelled' WHERE event_id = %s AND status = 'pending' RETURNING id"
)
_RESET_COUNTERS = "UPDATE ticket_types SET sold = 0, held = 0 WHERE event_id = %s"
_CLEAR_WAITLIST = """
DELETE FROM waitlist_entries w USING ticket_types t
WHERE w.ticket_type_id = t.id AND t.event_id = %s
"""
_MARK_CANCELLED = f"UPDATE events SET status = 'cancelled' WHERE id = %s RETURNING {EVENT_COLUMNS}"
_ITEMS_OF_ORDERS = f"""
SELECT i.order_id, i.ticket_type_id, i.quantity, i.unit_price_cents, i.unit_discount_cents,
       i.unit_fee_cents, i.unit_tax_cents, {ITEM_SEATS_SQL}
FROM order_items i JOIN ticket_types t ON t.id = i.ticket_type_id
WHERE i.order_id = ANY(%s)
ORDER BY i.order_id, t.seq
"""


async def cancel_event_cascade(conn: AsyncConnection, event_row: tuple) -> dict[str, Any]:
    """Inside a transaction, the event row locked FOR NO KEY UPDATE. Returns the event JSON."""
    event_id, org_id = event_row[0], event_row[1]  # EVENT_COLUMNS: id, org_id, ...

    await conn.execute(_LOCK_ORDERS, (event_id,))
    cur = await conn.execute(_CANCEL_PENDING, (event_id,))
    cancelled_ids = sorted(row[0] for row in await cur.fetchall())
    if cancelled_ids:
        await release_promo_redemptions(conn, cancelled_ids)  # promo rows, before the types
    await conn.execute(_LOCK_TYPES, (event_id,))

    cur = await conn.execute(_VOID_ALL, (event_id,))
    owed: dict[str, tuple[int, int, int]] = {}
    voided_ids: dict[str, list[str]] = {}
    for order_id, amount, fee, tax, ticket_ids in await cur.fetchall():
        owed[order_id] = (amount, fee, tax)
        voided_ids[order_id] = list(ticket_ids)

    cur = await conn.execute(_REFUND_PAID, (event_id,))
    refunded_rows = await cur.fetchall()
    refunded_ids = [row[0] for row in refunded_rows]
    owed_ids = sorted(owed)
    if owed_ids:
        await conn.execute(_LEDGER, (
            org_id, owed_ids, [owed[o][0] for o in owed_ids], [owed[o][1] for o in owed_ids],
            [owed[o][2] for o in owed_ids],
        ))

    # The refund objects, for exactly the orders that get `order.refunded`. An order of that set
    # always has a ticket voided now (paid / partially_refunded = some ticket not void yet); the
    # filter only guards the table's non-empty ticket_ids CHECK against data made outside the API.
    refund_of: dict[str, dict[str, Any]] = {}
    rows = [
        {"order_id": o, "amount": owed.get(o, (0, 0, 0))[0], "ticket_ids": voided_ids[o]}
        for o in refunded_ids if voided_ids.get(o)
    ]
    if rows:
        cur = await conn.execute(_INSERT_REFUNDS, (org_id, json.dumps(rows)))
        for refund_row in await cur.fetchall():
            refund_of[refund_row[1]] = refund_json(refund_row)  # REFUND_COLUMNS: id, order_id, ...

    await conn.execute(_FREE_SEATS, (event_id,))
    await conn.execute(_RESET_COUNTERS, (event_id,))
    await conn.execute(_CLEAR_WAITLIST, (event_id,))
    cur = await conn.execute(_MARK_CANCELLED, (event_id,))
    event = event_json(await cur.fetchone())

    if refunded_ids:
        cur = await conn.execute(_ITEMS_OF_ORDERS, (refunded_ids,))
        items: dict[str, list[tuple]] = defaultdict(list)
        for order_id, *item in await cur.fetchall():
            items[order_id].append(tuple(item))
        for row in refunded_rows:
            order = order_json(row, items[row[0]])
            refund = refund_of.get(row[0])
            data = {"refund": refund, "order": order} if refund is not None else {"order": order}
            await record_event(
                conn, org_id=org_id, event_type=ORDER_REFUNDED, data=data,
                ticketing_event_id=event_id,
            )
    await record_event(
        conn, org_id=org_id, event_type=EVENT_CANCELLED, data={"event": event},
        ticketing_event_id=event_id,
    )
    return event
