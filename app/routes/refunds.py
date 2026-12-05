"""POST /api/orgs/{orgId}/orders/{orderId}/refunds (org owner, or a lead of the order's event).

Handler order (the spec's precedence 401, 404, 403, 400, 409). Unlike create-order, a replay
is never returned before authorization (Astra, REFUND-REPLAY): a demoted former owner
replaying their own old key gets 403, a removed one 404, and nothing is written.
1. authenticate (401);
2. read the Idempotency-Key header and the body, HOLDING any 400 until step 5;
3. in one read-only snapshot: the caller's CURRENT membership (non-member or unknown org
   404), the order must be an order for an event of this org (404), then the team scope
   (app.refunds.refund_denial, Addendum A): the caller must cover the event (else the same
   404) and be the org owner or lead it now (else 403);
4. (no replay outside the transaction: MON-REFUND-REPLAY-TOCTOU);
5. raise the held 400; malformed ticket ids are 400 (they cannot be tickets of the order).
   Exception (REF-01, Arjun 2026-12-05): a body that is exactly `{"ticket_ids": []}` with a
   valid key goes on to step 6, where under the locks a pending, cancelled or expired order
   gives 409 (idempotency_conflict, else invalid_order_state) and any other order the same 400;
6. ONE transaction (rerun if Postgres picks it as a deadlock victim, app/txretry.py):
   advisory lock on (caller, key), membership FOR SHARE, the order's event FOR SHARE with its
   team_id read under that lock, the scope re-checked (`load_scope` in this transaction),
   only then the record looked up (same fingerprint -> the stored response verbatim; else
   remember a conflict), then
   app.refunds.refund_tickets, then the idempotency record with the exact response text.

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
from app.http import StrictBody, read_json_dict, validate_json_object
from app.orgs import ANY_ROLE, not_found, require_member
from app.refunds import lock_event_of_order, refund_denial, refund_tickets, refuse_empty_refund
from app.teams import load_scope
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


_TEAM_OF_ORDER_EVENT = """
SELECT e.team_id FROM orders o JOIN events e ON e.id = o.event_id
WHERE o.id = %s AND e.org_id = %s
"""


async def _refund(
    conn, user, key: str, org_id: str, order_id: str, ticket_ids: list[str], fp: bytes,
    empty_list: ApiError | None = None,
) -> Response:
    async with conn.transaction():
        await idempotency.lock(conn, user["id"], key)
        # Role and scope re-checked under the membership and event locks, before any replay.
        role = await require_member(conn, org_id, user, ANY_ROLE, lock=True)
        team_id = await lock_event_of_order(conn, order_id, org_id)
        denial = refund_denial(await load_scope(conn, org_id, user["id"], role), team_id)
        if denial is not None:
            raise denial
        stored = await idempotency.lookup(conn, user["id"], key)
        conflict = None
        if stored is not None:
            if stored.fingerprint == fp:
                return stored.response()
            conflict = idempotency.conflict()
        if empty_list is not None:  # REF-01: always a refusal, nothing written or stored
            raise await refuse_empty_refund(
                conn, order_id=order_id, conflict=conflict, empty_list=empty_list
            )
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
    empty_list: ApiError | None = None  # REF-01: the 400 of exactly {"ticket_ids": []}
    try:
        key = idempotency.parse_key(request)
    except ApiError as exc:
        held_error = exc
    try:
        data = await read_json_dict(request)
        try:
            body = validate_json_object(data, RefundBody)
        except ApiError as exc:
            if data == {"ticket_ids": []} and held_error is None:
                empty_list = exc
            else:
                raise
    except ApiError as exc:
        held_error = held_error or exc

    fp = b""
    if empty_list is not None:
        fp = idempotency.fingerprint(
            {"op": "refund", "org_id": org_id, "order_id": order_id, "ticket_ids": []}
        )
    elif body is not None:
        fp = idempotency.fingerprint(
            {
                "op": "refund",
                "org_id": org_id,
                "order_id": order_id,
                "ticket_ids": sorted(body.ticket_ids),
            }
        )

    # 3. 404 (org membership, then the order), 404 (event not covered), 403 (neither owner nor
    #    lead of the event) -- all in one snapshot, all before any replay.
    async with pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            role = await require_member(conn, org_id, user, ANY_ROLE)
            if not is_well_formed_id(order_id):
                raise not_found()
            cur = await conn.execute(_TEAM_OF_ORDER_EVENT, (order_id, org_id))
            row = await cur.fetchone()
            if row is None:
                raise not_found()
            denial = refund_denial(await load_scope(conn, org_id, user["id"], role), row[0])
    if denial is not None:
        raise denial

    # 4. No replay here: a stored response is returned ONLY inside the transaction (step 6),
    #    after the membership, event and scope re-checks under their locks
    #    (MON-REFUND-REPLAY-TOCTOU). A held 400 therefore wins over a replay.

    # 5. The held 400.
    if held_error is not None:
        raise held_error
    assert key is not None
    if empty_list is not None:
        return await with_deadlock_retry(
            pool, lambda conn: _refund(conn, user, key, org_id, order_id, [], fp, empty_list)
        )
    assert body is not None
    if any(not is_well_formed_id(t) for t in body.ticket_ids):
        raise ApiError(400, "validation_error", "Every ticket must belong to this order")

    return await with_deadlock_retry(
        pool,
        lambda conn: _refund(conn, user, key, org_id, order_id, list(body.ticket_ids), fp),
    )
