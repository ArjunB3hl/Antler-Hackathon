"""Security audit 26: the fallback 500 written by ContainUnhandled carries the fixed security
headers too. No running stack; imports the app (load_settings runs only in the lifespan)."""

from __future__ import annotations

import asyncio
import json
import os

# app.main reads its settings at import time; nothing here connects to a database.
for _name, _value in (("DATABASE_HOST", "db"), ("DATABASE_PORT", "5432"), ("DATABASE_NAME", "gatehouse"),
                      ("DATABASE_USER", "gatehouse_app"),
                      ("DATABASE_PASSWORD_FILE", "/nonexistent/gatehouse-unit-test")):
    os.environ.setdefault(_name, _value)

import app.main as main  # noqa: E402


def _contain_unhandled():
    node = main.app
    while not isinstance(node, main.ContainUnhandled):
        node = node.app
    return node


def test_fallback_500_has_security_headers(monkeypatch):
    async def raising_app(scope, receive, send):
        raise RuntimeError("boom")

    monkeypatch.setattr(_contain_unhandled(), "app", raising_app)
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": "/api/events", "raw_path": b"/api/events",
             "root_path": "", "query_string": b"", "headers": [], "scheme": "http",
             "http_version": "1.1", "server": ("127.0.0.1", 8080), "client": ("127.0.0.1", 1)}
    asyncio.run(main.app(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    headers = {k.lower(): v for k, v in start["headers"]}
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    assert start["status"] == 500
    assert json.loads(body)["error"]["code"] == "internal_error"
    assert headers.get(b"cache-control") == b"no-store"
    assert headers.get(b"x-content-type-options") == b"nosniff"
