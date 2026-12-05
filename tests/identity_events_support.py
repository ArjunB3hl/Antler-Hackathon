"""Helpers for the identity-events tests (tests/test_identity_events_*.py).

Tokens live in objects whose repr hides them, so a failing assert never prints one.

Database-assisted helpers run SQL through the command in GATEHOUSE_PSQL (no default), for
example:
    GATEHOUSE_PSQL="docker compose -p gatehouse-b-dev -f docker-compose.yml -f <override> \
        exec -T db psql -U gatehouse -d gatehouse"
When it is unset, those tests skip, so they can never write into a stack other than the
one under test. Only values matching UUID_RE (or fixed literals) are interpolated.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from tests.http_harness import Request

PASSWORD = "correct horse battery"
REPO_ROOT = Path(__file__).resolve().parents[1]
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ORG_KEYS = {"id", "name", "slug", "created_at", "role"}


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def assert_error(reply, status: int, code: str) -> None:
    assert reply.status == status
    body = reply.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message"}
    assert isinstance(body["error"]["message"], str)
    assert body["error"]["code"] == code


def unique_slug(prefix: str = "ie") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


@dataclass(frozen=True)
class User:
    """A registered user. The repr shows only the id, never the token or password."""

    id: str
    email: str = field(repr=False)
    token: str = field(repr=False)

    @property
    def auth(self) -> dict[str, str]:
        return bearer(self.token)


def register(api, name: str = "Ie") -> User:
    email = f"ie.{uuid.uuid4().hex}@example.test"
    reply = api.send(Request("POST", "/api/auth/register",
                             {"email": email, "password": PASSWORD, "name": name}))
    assert reply.status == 201
    data = reply.json()
    return User(data["user"]["id"], email, data["token"])


def create_org(api, user: User, slug: str | None = None, name: str = "Test Org") -> dict:
    reply = api.send(Request("POST", "/api/orgs", {"name": name, "slug": slug or unique_slug()},
                             user.auth))
    assert reply.status == 201
    return reply.json()["org"]


def walk(api, path: str, headers: dict[str, str], limit: int | None = None,
         max_pages: int = 1000, cursor: str | None = None) -> tuple[list[dict], int]:
    """Follow next_cursor to the end (from `cursor` if given). Returns (all items, page count)."""
    items: list[dict] = []
    pages = 0
    sep = "&" if "?" in path else "?"
    while True:
        query = []
        if limit is not None:
            query.append(f"limit={limit}")
        if cursor is not None:
            query.append(f"cursor={cursor}")
        url = path + (sep + "&".join(query) if query else "")
        reply = api.send(Request("GET", url, headers=headers))
        assert reply.status == 200
        body = reply.json()
        assert set(body) == {"items", "next_cursor"}
        items.extend(body["items"])
        pages += 1
        cursor = body["next_cursor"]
        if cursor is None:
            return items, pages
        assert pages < max_pages


def checked_id(value: str) -> str:
    assert UUID_RE.fullmatch(value)
    return value


@pytest.fixture
def db_sql():
    """Run SQL in the stack's database through GATEHOUSE_PSQL; skip when it is unset."""
    raw = os.environ.get("GATEHOUSE_PSQL", "").strip()
    if not raw:
        pytest.skip("database-assisted: set GATEHOUSE_PSQL to the psql command of the stack under test")
    prefix = shlex.split(raw)

    def run(sql: str) -> str:
        result = subprocess.run(
            [*prefix, "-v", "ON_ERROR_STOP=1", "-qAt", "-c", sql],
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, "psql failed"
        return result.stdout.strip()

    return run
