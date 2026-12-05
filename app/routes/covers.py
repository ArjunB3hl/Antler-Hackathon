"""Event cover images.

PUT /api/orgs/{orgId}/events/{eventId}/cover   owner, staff; multipart `file` -> 200 {cover_url}
GET /api/events/{eventId}/cover                 anyone; published events only -> image bytes

The image type is decided from the file's first bytes only (PNG signature or JPEG
SOI marker), never from the filename or the part's Content-Type, and the stored
type is the one served. The filename is never stored or echoed.

Upload order: authenticate (401), membership and event-in-org on a short-lived
connection (404; owner and staff may both upload, so no 403), read and check the
upload with no pooled connection held (400 / 413), then one transaction:
membership re-checked FOR SHARE, event row locked FOR NO KEY UPDATE, cancelled ->
409, upsert the cover and set events.has_cover. Concurrent uploads for one event
serialize on the event row; the last to commit is the cover.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.auth import authenticate
from app.errors import ApiError
from app.orgs import ANY_ROLE, not_found, require_member
from app.uploads import drain_unread_body, read_upload
from app.validation import is_well_formed_id

MAX_COVER_BYTES = 5_242_880
UPLOADERS = ANY_ROLE

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SOI = b"\xff\xd8\xff"

# Served with the image. nosniff and Cache-Control are set globally (app.main).
_COVER_HEADERS = {
    "Content-Disposition": "inline",
    "Content-Security-Policy": "default-src 'none'; sandbox",
}


def cover_url(event_id: str) -> str:
    return f"/api/events/{event_id}/cover"


def sniff_image_type(data: bytes) -> str | None:
    """`image/png` or `image/jpeg` from the leading bytes, otherwise None."""
    if data.startswith(_PNG_SIGNATURE):
        return "image/png"
    if data.startswith(_JPEG_SOI):
        return "image/jpeg"
    return None


_EVENT_IN_ORG = "SELECT 1 FROM events WHERE id = %s AND org_id = %s"
_LOCK_EVENT_STATUS = (
    "SELECT status FROM events WHERE id = %s AND org_id = %s FOR NO KEY UPDATE"
)
_UPSERT_COVER = """
INSERT INTO event_covers (event_id, content_type, data, byte_size, updated_at)
VALUES (%s, %s, %s, %s, clock_timestamp())
ON CONFLICT (event_id) DO UPDATE
SET content_type = EXCLUDED.content_type,
    data = EXCLUDED.data,
    byte_size = EXCLUDED.byte_size,
    updated_at = EXCLUDED.updated_at
"""
_MARK_HAS_COVER = "UPDATE events SET has_cover = true WHERE id = %s AND NOT has_cover"
_PUBLIC_COVER = """
SELECT c.content_type, c.data
FROM events e
JOIN event_covers c ON c.event_id = e.id
WHERE e.id = %s AND e.status = 'published'
"""


async def _check_access(request: Request, org_id: str, event_id: str) -> None:
    """401 / 404 before the body is read. The unread body is drained on failure."""
    try:
        user = await authenticate(request)
        async with request.app.state.pool.connection() as conn:
            await require_member(conn, org_id, user, UPLOADERS)
            if not is_well_formed_id(event_id):
                raise not_found()
            cur = await conn.execute(_EVENT_IN_ORG, (event_id, org_id))
            if await cur.fetchone() is None:
                raise not_found()
    except ApiError:
        await drain_unread_body(request)
        raise
    request.state.door_user = user


async def upload_cover(request: Request) -> JSONResponse:
    org_id = request.path_params["org_id"]
    event_id = request.path_params["event_id"]
    await _check_access(request, org_id, event_id)
    user = request.state.door_user

    data = await read_upload(request, MAX_COVER_BYTES)
    if not data:
        raise ApiError(400, "validation_error", "The uploaded file is empty")
    content_type = sniff_image_type(data)
    if content_type is None:
        raise ApiError(400, "unsupported_media_type", "Only PNG and JPEG images are accepted")

    async with request.app.state.pool.connection() as conn:
        async with conn.transaction():
            await require_member(conn, org_id, user, UPLOADERS, lock=True)
            cur = await conn.execute(_LOCK_EVENT_STATUS, (event_id, org_id))
            row = await cur.fetchone()
            if row is None:
                raise not_found()
            if row[0] == "cancelled":
                raise ApiError(409, "event_cancelled", "The event is cancelled")
            await conn.execute(_UPSERT_COVER, (event_id, content_type, data, len(data)))
            await conn.execute(_MARK_HAS_COVER, (event_id,))
    return JSONResponse({"cover_url": cover_url(event_id)})


async def public_cover(request: Request) -> Response:
    event_id = request.path_params["event_id"]
    if not is_well_formed_id(event_id):
        raise not_found()
    async with request.app.state.pool.connection() as conn:
        cur = await conn.execute(_PUBLIC_COVER, (event_id,))
        row = await cur.fetchone()
    if row is None:
        raise not_found()  # unknown, draft, cancelled and no-cover look the same
    content_type, data = row
    return Response(bytes(data), media_type=content_type, headers=_COVER_HEADERS)
