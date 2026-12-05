"""Helpers for the webhooks tests (tests/test_webhooks_*.py).

Database-assisted helpers reach the stack under test through the compose command in
GATEHOUSE_COMPOSE, for example
    GATEHOUSE_COMPOSE='docker compose -p gatehouse-d-dev -f docker-compose.yml -f /abs/override.yml'
There is no default: when it is unset those tests are skipped, so they can never write
into a stack other than the one under test (APP_BASE_URL). Every test module that talks to a
stack also imports the autouse fixture `require_own_stack`, which skips it when APP_BASE_URL is
unset (the harness would otherwise fall back to the frozen stack on port 8080).

`run_in_api` pipes a Python script into `python -` inside the api container, so tests
drive the real `app.webhooks.events.record_event` (there is deliberately no public route
that triggers events). Scripts print one JSON line; they never print secrets or codes.
"""

from __future__ import annotations

import json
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


@pytest.fixture(autouse=True)
def require_own_stack():
    """Refuse to run without APP_BASE_URL: the harness default is the frozen stack on port 8080.

    Import this fixture into every webhooks test module that talks to a stack.
    """
    if not os.environ.get("APP_BASE_URL", "").strip():
        pytest.skip("set APP_BASE_URL to the stack under test (never the default port 8080)")


def compose_prefix() -> list[str]:
    raw = os.environ.get("GATEHOUSE_COMPOSE", "").strip()
    if not raw:
        pytest.skip(
            "database-assisted: set GATEHOUSE_COMPOSE to the compose command of the stack under test"
        )
    return shlex.split(raw)


def checked_id(value: str) -> str:
    """Only ids this server could have issued are ever interpolated into SQL."""
    assert UUID_RE.fullmatch(value)
    return value


def psql(sql: str) -> str:
    result = subprocess.run(
        [*compose_prefix(), "exec", "-T", "db", "psql", "-U", "gatehouse", "-d", "gatehouse",
         "-v", "ON_ERROR_STOP=1", "-qAt", "-c", sql],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, "psql failed"
    return result.stdout.strip()


_SCRIPT_PRELUDE = '''
import asyncio, copy, json, sys
import psycopg
from app.config import load_settings
from app.db import conninfo_for
from app.webhooks.events import record_event
CONNINFO = conninfo_for(load_settings().database)
PARAMS = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}
'''


def run_in_api(script: str, params: dict | None = None) -> dict:
    """Run `script` (with the prelude above) inside the api container; return its JSON output."""
    result = subprocess.run(
        [*compose_prefix(), "exec", "-T", "api", "python", "-", json.dumps(params or {})],
        cwd=REPO_ROOT, input=_SCRIPT_PRELUDE + script, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, "script in the api container failed"
    return json.loads(result.stdout.strip().splitlines()[-1])


@dataclass(frozen=True)
class User:
    """A registered user. The repr shows only the id, never the token."""

    id: str
    email: str = field(repr=False)
    token: str = field(repr=False)

    @property
    def auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}


def register(api) -> User:
    email = f"wh.{uuid.uuid4().hex}@example.test"
    reply = api.send(Request("POST", "/api/auth/register",
                             {"email": email, "password": PASSWORD, "name": "Hook"}))
    assert reply.status == 201
    data = reply.json()
    return User(data["user"]["id"], email, data["token"])


def create_org(api, user: User) -> str:
    slug = f"wh-{uuid.uuid4().hex[:16]}"
    reply = api.send(Request("POST", "/api/orgs", {"name": "Hook Org", "slug": slug}, user.auth))
    assert reply.status == 201
    return reply.json()["org"]["id"]


def insert_webhook(org_id: str, event_types: list[str], *, url: str = "https://example.invalid/hook",
                   deleted: bool = False) -> str:
    """Insert a webhook row directly (for tests that must not depend on the create route)."""
    webhook_id = str(uuid.uuid4())
    for t in event_types:
        assert re.fullmatch(r"[a-z_.]+", t)
    assert re.fullmatch(r"[a-z0-9:/._-]+", url)
    types = "ARRAY[" + ",".join(f"'{t}'" for t in event_types) + "]::text[]"
    psql(
        "INSERT INTO webhooks (id, org_id, url, event_types, secret, deleted_at) VALUES "
        f"('{webhook_id}', '{checked_id(org_id)}', '{url}', {types}, "
        f"gen_random_uuid()::text, {'now()' if deleted else 'NULL'})"
    )
    return webhook_id


ALLOWED_HOST = os.environ.get("WEBHOOK_TEST_ALLOWED_HOST", "host.docker.internal")
WEBHOOK_KEYS = {"id", "org_id", "url", "events", "created_at"}
ATTEMPT_KEYS = {"id", "event_id", "event_type", "attempt", "status_code", "created_at"}


def assert_error(reply, status: int, code: str) -> None:
    assert reply.status == status
    body = reply.json()
    assert set(body) == {"error"} and set(body["error"]) == {"code", "message"}
    assert body["error"]["code"] == code


def add_member(org_id: str, user_id: str, role: str) -> None:
    assert role in ("owner", "staff")
    psql(f"INSERT INTO memberships (org_id, user_id, role) VALUES "
         f"('{checked_id(org_id)}', '{checked_id(user_id)}', '{role}')")


@dataclass(frozen=True)
class Hook:
    """A webhook created through the API. The repr hides the secret."""

    id: str
    url: str
    secret: str = field(repr=False)


def create_webhook(api, user: User, org_id: str, url: str, events: list[str]) -> Hook:
    reply = api.send(Request("POST", f"/api/orgs/{org_id}/webhooks", {"url": url, "events": events}, user.auth))
    assert reply.status == 201
    data = reply.json()
    return Hook(data["webhook"]["id"], data["webhook"]["url"], data["secret"])


def api_logs() -> str:
    result = subprocess.run([*compose_prefix(), "logs", "--no-color", "api"], cwd=REPO_ROOT,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, "compose logs failed"
    return result.stdout + result.stderr
