"""The producer API: record a webhook event inside the caller's own transaction.

    from app.webhooks.events import record_event
    await record_event(conn, org_id=org_id, event_type="order.paid", data={"order": order_json})

`record_event` runs on the producer's connection, inside the producer's transaction,
so the event and its deliveries exist exactly when the producer's change commits, and
not at all if it rolls back. It never does network I/O, never commits, takes no
explicit locks, logs nothing and fetches no rows (so it does not depend on the
caller's row factory).

It writes:
- ONE `webhook_events` row: the logical event, with the exact body every attempt
  sends, `{"id", "type", "created_at", "data"}`, serialized once;
- ONE `webhook_deliveries` row per webhook of that org that is live (not deleted) and
  subscribed to that type when the statement runs. Fan-out happens here, so "exactly
  one logical delivery per subscribed webhook" holds by construction: the
  UNIQUE (webhook_id, event_id) constraint and the single INSERT make a duplicate
  impossible, across concurrency and restarts alike.

Ticket codes are never sent: every key named `code`, at any depth, is removed from a
deep copy of `data`. The caller's dict is not changed.

Standard library only (no driver import), so the pure parts are unit-testable.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

ORDER_PAID = "order.paid"
ORDER_REFUNDED = "order.refunded"
TICKET_CHECKED_IN = "ticket.checked_in"
WAITLIST_PROMOTED = "waitlist.promoted"
EVENT_CANCELLED = "event.cancelled"
# Addendum B: data = {"ticket": <ticket>, "from_email": ..., "to_email": ...}. The ticket's
# code (the rotated one) is stripped here like every other `code` key.
TICKET_TRANSFERRED = "ticket.transferred"

# The spec's event types, in the order the spec lists them, then Addendum B's.
EVENT_TYPES: tuple[str, ...] = (
    ORDER_PAID,
    ORDER_REFUNDED,
    TICKET_CHECKED_IN,
    WAITLIST_PROMOTED,
    EVENT_CANCELLED,
    TICKET_TRANSFERRED,
)

# Keys removed from `data` wherever they occur.
_REDACTED_KEYS = frozenset({"code"})


def without_codes(value: Any) -> Any:
    """Return a deep copy of `value` with every dict key named `code` removed, at any depth."""
    if isinstance(value, dict):
        return {k: without_codes(v) for k, v in value.items() if k not in _REDACTED_KEYS}
    if isinstance(value, (list, tuple)):
        return [without_codes(item) for item in value]
    return value


def _timestamp(value: datetime) -> str:
    # Same format as app.http.format_timestamp: UTC, whole seconds, Z suffix.
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_event_body(event_id: str, event_type: str, created_at: datetime, data: dict) -> str:
    """The exact JSON text sent on every attempt. ASCII-only, compact, keys in spec order.

    Raises TypeError/ValueError for values JSON cannot represent (a programming error).
    """
    payload = {
        "id": event_id,
        "type": event_type,
        "created_at": _timestamp(created_at),
        "data": without_codes(data),
    }
    return json.dumps(payload, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


_PQTRANS_INTRANS = 2

_INSERT_EVENT = """
INSERT INTO webhook_events (id, org_id, type, body, created_at, ticketing_event_id)
VALUES (%s, %s, %s, %s, %s, %s)
"""

# Owner-created webhooks: every live one of the org subscribed to this type, as of this
# statement. A webhook deleted at the same moment may still get a row; the delivery worker
# skips deliveries whose webhook is deleted, so nothing is sent for it.
_OWNER_FAN_OUT = """
INSERT INTO webhook_deliveries (id, webhook_id, event_id)
SELECT gen_random_uuid()::text, w.id, %s
FROM webhooks w
WHERE w.org_id = %s
  AND w.deleted_at IS NULL
  AND w.created_as = 'owner'
  AND %s = ANY (w.event_types)
ON CONFLICT (webhook_id, event_id) DO NOTHING
"""

# The same insert, plus (in the same round trip) the creators of the org's live
# lead-created webhooks subscribed to this type. Usually none, and then nothing else runs.
_OWNER_FAN_OUT_AND_LEAD_CREATORS = f"""
WITH owner_deliveries AS ({_OWNER_FAN_OUT})
SELECT DISTINCT w.created_by
FROM webhooks w
WHERE w.org_id = %s
  AND w.deleted_at IS NULL
  AND w.created_as = 'lead'
  AND %s = ANY (w.event_types)
"""

# The ticketed event's team, only if the event belongs to this org (otherwise: no team).
_EVENT_TEAM = "SELECT team_id FROM events WHERE id = %s AND org_id = %s"

# Creators who are org owners now. An owner leads every event that has a team.
_CURRENT_OWNERS = """
SELECT user_id FROM memberships
WHERE org_id = %s AND role = 'owner' AND user_id = ANY (%s)
"""

# Lead-created webhooks of the chosen creators. Only these get deliveries, so a retry can
# never reach a webhook that was not chosen when the event fired.
_LEAD_FAN_OUT = """
INSERT INTO webhook_deliveries (id, webhook_id, event_id)
SELECT gen_random_uuid()::text, w.id, %s
FROM webhooks w
WHERE w.org_id = %s
  AND w.deleted_at IS NULL
  AND w.created_as = 'lead'
  AND w.created_by = ANY (%s)
  AND %s = ANY (w.event_types)
ON CONFLICT (webhook_id, event_id) DO NOTHING
"""


async def record_event(
    conn: Any,
    *,
    org_id: str,
    event_type: str,
    data: dict,
    ticketing_event_id: str | None = None,
) -> None:
    """Record one webhook event and its deliveries on `conn`, inside the caller's transaction.

    `ticketing_event_id` is the id of the Gatehouse event the order, ticket or waitlist entry
    belongs to (not the webhook notification's id). It is stored with the webhook event.

    Recipients are chosen here, once, and stored as delivery rows:
    - owner-created webhooks subscribed to the type: always;
    - a lead-created webhook: only if its creator leads the ticketed event now, i.e. is a
      lead of the event's team or an ancestor (app.teams.lead_user_ids), or is an org owner.
      An event with no team, an event of another org, or ticketing_event_id=None reaches no
      lead-created webhook (fail closed).

    Raises ValueError for an unknown `event_type`, a non-dict `data` or a non-string
    `ticketing_event_id` (programming errors), before any SQL runs.
    """
    if event_type not in EVENT_TYPES:
        raise ValueError("unknown webhook event type")
    if not isinstance(org_id, str) or not org_id:
        raise ValueError("org_id must be a non-empty string")
    if not isinstance(data, dict):
        raise ValueError("data must be a dict")
    if ticketing_event_id is not None and (not isinstance(ticketing_event_id, str) or not ticketing_event_id):
        raise ValueError("ticketing_event_id must be a non-empty string or None")

    # Refuse to run outside an open transaction: in autocommit mode the event would not
    # be tied to the producer's change, and an idle non-autocommit connection would be
    # rolled back when it returns to the pool. 2 is libpq's PQTRANS_INTRANS.
    info = getattr(conn, "info", None)
    if info is not None and int(info.transaction_status) != _PQTRANS_INTRANS:
        raise RuntimeError("record_event must run inside the producer's open transaction")

    event_id = str(uuid.uuid4())
    created_at = datetime.now(timezone.utc).replace(microsecond=0)
    body = build_event_body(event_id, event_type, created_at, data)

    await conn.execute(
        _INSERT_EVENT, (event_id, org_id, event_type, body, created_at, ticketing_event_id)
    )
    if ticketing_event_id is None:
        await conn.execute(_OWNER_FAN_OUT, (event_id, org_id, event_type))
        return

    cur = await conn.execute(
        _OWNER_FAN_OUT_AND_LEAD_CREATORS, (event_id, org_id, event_type, org_id, event_type)
    )
    creators = {row[0] for row in await cur.fetchall()}
    if not creators:
        return
    chosen = await _leading_creators(conn, org_id, ticketing_event_id, creators)
    if chosen:
        await conn.execute(_LEAD_FAN_OUT, (event_id, org_id, sorted(chosen), event_type))


async def _leading_creators(
    conn: Any, org_id: str, ticketing_event_id: str, creators: set[str]
) -> set[str]:
    """The creators who lead the ticketed event at this moment."""
    cur = await conn.execute(_EVENT_TEAM, (ticketing_event_id, org_id))
    row = await cur.fetchone()
    team_id = row[0] if row is not None else None
    if team_id is None:
        return set()  # nobody leads an event that has no team
    from app.teams import lead_user_ids  # imported here: this module stays driver-free

    chosen = creators & set(await lead_user_ids(conn, team_id))
    rest = sorted(creators - chosen)
    if rest:
        cur = await conn.execute(_CURRENT_OWNERS, (org_id, rest))
        chosen |= {r[0] for r in await cur.fetchall()}
    return chosen
