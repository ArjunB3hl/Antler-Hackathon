"""Unit tests for app/uploads.py read_upload (no server needed)."""

from __future__ import annotations

import asyncio

import pytest
from starlette.requests import Request

import app.routes  # noqa: F401  (load order the app uses)
from app.errors import ApiError
from app.uploads import read_upload

BOUNDARY = b"door-unit-boundary"


def _body(content: bytes) -> bytes:
    return (b"--" + BOUNDARY + b"\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.csv\"\r\n"
            b"Content-Type: text/csv\r\n\r\n" + content + b"\r\n--" + BOUNDARY + b"--\r\n")


def _request(chunks: list[bytes], *, disconnect: bool = False) -> Request:
    queue = [{"type": "http.request", "body": c, "more_body": True} for c in chunks]
    if disconnect:
        queue.append({"type": "http.disconnect"})
    else:
        queue.append({"type": "http.request", "body": b"", "more_body": False})

    async def receive():
        return queue.pop(0) if queue else {"type": "http.disconnect"}

    scope = {"type": "http", "method": "POST", "path": "/", "query_string": b"",
             "headers": [(b"content-type", b"multipart/form-data; boundary=" + BOUNDARY)]}
    return Request(scope, receive)


def test_read_upload_returns_the_file_and_refuses_one_byte_over():
    limit = 2 * 1024 * 1024  # over Starlette's in-memory spool size, so the file is on disk
    ok = b"x" * limit
    assert asyncio.run(read_upload(_request([_body(ok)]), limit)) == ok
    with pytest.raises(ApiError) as refused:
        asyncio.run(read_upload(_request([_body(ok + b"y")]), limit))
    assert (refused.value.status_code, refused.value.code) == (413, "payload_too_large")


def test_a_client_that_disconnects_mid_file_gets_the_same_400():
    half = _body(b"z" * (2 * 1024 * 1024))[: 1024 * 1024]
    with pytest.raises(ApiError) as refused:
        asyncio.run(read_upload(_request([half], disconnect=True), 4 * 1024 * 1024))
    assert (refused.value.status_code, refused.value.code) == (400, "validation_error")
