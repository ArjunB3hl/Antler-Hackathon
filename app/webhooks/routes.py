"""Webhook subscription routes (spec: "Webhooks"). Owner only: staff 403, non-member 404.

    POST   /api/orgs/{orgId}/webhooks                          -> 201 {webhook, secret}
    GET    /api/orgs/{orgId}/webhooks                          -> 200 paginated webhooks (no secrets)
    DELETE /api/orgs/{orgId}/webhooks/{webhookId}              -> 204
    GET    /api/orgs/{orgId}/webhooks/{webhookId}/deliveries   -> 200 paginated attempts

Handler order, top to bottom: authenticate (401), load the resource (404), check permission
(403), parse the body (400), detect state conflicts (409).

The secret is generated here, returned once in the 201 body, stored so that delivery can
sign with it, and never returned or logged again. No database connection is held while a
URL is being resolved.
"""

from __future__ import annotations

import secrets
import uuid
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from app.auth import authenticate
from app.errors import ApiError
from app.http import StrictBody, format_timestamp, read_json_object
from app.orgs import ANY_ROLE, OWNER, OWNER_ONLY, forbidden, not_found, require_member
from app.pagination import finish_page, read_page
from app.validation import is_well_formed_id
from app.webhooks.events import EVENT_TYPES
from app.webhooks.settings import webhook_settings
from app.webhooks.urlpolicy import Verdict, evaluate_for_registration


class CreateWebhookBody(StrictBody):
    url: str
    events: list[str]


# --- serializers (one per object) -------------------------------------------------------

_WEBHOOK_COLUMNS = "id, seq, org_id, url, event_types, created_at"
_W_ID, _W_SEQ, _W_ORG, _W_URL, _W_TYPES, _W_CREATED = range(6)


def webhook_json(row: Any) -> dict[str, Any]:
    """The only serializer for webhooks. It never includes the secret."""
    return {
        "id": row[_W_ID],
        "org_id": row[_W_ORG],
        "url": row[_W_URL],
        "events": list(row[_W_TYPES]),
        "created_at": format_timestamp(row[_W_CREATED]),
    }


_A_ID, _A_SEQ, _A_EVENT, _A_TYPE, _A_ATTEMPT, _A_STATUS, _A_CREATED = range(7)


def attempt_json(row: Any) -> dict[str, Any]:
    """The only serializer for delivery attempts."""
    return {
        "id": row[_A_ID],
        "event_id": row[_A_EVENT],
        "event_type": row[_A_TYPE],
        "attempt": row[_A_ATTEMPT],
        "status_code": row[_A_STATUS],
        "created_at": format_timestamp(row[_A_CREATED]),
    }


# --- validation ----------------------------------------------------------------------


def _invalid(message: str) -> ApiError:
    return ApiError(400, "validation_error", message)


def normalize_event_types(values: list[str]) -> list[str]:
    """A non-empty list of known types; duplicates collapsed, first occurrence order kept."""
    if not values:
        raise _invalid("events must be a non-empty list of event types")
    seen: list[str] = []
    for value in values:
        if value not in EVENT_TYPES:
            raise _invalid("events may contain only: " + ", ".join(EVENT_TYPES))
        if value not in seen:
            seen.append(value)
    return seen


# --- SQL -----------------------------------------------------------------------------

# First statement of a list transaction: the membership check and the rows share one snapshot.
_SNAPSHOT = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"

_INSERT_WEBHOOK = f"""
INSERT INTO webhooks (id, org_id, url, event_types, secret)
VALUES (%s, %s, %s, %s, %s)
RETURNING {_WEBHOOK_COLUMNS}
"""

_LIST_WEBHOOKS = f"""
SELECT {_WEBHOOK_COLUMNS} FROM webhooks
WHERE org_id = %s AND deleted_at IS NULL AND seq > %s
ORDER BY seq
LIMIT %s
"""

_LIVE_WEBHOOK = "SELECT id FROM webhooks WHERE id = %s AND org_id = %s AND deleted_at IS NULL"

_DELETE_WEBHOOK = """
UPDATE webhooks SET deleted_at = now()
WHERE id = %s AND org_id = %s AND deleted_at IS NULL
RETURNING id
"""

# Pending deliveries stop: they are closed as failed and their lease is cleared, so a send
# already in flight cannot record its outcome (it no longer holds the lease).
_STOP_DELIVERIES = """
UPDATE webhook_deliveries
SET status = 'failed', lease_until = NULL, updated_at = now()
WHERE webhook_id = %s AND status = 'pending'
"""

_LIST_ATTEMPTS = """
SELECT a.id, a.seq, d.event_id, e.type, a.attempt, a.status_code, a.created_at
FROM webhook_attempts a
JOIN webhook_deliveries d ON d.id = a.delivery_id
JOIN webhook_events e ON e.id = d.event_id
WHERE a.webhook_id = %s AND a.seq > %s
ORDER BY a.seq
LIMIT %s
"""


# --- handlers ------------------------------------------------------------------------


async def create_webhook(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    async with request.app.state.pool.connection() as conn:
        await require_member(conn, org_id, user, OWNER_ONLY)

    body = await read_json_object(request, CreateWebhookBody)
    event_types = normalize_event_types(body.events)
    # Resolves the host in a worker thread with a short timeout; no connection is held.
    # FORBIDDEN is a 400. PERMITTED and UNVERIFIED are accepted; neither is stored, and
    # delivery vets the URL afresh on every attempt.
    result = await evaluate_for_registration(body.url, webhook_settings().allowed_hosts)
    if result.verdict is Verdict.FORBIDDEN:
        raise _invalid(result.reason)

    secret = secrets.token_urlsafe(32)
    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            # Checked again, locked, because the role could change while the URL resolved.
            await require_member(conn, org_id, user, OWNER_ONLY, lock=True)
            cur = await conn.execute(
                _INSERT_WEBHOOK, (str(uuid.uuid4()), org_id, body.url, event_types, secret)
            )
            row = await cur.fetchone()
    return JSONResponse({"webhook": webhook_json(row), "secret": secret}, status_code=201)


async def list_webhooks(request: Request) -> JSONResponse:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    async with request.app.state.pool.connection() as conn:
        # One snapshot for the role check and the rows (finding EVENT-LIST-AUTH): a just-removed
        # or just-demoted owner cannot receive rows created after the change.
        async with conn.transaction():
            await conn.execute(_SNAPSHOT)
            await require_member(conn, org_id, user, OWNER_ONLY)
            scope = f"org-webhooks:{org_id}"
            page = read_page(request, scope)
            cur = await conn.execute(_LIST_WEBHOOKS, (org_id, page.after, page.limit + 1))
            rows = await cur.fetchall()
    return JSONResponse(
        finish_page(request, scope, page, rows, seq_of=lambda r: r[_W_SEQ], to_json=webhook_json)
    )


async def _load_live_webhook(
    conn: Any, request: Request, user: dict[str, Any], *, lock: bool = False
) -> str:
    """404 for an unknown, deleted or foreign webhook (and for non-members); then 403 for staff."""
    org_id = request.path_params["org_id"]
    webhook_id = request.path_params["webhook_id"]
    role = await require_member(conn, org_id, user, ANY_ROLE, lock=lock)
    if not is_well_formed_id(webhook_id):
        raise not_found()
    cur = await conn.execute(_LIVE_WEBHOOK, (webhook_id, org_id))
    if await cur.fetchone() is None:
        raise not_found()
    if role != OWNER:
        raise forbidden()
    return webhook_id


async def delete_webhook(request: Request) -> Response:
    user = await authenticate(request)
    org_id = request.path_params["org_id"]
    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            webhook_id = await _load_live_webhook(conn, request, user, lock=True)
            cur = await conn.execute(_DELETE_WEBHOOK, (webhook_id, org_id))
            if await cur.fetchone() is None:
                raise not_found()  # deleted by a concurrent request
            await conn.execute(_STOP_DELIVERIES, (webhook_id,))
    return Response(status_code=204)


async def list_attempts(request: Request) -> JSONResponse:
    user = await authenticate(request)
    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(_SNAPSHOT)  # one snapshot for the checks and the rows
            webhook_id = await _load_live_webhook(conn, request, user)
            scope = f"webhook-deliveries:{webhook_id}"
            page = read_page(request, scope)
            cur = await conn.execute(_LIST_ATTEMPTS, (webhook_id, page.after, page.limit + 1))
            rows = await cur.fetchall()
    return JSONResponse(
        finish_page(request, scope, page, rows, seq_of=lambda r: r[_A_SEQ], to_json=attempt_json)
    )


WEBHOOK_ROUTES = [
    Route("/orgs/{org_id}/webhooks", create_webhook, methods=["POST"]),
    Route("/orgs/{org_id}/webhooks", list_webhooks, methods=["GET"]),
    Route("/orgs/{org_id}/webhooks/{webhook_id}", delete_webhook, methods=["DELETE"]),
    Route("/orgs/{org_id}/webhooks/{webhook_id}/deliveries", list_attempts, methods=["GET"]),
]
