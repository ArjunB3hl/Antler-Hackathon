"""Bounded reading of a `multipart/form-data` request with one `file` field.

Used by the cover upload and the attendee CSV import. The body is never buffered
without a limit:

- a declared `Content-Length` above the cap is refused before anything is read;
- the stream is counted while it is parsed (this also covers chunked uploads with
  no `Content-Length`), and parsing stops at the first byte over the cap;
- the `file` part itself is measured, so a file one byte over its limit is a 413
  even when the whole body still fits under the cap.

Before a 413 (or an early 400) the rest of the body is read and dropped
(`app.http.discard_body`), so clients that write the whole body before reading the
reply still receive the error instead of a reset.

Parsing uses Starlette's own `MultiPartParser` (which needs python-multipart), fed
from the counting stream above. `request.form()` is not used: it has no total size
limit. The uploaded filename and the part's Content-Type are never used or echoed.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator

from starlette.datastructures import Headers, UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect, Request

from app.errors import ApiError
from app.http import MAX_DRAIN_BYTES, discard_body

# python-multipart logs parse warnings that quote bytes of the request body
# ("Expected boundary character 119, got 114"). Request content never goes to logs:
# a malformed body is answered with a 400 and needs no log line.
logging.getLogger("python_multipart").setLevel(logging.CRITICAL)

FILE_FIELD = "file"
# Room for the multipart framing around the file: boundaries, part headers and a few
# small extra fields. A body larger than the file limit plus this is refused unread.
FRAMING_ALLOWANCE = 64 * 1024
# Any non-file field is small; this also bounds what the parser keeps in memory.
MAX_TEXT_PART_BYTES = 8 * 1024
MAX_FILES = 4
MAX_FIELDS = 16


class _BodyTooLarge(Exception):
    def __init__(self, received: int) -> None:
        super().__init__("body too large")
        self.received = received


def _invalid(message: str) -> ApiError:
    return ApiError(400, "validation_error", message)


def _too_large(limit: int) -> ApiError:
    return ApiError(413, "payload_too_large", f"The uploaded file exceeds {limit:,} bytes")


def _declared_length(request: Request) -> int | None:
    declared = request.headers.get("content-length")
    if declared is None:
        return None
    try:
        value = int(declared)
    except ValueError:
        return -1
    return value


async def drain_unread_body(request: Request) -> None:
    """Drop a body this handler will not read (it answers 401/404/400 first).

    Only bodies that can be drained in full are drained; past MAX_DRAIN_BYTES the
    client may see the connection close, as for any abusive size.
    """
    declared = _declared_length(request)
    if declared is not None and declared > MAX_DRAIN_BYTES:
        return
    await discard_body(request)


def _is_multipart_form(request: Request) -> bool:
    content_type = request.headers.get("content-type")
    if content_type is None:
        return False
    media_type, _, params = content_type.partition(";")
    if media_type.strip().lower() != "multipart/form-data":
        return False
    return "boundary=" in params.lower()


async def read_upload(request: Request, max_file_bytes: int) -> bytes:
    """Return the bytes of the single `file` part, or raise 400 / 413.

    400 validation_error: not multipart/form-data, malformed multipart, no `file`
    part, more than one `file` part, or `file` sent as a plain field (no filename).
    413 payload_too_large: the file is over `max_file_bytes`, or the whole body is
    over `max_file_bytes + FRAMING_ALLOWANCE`.
    An empty file is returned as b""; the caller decides whether that is valid.
    """
    if not _is_multipart_form(request):
        await drain_unread_body(request)
        raise _invalid("The body must be multipart/form-data with a file field")

    body_cap = max_file_bytes + FRAMING_ALLOWANCE
    declared = _declared_length(request)
    if declared is not None and declared < 0:
        raise _invalid("Content-Length is not a number")
    if declared is not None and declared > body_cap:
        await drain_unread_body(request)
        raise _too_large(max_file_bytes)

    received = 0

    async def counted() -> AsyncGenerator[bytes, None]:
        nonlocal received
        async for chunk in request.stream():
            received += len(chunk)
            if received > body_cap:
                raise _BodyTooLarge(received)
            yield chunk

    parser = MultiPartParser(
        Headers(raw=[(b"content-type", request.headers["content-type"].encode("latin-1"))]),
        counted(),
        max_files=MAX_FILES,
        max_fields=MAX_FIELDS,
        max_part_size=MAX_TEXT_PART_BYTES,
    )
    try:
        form = await parser.parse()
    except _BodyTooLarge as exc:
        _close_partial_files(parser)
        await discard_body(request, already_received=exc.received)
        raise _too_large(max_file_bytes) from None
    except MultiPartException:
        _close_partial_files(parser)
        await drain_unread_body(request)
        raise _invalid("The multipart body is malformed") from None
    except ClientDisconnect:
        _close_partial_files(parser)
        raise _invalid("Request body was not received in full") from None
    except BaseException:
        _close_partial_files(parser)
        raise

    try:
        values = form.getlist(FILE_FIELD)
        if len(values) != 1:
            raise _invalid("The body must contain exactly one file field")
        upload = values[0]
        if not isinstance(upload, UploadFile):
            raise _invalid("The file field must be a file upload")
        # UploadFile's async seek/read run in a thread once the part has spooled to disk,
        # so a large file is never read on the event loop. One byte past the limit is
        # enough to know the file is too large.
        await upload.seek(0)
        data = await upload.read(max_file_bytes + 1)
        if len(data) > max_file_bytes:
            raise _too_large(max_file_bytes)
        return data
    finally:
        await form.close()


def _close_partial_files(parser: MultiPartParser) -> None:
    """Close the temporary files of a parse that failed part-way. Starlette does this itself
    in current versions; closing twice is harmless, so this does not depend on that."""
    for file in getattr(parser, "_files_to_close_on_error", ()):
        file.close()
