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

# Never fall back to the frozen candidate on port 8080 (tests/conftest.py does when unset).
if not os.environ.get("APP_BASE_URL", "").strip():
    pytest.skip("identity-events HTTP tests need APP_BASE_URL (they never default to :8080)",
                allow_module_level=True)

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


_KEY_RE = re.compile(r"[a-z0-9.@-]{3,254}")


def checked_key(email: str) -> str:
    """The email_key of a test address made of ASCII lowercase-safe characters only."""
    key = email.lower()
    assert _KEY_RE.fullmatch(key)
    return key


def send_many(api, requests: list[Request], timeout: float = 30.0):
    """Release all requests at once (barrier) and return replies in the same order."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from tests.http_harness import LocalAPI

    ready = Barrier(len(requests), timeout=timeout)
    base = os.environ["APP_BASE_URL"]

    def go(request: Request):
        client = LocalAPI(base, timeout=timeout)
        ready.wait()
        return client.send(request)

    with ThreadPoolExecutor(max_workers=len(requests)) as pool:
        return [f.result() for f in [pool.submit(go, r) for r in requests]]


def event_body(**overrides) -> dict:
    body = {
        "title": "Launch Night",
        "description": "Doors at 7",
        "timezone": "America/Toronto",
        "starts_at_local": "2027-06-01T19:00",
        "ends_at_local": "2027-06-01T23:00",
    }
    body.update(overrides)
    return body


def create_event(api, user: User, org_id: str, **overrides) -> dict:
    reply = api.send(Request("POST", f"/api/orgs/{org_id}/events", event_body(**overrides), user.auth))
    assert reply.status == 201
    return reply.json()["event"]


def add_ticket_type(api, user: User, org_id: str, event_id: str, **overrides) -> dict:
    body = {"name": "General admission", "price_cents": 2500, "quantity": 100}
    body.update(overrides)
    reply = api.send(Request("POST", f"/api/orgs/{org_id}/events/{event_id}/ticket-types", body, user.auth))
    assert reply.status == 201
    return reply.json()["ticket_type"]


def publish(api, user: User, org_id: str, event_id: str):
    return api.send(Request("POST", f"/api/orgs/{org_id}/events/{event_id}/publish", headers=user.auth))


def published_event(api, user: User, org_id: str, **overrides) -> dict:
    event = create_event(api, user, org_id, **overrides)
    add_ticket_type(api, user, org_id, event["id"])
    reply = publish(api, user, org_id, event["id"])
    assert reply.status == 200
    return reply.json()["event"]
