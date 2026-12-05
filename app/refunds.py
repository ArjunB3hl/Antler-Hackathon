"""Refunds: the one transaction that voids tickets of a paid order and writes the money back.

`refund_tickets` runs inside the caller's transaction and does every step of a refund:

Lock order (the global rule): idempotency advisory lock (caller) -> membership row (caller)
-> event row FOR SHARE (caller, `lock_event_of_order`) -> order row FOR NO KEY UPDATE -> ticket-type rows FOR NO KEY UPDATE
in ascending id -> ticket rows FOR NO KEY UPDATE in ascending id. Ticket statuses are read
again from the locked rows, and the void is written with `AND status = 'valid'`, so a refund
racing another refund or a check-in of the same ticket has exactly one winner.

Checks, in the spec's order (400 before 409), all before any write:
  400 `validation_error`   a ticket id that is not a ticket of THIS order (unknown ids too);
  409 `idempotency_conflict` the key was used for a different request (decided by the caller,
                           passed in as `conflict`);
  409 `invalid_order_state` the order is not `paid` or `partially_refunded`;
  409 `already_refunded`   a requested ticket is already void;
  409 `ticket_checked_in`  a requested ticket is checked in.
The 409 order lives in `_STATE_CHECKS`, one place, so it can be changed in one line.

Writes, in one transaction: tickets -> `void` with `refunded_cents = price_paid_cents +
tax_cents` (Addendum B: the price snapshot taken at checkout; fees are NOT refunded) in the
same UPDATE; per ticket type `sold = sold - n`, the exact seats of the voided tickets freed
(`app.seats.free_seats`), then the release hook `app.waitlist.on_inventory_released` with
those `seat_ids` (still holding the ticket-type lock, so released units and seats go to the
waitlist before any public order can take them); the order becomes `refunded` when none of
its tickets is left un-voided, else `partially_refunded`; ONE `refund` ledger entry for the sum
of the voided tickets' `refunded_cents` (0 for free tickets, still written); the refund row;
the `order.refunded` webhook event. The amount comes from the voiding statement's own
RETURNING rows, so the ledger, the refund and the tickets' `refunded_cents` cannot disagree.
A refund never touches a promo redemption. A transferred ticket is refunded like any other:
the refund belongs to the order's buyer and the ticket becomes void for its current holder.
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from typing import Any

from psycopg import AsyncConnection

from app.errors import ApiError
from app.http import format_timestamp
from app.orders import ITEMS_OF_ORDER, ORDER_COLUMNS, order_json
from app.orgs import forbidden, not_found
from app.seats import free_seats
from app.teams import TeamScope
from app.waitlist import on_inventory_released
from app.webhooks.events import ORDER_REFUNDED, record_event

REFUNDABLE = ("paid", "partially_refunded")

REFUND_COLUMNS = "id, order_id, amount_cents, ticket_ids, created_at"


def refund_json(row: tuple) -> dict[str, Any]:
    """The only serializer for refunds."""
    refund_id, order_id, amount_cents, ticket_ids, created_at = row
    return {
        "id": refund_id,
        "order_id": order_id,
        "amount_cents": amount_cents,
        "ticket_ids": list(ticket_ids),
        "created_at": format_timestamp(created_at),
    }


def _invalid_tickets() -> ApiError:
    return ApiError(400, "validation_error", "Every ticket must belong to this order")


_LOCK_EVENT_OF_ORDER = """
SELECT e.team_id FROM events e
WHERE e.id = (SELECT o.event_id FROM orders o WHERE o.id = %s) AND e.org_id = %s
FOR SHARE
"""
_LOCK_ORDER = f"SELECT {ORDER_COLUMNS} FROM orders WHERE id = %s FOR NO KEY UPDATE"
_TICKETS_OF_ORDER = (
    "SELECT id, ticket_type_id FROM tickets WHERE id = ANY(%s) AND order_id = %s"
)
_LOCK_TICKET_TYPES = (
    "SELECT id FROM ticket_types WHERE id = ANY(%s) ORDER BY id FOR NO KEY UPDATE"
)
_LOCK_TICKETS = "SELECT id, status FROM tickets WHERE id = ANY(%s) ORDER BY id FOR NO KEY UPDATE"
# What an ordinary refund pays back per ticket (Addendum B: fees are kept). The one place.
REFUND_OWED = "price_paid_cents + tax_cents"
_VOID = f"""
UPDATE tickets SET status = 'void', refunded_cents = {REFUND_OWED}
WHERE id = ANY(%s) AND order_id = %s AND status = 'valid'
RETURNING ticket_type_id, refunded_cents, seat_id, tax_cents
"""
_UNSELL = "UPDATE ticket_types SET sold = sold - %s WHERE id = %s"
_LEFT_IN_ORDER = "SELECT count(*) FROM tickets WHERE order_id = %s AND status <> 'void'"
_SET_ORDER_STATUS = f"UPDATE orders SET status = %s WHERE id = %s RETURNING {ORDER_COLUMNS}"
# Contract R1.1: the entry carries the fee and tax parts paid back (an ordinary refund keeps
# the fee: fee part 0, tax part = the voided tickets' tax_cents).
_INSERT_LEDGER = (
    "INSERT INTO ledger_entries (id, org_id, order_id, type, amount_cents, fee_cents, tax_cents) "
    "VALUES (%s, %s, %s, 'refund', %s, 0, %s)"
)
_INSERT_REFUND = f"""
INSERT INTO refunds (id, org_id, order_id, amount_cents, ticket_ids)
VALUES (%s, %s, %s, %s, %s)
RETURNING {REFUND_COLUMNS}
"""


def _order_status(order_row: tuple) -> str:
    return order_row[3]  # ORDER_COLUMNS: id, user_id, event_id, status, ...


def _state_checks(order_row: tuple, statuses: list[str]) -> ApiError | None:
    """The 409s after idempotency_conflict, in order. Change the order here only."""
    if _order_status(order_row) not in REFUNDABLE:
        return ApiError(409, "invalid_order_state", "Only paid or partially refunded orders can be refunded")
    if "void" in statuses:
        return ApiError(409, "already_refunded", "A ticket in this request is already refunded")
    if "checked_in" in statuses:
        return ApiError(409, "ticket_checked_in", "A ticket in this request is checked in")
    return None


def refund_denial(scope: TeamScope, team_id: str | None) -> ApiError | None:
    """The ONE place a refund's scope is decided (Addendum A, contract T4/T5).

    The org owner, or a caller who LEADS the order's event now. A caller who does not cover
    the event gets the same 404 as an unknown order; one who covers it without leading it
    (staff in no team, a team member, a lead of an unassigned event) gets 403.
    """
    if not scope.covers(team_id):
        return not_found()
    if not scope.leads(team_id):
        return forbidden()
    return None


async def lock_event_of_order(conn: AsyncConnection, order_id: str, org_id: str) -> str | None:
    """Inside a transaction: the order's event FOR SHARE (blocks a concurrent event cancel until
    this commits); returns its team_id, read under the lock. 404 if the order is not an order
    for an event of this org."""
    cur = await conn.execute(_LOCK_EVENT_OF_ORDER, (order_id, org_id))
    row = await cur.fetchone()
    if row is None:
        raise not_found()
    return row[0]


# REF-01, decided by Arjun 2026-12-05 (final): `{"ticket_ids": []}` on a pending, cancelled or
# expired order is 409 invalid_order_state; on any other order it keeps its 400. Scoped to those
# inputs.
EMPTY_LIST_STATE_STATUSES = ("pending", "cancelled", "expired")


async def refuse_empty_refund(
    conn: AsyncConnection, *, order_id: str, conflict: ApiError | None, empty_list: ApiError
) -> ApiError:
    """Inside the same transaction and locks as `refund_tickets`, for `{"ticket_ids": []}`.

    Returns the refusal to raise; never writes. The order row is locked so its status cannot
    change under the decision. pending / cancelled / expired -> the 409s in their usual order
    (idempotency_conflict, then invalid_order_state); any other status -> `empty_list`, the
    400 the body check produced (as built).
    """
    cur = await conn.execute(_LOCK_ORDER, (order_id,))
    order_row = await cur.fetchone()
    if order_row is None:
        return not_found()
    if _order_status(order_row) not in EMPTY_LIST_STATE_STATUSES:
        return empty_list
    if conflict is not None:
        return conflict
    problem = _state_checks(order_row, [])
    assert problem is not None  # pending / cancelled / expired are never refundable
    return problem


async def refund_tickets(
    conn: AsyncConnection,
    *,
    org_id: str,
    order_id: str,
    ticket_ids: list[str],
    conflict: ApiError | None,
) -> dict[str, Any]:
    """Inside a transaction, after the caller's idempotency lock, membership check, the event
    lock (`lock_event_of_order`) and the scope check (`refund_denial`).

    Returns `{"refund": ..., "order": ...}`. Raises ApiError (404, 400, 409) before writing.
    """
    cur = await conn.execute(_LOCK_ORDER, (order_id,))
    order_row = await cur.fetchone()
    if order_row is None:
        raise not_found()

    # 400: every id must be a ticket of this order (order_id and ticket_type_id never change).
    cur = await conn.execute(_TICKETS_OF_ORDER, (ticket_ids, order_id))
    owned = await cur.fetchall()
    if len(owned) != len(ticket_ids):
        raise _invalid_tickets()

    # 409 idempotency_conflict comes first among the 409s (as for orders).
    if conflict is not None:
        raise conflict
    if _order_status(order_row) not in REFUNDABLE:
        raise _state_checks(order_row, [])  # type: ignore[misc]

    # Ticket types, then tickets, each in ascending id; decide from the locked rows.
    type_ids = sorted({tt for _id, tt in owned})
    await conn.execute(_LOCK_TICKET_TYPES, (type_ids,))
    cur = await conn.execute(_LOCK_TICKETS, (ticket_ids,))
    statuses = [status for _id, status in await cur.fetchall()]
    problem = _state_checks(order_row, statuses)
    if problem is not None:
        raise problem

    # Writes.
    cur = await conn.execute(_VOID, (ticket_ids, order_id))
    voided = await cur.fetchall()
    if len(voided) != len(ticket_ids):
        # Impossible under the ticket row locks; never write a partial refund.
        raise RuntimeError("refund void count mismatch")
    amount = sum(owed for _tt, owed, _seat, _tax in voided)
    tax_back = sum(tax for _tt, _owed, _seat, tax in voided)
    per_type = Counter(tt for tt, _owed, _seat, _tax in voided)
    seats_of: dict[str, list[str]] = defaultdict(list)
    for tt, _owed, seat_id, _tax in voided:
        if seat_id is not None:
            seats_of[tt].append(seat_id)
    for tt in sorted(per_type):
        await conn.execute(_UNSELL, (per_type[tt], tt))
    for tt in sorted(per_type):
        seat_ids = sorted(seats_of[tt]) or None
        if seat_ids:
            await free_seats(conn, seat_ids)
        await on_inventory_released(conn, tt, per_type[tt], seat_ids=seat_ids)

    cur = await conn.execute(_LEFT_IN_ORDER, (order_id,))
    (left,) = await cur.fetchone()
    new_status = "refunded" if left == 0 else "partially_refunded"
    cur = await conn.execute(_SET_ORDER_STATUS, (new_status, order_id))
    order_row = await cur.fetchone()

    await conn.execute(_INSERT_LEDGER, (str(uuid.uuid4()), org_id, order_id, amount, tax_back))
    cur = await conn.execute(
        _INSERT_REFUND, (str(uuid.uuid4()), org_id, order_id, amount, ticket_ids)
    )
    refund_row = await cur.fetchone()

    cur = await conn.execute(ITEMS_OF_ORDER, (order_id,))
    items = await cur.fetchall()
    payload = {"refund": refund_json(refund_row), "order": order_json(order_row, items)}
    await record_event(
        conn, org_id=org_id, event_type=ORDER_REFUNDED, data=payload,
        ticketing_event_id=order_row[2],  # ORDER_COLUMNS: id, user_id, event_id, ...
    )
    return payload
