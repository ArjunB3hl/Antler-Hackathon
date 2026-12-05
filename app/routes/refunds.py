"""POST /api/orgs/{orgId}/orders/{orderId}/refunds (owner only).

Handler order (the spec's precedence 401, 404, 403, 400, 409). Unlike create-order, a replay
is never returned before authorization (Astra, REFUND-REPLAY): a demoted former owner
replaying their own old key gets 403, a removed one 404, and nothing is written.
1. authenticate (401);
2. read the Idempotency-Key header and the body, HOLDING any 400 until step 5;
3. the caller's CURRENT membership (non-member or unknown org 404), the order must be an
   order for an event of this org (404), then the role: staff 403;
4. replay: a stored record for (caller, key) with the same fingerprint is returned verbatim;
5. raise the held 400; malformed ticket ids are 400 (they cannot be tickets of the order);
6. ONE transaction (rerun if Postgres picks it as a deadlock victim, app/txretry.py):
   advisory lock on (caller, key), membership re-checked FOR SHARE (404/403), record
   re-checked (replay, or remember a conflict), then app.refunds.refund_tickets, then the
   idempotency record with the exact response text.

Idempotency keys share the per-user table and advisory lock of app.idempotency with orders:
a key is scoped per user across both routes. The fingerprint carries an operation tag, the
org, the order and the sorted ticket ids, so it never equals a create-order fingerprint
(same key reused for an order -> 409 `idempotency_conflict`), and ticket ids in any order
are the same request.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import AfterValidator
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app import idempotency
from app.auth import authenticate
from app.errors import ApiError
from app.http import StrictBody, read_json_object
from app.orgs import ANY_ROLE, OWNER, OWNER_ONLY, forbidden, not_found, require_member
from app.refunds import refund_tickets
from app.txretry import with_deadlock_retry
from app.validation import is_well_formed_id


def _ticket_ids(value: list[str]) -> list[str]:
    if not value:
        raise ValueError("must hold at least one ticket id")
    if len(set(value)) != len(value):
        raise ValueError("must not repeat a ticket id")
    return value


class RefundBody(StrictBody):
    ticket_ids: Annotated[list[str], AfterValidator(_ticket_ids)]


_ORDER_IN_ORG = """
SELECT 1 FROM orders o JOIN events e ON e.id = o.event_id
WHERE o.id = %s AND e.org_id = %s
"""


async def _refund(
    conn, user, key: str, org_id: str, order_id: str, ticket_ids: list[str], fp: bytes
) -> Response:
    async with conn.transaction():
        await idempotency.lock(conn, user["id"], key)
        await require_member(conn, org_id, user, OWNER_ONLY, lock=True)
        stored = await idempotency.lookup(conn, user["id"], key)
        conflict = None
        if stored is not None:
            if stored.fingerprint == fp:
                return stored.response()
            conflict = idempotency.conflict()
        payload = await refund_tickets(
            conn, org_id=org_id, order_id=order_id, ticket_ids=ticket_ids, conflict=conflict
        )
        text = JSONResponse(payload).body.decode("utf-8")
        await idempotency.store(conn, user["id"], key, fp, 201, text, order_id)
    return Response(text.encode("utf-8"), 201, media_type="application/json")


async def create_refund(request: Request) -> Response:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    order_id = request.path_params["order_id"]
    pool = request.app.state.pool

    # 2. Parse, holding any 400 until after the 404 and 403 checks.
    held_error: ApiError | None = None
    key = body = None
    try:
        key = idempotency.parse_key(request)
    except ApiError as exc:
        held_error = exc
    try:
        body = await read_json_object(request, RefundBody)
    except ApiError as exc:
        held_error = held_error or exc

    fp = b""
    if body is not None:
        fp = idempotency.fingerprint(
            {
                "op": "refund",
                "org_id": org_id,
                "order_id": order_id,
                "ticket_ids": sorted(body.ticket_ids),
            }
        )

    # 3. 404 (org membership, then the order), then 403 -- all before any replay.
    async with pool.connection() as conn:
        role = await require_member(conn, org_id, user, ANY_ROLE)
        if not is_well_formed_id(order_id):
            raise not_found()
        cur = await conn.execute(_ORDER_IN_ORG, (order_id, org_id))
        if await cur.fetchone() is None:
            raise not_found()
    if role != OWNER:
        raise forbidden()

    # 4. Replay (only for an authorized caller).
    if held_error is None:
        async with pool.connection() as conn:
            stored = await idempotency.lookup(conn, user["id"], key)
        if stored is not None and stored.fingerprint == fp:
            return stored.response()

    # 5. The held 400.
    if held_error is not None:
        raise held_error
    assert key is not None and body is not None
    if any(not is_well_formed_id(t) for t in body.ticket_ids):
        raise ApiError(400, "validation_error", "Every ticket must belong to this order")

    return await with_deadlock_retry(
        pool,
        lambda conn: _refund(conn, user, key, org_id, order_id, list(body.ticket_ids), fp),
    )
