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


def require_allow_listed_receiver(api) -> None:
    """Skip unless the stack under test exempts ALLOWED_HOST (WEBHOOK_ALLOWED_HOSTS)."""
    owner = register(api)
    org_id = create_org(api, owner)
    reply = api.send(Request("POST", f"/api/orgs/{org_id}/webhooks",
                             {"url": f"http://{ALLOWED_HOST}:9/probe", "events": ["order.paid"]}, owner.auth))
    if reply.status == 400:
        pytest.skip(f"start the stack under test with WEBHOOK_ALLOWED_HOSTS including {ALLOWED_HOST}")
    assert reply.status == 201


def api_logs() -> str:
    result = subprocess.run([*compose_prefix(), "logs", "--no-color", "api"], cwd=REPO_ROOT,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, "compose logs failed"
    return result.stdout + result.stderr


# --- a webhook receiver on the host ------------------------------------------------------

import threading  # noqa: E402
import time  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402


@dataclass
class Received:
    path: str
    headers: dict = field(repr=False)
    body: bytes = field(repr=False)
    at: float = 0.0


class Receiver:
    """A threaded HTTP server that records every request and answers per a plan.

    `plan(path, n)` returns (status, delay_seconds, extra_headers) for the n-th request
    (1-based) to that path; the default answers 200 at once.
    """

    def __init__(self, host: str = "127.0.0.1") -> None:
        self.requests: list[Received] = []
        self.lock = threading.Lock()
        self.plan = lambda path, n: (200, 0.0, {})
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                with receiver.lock:
                    receiver.requests.append(Received(self.path, dict(self.headers.items()), body, time.monotonic()))
                    n = sum(1 for r in receiver.requests if r.path == self.path)
                status, delay, extra = receiver.plan(self.path, n)
                if delay:
                    time.sleep(delay)
                try:
                    self.send_response(status)
                    for k, v in extra.items():
                        self.send_header(k, v)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")
                except OSError:
                    pass

            def log_message(self, *args):  # keep test output clean
                pass

        self.server = ThreadingHTTPServer((host, 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def for_path(self, path: str) -> list[Received]:
        with self.lock:
            return [r for r in self.requests if r.path == path]

    def wait_for(self, path: str, count: int, timeout: float) -> list[Received]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            got = self.for_path(path)
            if len(got) >= count:
                return got
            time.sleep(0.05)
        return self.for_path(path)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


_RECORD_SCRIPT = '''
async def main():
    async with await psycopg.AsyncConnection.connect(CONNINFO) as conn:
        for item in PARAMS["events"]:
            async with conn.transaction():
                await record_event(conn, org_id=PARAMS["org_id"], event_type=item["type"], data=item["data"],
                                   ticketing_event_id=item.get("ticketing_event_id"))
    print(json.dumps({"ok": True}))
asyncio.run(main())
'''


def record_events(org_id: str, events: list[tuple]) -> None:
    """Call the real record_event inside the api container, one committed transaction each.

    Each item is (type, data) or (type, data, ticketing_event_id)."""
    items = [{"type": e[0], "data": e[1], "ticketing_event_id": e[2] if len(e) > 2 else None} for e in events]
    out = run_in_api(_RECORD_SCRIPT, {"org_id": org_id, "events": items})
    assert out == {"ok": True}


def compose(*args: str, timeout: float = 120) -> None:
    result = subprocess.run([*compose_prefix(), *args], cwd=REPO_ROOT, capture_output=True, text=True, timeout=timeout)
    assert result.returncode == 0, "compose command failed"
