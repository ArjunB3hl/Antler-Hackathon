"""Helpers for the door-area tests (covers, check-in, attendees, CSV).

SAFETY: these tests refuse to run unless APP_BASE_URL is set explicitly, so they can
never fall back to the default stack on port 8080. Database-assisted tests take the
full psql command from GATEHOUSE_PSQL (no default), for example
    docker compose -p gatehouse-c-dev -f docker-compose.yml -f <override> exec -T db psql -U gatehouse -d gatehouse
and skip with a clear reason when it is unset.

Tokens and ticket codes live in objects whose repr hides them, and assertions compare
them without printing, so a failing test cannot leak one.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import uuid
from dataclasses import dataclass, field
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from tests.http_harness import Request

if not os.environ.get("APP_BASE_URL"):
    pytest.skip(
        "door tests need APP_BASE_URL set explicitly (refusing the default port 8080)",
        allow_module_level=True,
    )

BASE_URL = os.environ["APP_BASE_URL"]
PASSWORD = "correct horse battery"
REPO_ROOT = Path(__file__).resolve().parents[1]
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
JPEG_SOI = b"\xff\xd8\xff"


def png_bytes(size: int = 256) -> bytes:
    """A payload that starts with the PNG signature, padded to `size` bytes."""
    return PNG_SIGNATURE + b"\x00" * (size - len(PNG_SIGNATURE))


def jpeg_bytes(size: int = 256) -> bytes:
    return JPEG_SOI + b"\xe0" + b"\x11" * (size - len(JPEG_SOI) - 1)


# --- users, orgs, events ----------------------------------------------------------------


@dataclass(frozen=True)
class User:
    id: str
    email: str = field(repr=False)
    token: str = field(repr=False)

    @property
    def auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}


def register(api, email: str | None = None, name: str = "Door Tester") -> User:
    email = email or f"door.{uuid.uuid4().hex}@example.test"
    reply = api.send(
        Request("POST", "/api/auth/register", {"email": email, "password": PASSWORD, "name": name})
    )
    assert reply.status == 201
    data = reply.json()
    return User(data["user"]["id"], email, data["token"])


def create_org(api, user: User) -> dict:
    slug = f"door-{uuid.uuid4().hex[:16]}"
    reply = api.send(Request("POST", "/api/orgs", {"name": "Door Org", "slug": slug}, user.auth))
    assert reply.status == 201
    return reply.json()["org"]


def create_event(api, user: User, org_id: str) -> dict:
    body = {
        "title": "Door Night",
        "description": "",
        "timezone": "America/Toronto",
        "starts_at_local": "2027-06-01T19:00",
        "ends_at_local": "2027-06-01T23:00",
    }
    reply = api.send(Request("POST", f"/api/orgs/{org_id}/events", body, user.auth))
    assert reply.status == 201
    return reply.json()["event"]


def add_ticket_type(api, user: User, org_id: str, event_id: str, **overrides) -> dict:
    body = {"name": "General admission", "price_cents": 2500, "quantity": 100}
    body.update(overrides)
    reply = api.send(
        Request("POST", f"/api/orgs/{org_id}/events/{event_id}/ticket-types", body, user.auth)
    )
    assert reply.status == 201
    return reply.json()["ticket_type"]


def publish(api, user: User, org_id: str, event_id: str) -> dict:
    reply = api.send(
        Request("POST", f"/api/orgs/{org_id}/events/{event_id}/publish", headers=user.auth)
    )
    assert reply.status == 200
    return reply.json()["event"]


def assert_error_body(status: int | None, body: bytes, want_status: int, want_code: str) -> None:
    assert status == want_status
    data = json.loads(body)
    assert set(data) == {"error"}
    assert set(data["error"]) == {"code", "message"}
    assert isinstance(data["error"]["message"], str)
    assert data["error"]["code"] == want_code


# --- raw HTTP (multipart, chunked) -------------------------------------------------------


@dataclass(frozen=True)
class RawReply:
    status: int | None
    body: bytes = field(repr=False)
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    error: str | None = None

    def json(self):
        return json.loads(self.body)


def multipart_body(
    parts: list[tuple[str, str | None, str | None, bytes]], boundary: str | None = None
) -> tuple[bytes, str]:
    """Encode (name, filename, content_type, data) parts; return (body, Content-Type header)."""
    boundary = boundary or f"door{uuid.uuid4().hex}"
    out = bytearray()
    for name, filename, content_type, data in parts:
        out += f"--{boundary}\r\n".encode()
        disposition = f'form-data; name="{name}"'
        if filename is not None:
            disposition += f'; filename="{filename}"'
        out += f"Content-Disposition: {disposition}\r\n".encode()
        if content_type is not None:
            out += f"Content-Type: {content_type}\r\n".encode()
        out += b"\r\n" + data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def file_part(data: bytes, filename: str = "cover.png", content_type: str = "image/png"):
    return ("file", filename, content_type, data)


def send_raw(
    method: str,
    path: str,
    body=None,
    headers: dict[str, str] | None = None,
    *,
    chunked: bool = False,
    timeout: float = 30.0,
) -> RawReply:
    """Send exact bytes (or an iterable of chunks with chunked=True); write everything, then read."""
    origin = urlsplit(BASE_URL)
    conn = HTTPConnection(origin.hostname, origin.port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers or {}, encode_chunked=chunked)
        response = conn.getresponse()
        data = response.read()
        return RawReply(response.status, data, {k.lower(): v for k, v in response.getheaders()})
    except OSError as exc:
        return RawReply(None, b"", {}, type(exc).__name__)
    finally:
        conn.close()


def send_multipart(path: str, parts, user: User | None = None, method: str = "POST",
                   boundary: str | None = None) -> RawReply:
    body, content_type = multipart_body(parts, boundary)
    headers = {"Content-Type": content_type, "Content-Length": str(len(body))}
    if user is not None:
        headers.update(user.auth)
    return send_raw(method, path, body, headers)


def get(path: str, user: User | None = None) -> RawReply:
    return send_raw("GET", path, headers=user.auth if user else {})


# --- database-assisted -------------------------------------------------------------------


def checked_id(value: str) -> str:
    assert UUID_RE.fullmatch(value)
    return value


@pytest.fixture
def db_sql():
    """Run one SQL statement through GATEHOUSE_PSQL. Only ids matching UUID_RE are interpolated."""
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


@pytest.fixture
def make_staff(db_sql):
    def make(org_id: str, user: User) -> None:
        db_sql(
            "INSERT INTO memberships (org_id, user_id, role) "
            f"VALUES ('{checked_id(org_id)}', '{checked_id(user.id)}', 'staff')"
        )

    return make


@pytest.fixture
def cancel_in_db(db_sql):
    """Mark an event cancelled directly (the cancel route belongs to the orders writer)."""

    def cancel(event_id: str) -> None:
        db_sql(f"UPDATE events SET status = 'cancelled' WHERE id = '{checked_id(event_id)}'")

    return cancel


# --- tickets ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Ticket:
    """An issued ticket. The repr shows only the id, never the code."""

    id: str
    code: str = field(repr=False)


def buy_free(api, user: User, event_id: str, ticket_type_id: str, quantity: int = 1) -> list[Ticket]:
    """Order a price-0 ticket type: the order is paid at once and returns its tickets."""
    reply = api.send(
        Request(
            "POST", f"/api/events/{event_id}/orders",
            {"items": [{"ticket_type_id": ticket_type_id, "quantity": quantity}]},
            {**user.auth, "Idempotency-Key": uuid.uuid4().hex},
        )
    )
    assert reply.status == 201
    return [Ticket(t["id"], t["code"]) for t in reply.json()["tickets"]]


def import_csv(org_id: str, event_id: str, data: bytes, user: User, filename: str = "a.csv") -> RawReply:
    return send_multipart(
        f"/api/orgs/{org_id}/events/{event_id}/attendees/import",
        [("file", filename, "text/csv", data)], user,
    )


def csv_bytes(rows: list[tuple[str, str, str]], header: str = "email,name,ticket_type",
              newline: str = "\n") -> bytes:
    lines = [header] + [",".join(r) for r in rows]
    return (newline.join(lines) + newline).encode("utf-8")
