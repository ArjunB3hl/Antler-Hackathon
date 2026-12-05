"""Security audit 12: registering a taken email answers 409 email_taken without hashing.
No running stack: a fake pool reports the email as taken and the hash function must not run."""

from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace

for _name, _value in (("DATABASE_HOST", "db"), ("DATABASE_PORT", "5432"), ("DATABASE_NAME", "gatehouse"),
                      ("DATABASE_USER", "gatehouse_app"),
                      ("DATABASE_PASSWORD_FILE", "/nonexistent/gatehouse-unit-test")):
    os.environ.setdefault(_name, _value)

import pytest  # noqa: E402
from starlette.requests import Request  # noqa: E402

import app.routes.auth as auth  # noqa: E402
from app.errors import ApiError  # noqa: E402


class _Cursor:
    async def fetchone(self):
        return (1,)


class _Conn:
    def __init__(self):
        self.statements = []

    async def execute(self, sql, params=None):
        self.statements.append(sql)
        return _Cursor()


class _Pool:
    def __init__(self):
        self.conn = _Conn()

    def connection(self):
        pool = self

        class _Ctx:
            async def __aenter__(self):
                return pool.conn

            async def __aexit__(self, *exc):
                return False

        return _Ctx()


def test_taken_email_is_409_without_hashing(monkeypatch):
    async def must_not_hash(*args, **kwargs):
        raise AssertionError("hashed a password for a taken email")

    monkeypatch.setattr(auth, "hash_password", must_not_hash)
    pool = _Pool()
    body = json.dumps({"email": "taken@example.test", "password": "a long enough password",
                       "name": "Ie"}).encode()

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {"type": "http", "method": "POST", "path": "/api/auth/register", "query_string": b"",
             "headers": [(b"content-type", b"application/json")],
             "app": SimpleNamespace(state=SimpleNamespace(pool=pool, hash_limiter=None))}
    with pytest.raises(ApiError) as caught:
        asyncio.run(auth.register(Request(scope, receive)))
    assert (caught.value.status_code, caught.value.code) == (409, "email_taken")
    assert len(pool.conn.statements) == 1  # one read; no insert
