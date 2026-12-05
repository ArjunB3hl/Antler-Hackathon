"""Slice 1B: registration and GET /api/me, against the running Compose stack.

Run with the stack up: .venv/bin/python -m pytest -q tests/test_identity.py
Every run uses fresh emails, so no database reset is needed. Secrets are never
printed, even when a test fails: comparisons that involve a password or token
are reduced to booleans before they reach an assert, fixtures that hold a token
hide it from their repr, and parametrized values are labels, not passwords.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.client import HTTPConnection
from urllib.parse import urlsplit

import pytest

from tests.http_harness import Request

PASSWORD = "correct horse battery"


def unique_email(prefix: str = "user") -> str:
    return f"{prefix}.{uuid.uuid4().hex}@example.test"


def register_body(**overrides) -> dict:
    body = {"email": unique_email(), "password": PASSWORD, "name": "Test User"}
    body.update(overrides)
    return body


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def assert_error(reply, status: int, code: str) -> None:
    assert reply.status == status
    body = reply.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message"}
    assert isinstance(body["error"]["message"], str)
    assert body["error"]["code"] == code


def send_raw(body: bytes, content_type: str | None = None, path: str = "/api/auth/register"):
    """POST exact bytes, for bodies the JSON-encoding harness cannot produce."""
    origin = urlsplit(os.environ.get("APP_BASE_URL", "http://127.0.0.1:8080"))
    conn = HTTPConnection(origin.hostname, origin.port, timeout=10)
    headers = {"Content-Length": str(len(body))}
    if content_type is not None:
        headers["Content-Type"] = content_type
    try:
        conn.request("POST", path, body=body, headers=headers)
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


def assert_raw_error(result, status: int, code: str) -> None:
    got_status, body = result
    assert got_status == status
    assert set(body) == {"error"} and set(body["error"]) == {"code", "message"}
    assert isinstance(body["error"]["message"], str)
    assert body["error"]["code"] == code


@dataclass(frozen=True)
class Registered:
    """A registered user. The repr hides everything, so a failing test cannot print the token."""

    body: dict = field(repr=False)
    data: dict = field(repr=False)


@pytest.fixture
def registered(local_api):
    """A freshly registered user: request body and response body."""
    body = register_body()
    reply = local_api.send(Request("POST", "/api/auth/register", body))
    assert reply.status == 201
    return Registered(body, reply.json())


# --- health -----------------------------------------------------------------


def test_health_is_ok(local_api):
    reply = local_api.send(Request("GET", "/api/health"))
    assert reply.status == 200
    assert reply.json() == {"status": "ok"}


# --- register ---------------------------------------------------------------


def test_register_returns_user_and_token(local_api):
    body = register_body()
    reply = local_api.send(Request("POST", "/api/auth/register", body))
    assert reply.status == 201
    data = reply.json()
    assert set(data) == {"user", "token"}
    assert set(data["user"]) == {"id", "email", "name", "created_at"}
    assert data["user"]["email"] == body["email"]
    assert data["user"]["name"] == body["name"]
    assert isinstance(data["user"]["id"], str) and data["user"]["id"]
    assert data["user"]["created_at"].endswith("Z")
    assert isinstance(data["token"], str) and data["token"]
    text = reply.body.decode("utf-8")
    leaks_password = PASSWORD in text
    leaks_hash = "argon2" in text
    assert not leaks_password
    assert not leaks_hash


def test_email_is_returned_exactly_as_typed(local_api):
    email = f"Mixed.Case.{uuid.uuid4().hex}@Example.com"
    reply = local_api.send(Request("POST", "/api/auth/register", register_body(email=email)))
    assert reply.status == 201
    assert reply.json()["user"]["email"] == email


def test_valid_json_with_text_plain_content_type_is_accepted():
    status, body = send_raw(json.dumps(register_body()).encode(), "text/plain")
    assert status == 201
    assert set(body) == {"user", "token"}


# --- /api/me ----------------------------------------------------------------


def test_me_returns_the_registered_user(local_api, registered):
    data = registered.data
    reply = local_api.send(Request("GET", "/api/me", headers=bearer(data["token"])))
    assert reply.status == 200
    me = reply.json()
    assert set(me) == {"user"}
    assert set(me["user"]) == {"id", "email", "name", "created_at"}
    for key in ("id", "email", "name"):
        assert me["user"][key] == data["user"][key]


def test_bearer_scheme_is_case_insensitive(local_api, registered):
    data = registered.data
    reply = local_api.send(Request("GET", "/api/me", headers={"Authorization": f"bearer {data['token']}"}))
    assert reply.status == 200
    assert reply.json()["user"]["id"] == data["user"]["id"]


@pytest.mark.parametrize(
    "case",
    ["no header", "scheme only", "basic", "no scheme", "extra part", "unknown token", "altered token"],
)
def test_me_rejects_bad_authorization(local_api, registered, case):
    token = registered.data["token"]
    altered = token[:-1] + ("A" if token[-1] != "A" else "B")
    headers = {
        "no header": {},
        "scheme only": {"Authorization": "Bearer"},
        "basic": {"Authorization": "Basic xxx"},
        "no scheme": {"Authorization": token},
        "extra part": {"Authorization": f"Bearer {token} extra"},
        "unknown token": bearer(uuid.uuid4().hex + uuid.uuid4().hex),
        "altered token": bearer(altered),
    }[case]
    reply = local_api.send(Request("GET", "/api/me", headers=headers))
    assert_error(reply, 401, "unauthenticated")
    assert reply.headers.get("WWW-Authenticate") == "Bearer"


# --- duplicates -------------------------------------------------------------


@pytest.mark.parametrize("variant", ["same case", "different case"])
def test_duplicate_email_is_taken_and_original_token_still_works(local_api, registered, variant):
    body, data = registered.body, registered.data
    email = body["email"] if variant == "same case" else body["email"].upper()
    reply = local_api.send(Request("POST", "/api/auth/register", register_body(email=email)))
    assert_error(reply, 409, "email_taken")
    me = local_api.send(Request("GET", "/api/me", headers=bearer(data["token"])))
    assert me.status == 200
    assert me.json()["user"]["id"] == data["user"]["id"]


def test_validation_precedes_conflict(local_api, registered):
    body = registered.body
    reply = local_api.send(
        Request("POST", "/api/auth/register", register_body(email=body["email"], password="x" * 9))
    )
    assert_error(reply, 400, "validation_error")


def test_concurrent_registration_of_one_email_yields_one_account(local_api, send_together):
    email = unique_email("race")
    first = Request("POST", "/api/auth/register", register_body(email=email.lower()))
    second = Request("POST", "/api/auth/register", register_body(email=email.upper()))
    left, right = send_together(first, second)
    assert left.error is None and right.error is None
    assert sorted([left.status, right.status]) == [201, 409]
    loser = left if left.status == 409 else right
    assert_error(loser, 409, "email_taken")


# --- password length --------------------------------------------------------


@pytest.mark.parametrize("length", [10, 1024])
def test_password_length_bounds_are_accepted(local_api, length):
    reply = local_api.send(Request("POST", "/api/auth/register", register_body(password="p" * length)))
    assert reply.status == 201


@pytest.mark.parametrize("case", ["9 characters", "1025 characters", "5 emoji"])
def test_password_length_outside_bounds_is_rejected(local_api, case):
    password = {"9 characters": "p" * 9, "1025 characters": "p" * 1025, "5 emoji": "\U0001f600" * 5}[case]
    reply = local_api.send(Request("POST", "/api/auth/register", register_body(password=password)))
    assert_error(reply, 400, "validation_error")


# --- malformed bodies -------------------------------------------------------


@pytest.mark.parametrize("field", ["email", "password", "name"])
def test_missing_field_is_rejected(local_api, field):
    body = register_body()
    del body[field]
    reply = local_api.send(Request("POST", "/api/auth/register", body))
    assert_error(reply, 400, "validation_error")


@pytest.mark.parametrize(
    "override",
    [{"email": 123}, {"password": ["x"]}, {"name": None}],
    ids=["email int", "password list", "name null"],
)
def test_wrong_type_is_rejected(local_api, override):
    reply = local_api.send(Request("POST", "/api/auth/register", register_body(**override)))
    assert_error(reply, 400, "validation_error")


def test_unexpected_field_is_rejected_and_creates_nothing(local_api):
    body = register_body()
    reply = local_api.send(Request("POST", "/api/auth/register", {**body, "role": "admin"}))
    assert_error(reply, 400, "validation_error")
    retry = local_api.send(Request("POST", "/api/auth/register", body))
    assert retry.status == 201


@pytest.mark.parametrize("payload", [[], "x"], ids=["array", "string"])
def test_non_object_json_is_rejected(local_api, payload):
    reply = local_api.send(Request("POST", "/api/auth/register", payload))
    assert_error(reply, 400, "validation_error")


@pytest.mark.parametrize("raw", [b"", b'{"email":'], ids=["empty", "truncated"])
def test_empty_or_invalid_json_is_rejected(raw):
    assert_raw_error(send_raw(raw, "application/json"), 400, "validation_error")


@pytest.mark.parametrize(
    "override",
    [{"email": "not-an-email"}, {"email": " dave@example.test "}, {"name": "   "}],
    ids=["no at sign", "surrounding spaces", "blank name"],
)
def test_bad_email_or_name_is_rejected(local_api, override):
    reply = local_api.send(Request("POST", "/api/auth/register", register_body(**override)))
    assert_error(reply, 400, "validation_error")


@pytest.mark.parametrize("field", ["email", "password", "name"])
def test_unpaired_surrogate_is_rejected_not_500(field):
    raw = json.dumps(register_body()).replace(f'"{field}": "', f'"{field}": "\\ud800', 1)
    assert_raw_error(send_raw(raw.encode(), "application/json"), 400, "validation_error")


def test_body_over_one_mebibyte_is_413_and_server_stays_up(local_api):
    reply = local_api.send(Request("POST", "/api/auth/register", register_body(name="x" * 2_000_000)))
    assert_error(reply, 413, "payload_too_large")
    health = local_api.send(Request("GET", "/api/health"))
    assert health.status == 200


# --- routing ----------------------------------------------------------------


@pytest.mark.parametrize(
    "method,path",
    [("GET", "/api/nope"), ("POST", "/api/auth/register/"), ("GET", "/api"), ("GET", "/api/"), ("DELETE", "/api/me")],
)
def test_unknown_routes_are_404_envelopes(local_api, method, path):
    payload = register_body() if method == "POST" else None
    request = Request(method, path, payload) if payload else Request(method, path)
    reply = local_api.send(request)
    assert_error(reply, 404, "not_found")
    assert reply.headers.get("Location") is None


# --- oversized bodies with a write-everything-then-read client (finding T1) --


def post_with_urllib(body: bytes) -> tuple[int | None, bytes | None, str | None]:
    """POST like requests/urllib do: write the whole body, then read the reply.

    Returns (status, body, transport error name). A server that answers early and
    closes while the client is still writing shows up as a transport error here.
    """
    base = os.environ.get("APP_BASE_URL", "http://127.0.0.1:8080").rstrip("/")
    request = urllib.request.Request(
        base + "/api/auth/register",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read(), None
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), None
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return None, None, type(reason).__name__


def assert_413_envelope(result) -> None:
    status, body, transport_error = result
    assert transport_error is None
    assert status == 413
    data = json.loads(body)
    assert set(data) == {"error"} and set(data["error"]) == {"code", "message"}
    assert isinstance(data["error"]["message"], str)
    assert data["error"]["code"] == "payload_too_large"


def oversized_register_body(name_length: int) -> bytes:
    return json.dumps(register_body(name="N" * name_length)).encode()


@pytest.mark.parametrize("size_label,name_length", [("2 MiB", 2 * 1_048_576), ("8 MiB", 8 * 1_048_576)])
def test_oversized_body_is_413_for_clients_that_write_before_reading(local_api, size_label, name_length):
    body = oversized_register_body(name_length)

    sequential = [post_with_urllib(body) for _ in range(10)]
    with ThreadPoolExecutor(max_workers=5) as pool:
        concurrent = list(pool.map(lambda _: post_with_urllib(body), range(5)))

    outcomes = [(status, error) for status, _, error in sequential + concurrent]
    all_413 = all(outcome == (413, None) for outcome in outcomes)
    assert all_413, outcomes
    for result in sequential + concurrent:
        assert_413_envelope(result)

    health = local_api.send(Request("GET", "/api/health"))
    assert health.status == 200
    follow_up = local_api.send(Request("POST", "/api/auth/register", register_body()))
    assert follow_up.status == 201


# --- email comparison is a Unicode case fold (finding A1) --------------------


def foldable_unique() -> str:
    """Hex letters a-f, so upper-casing changes them and case folding restores them."""
    return uuid.uuid4().hex


@pytest.mark.parametrize(
    "first,second",
    [
        (lambda u: f"ς{u}@example.test", lambda u: f"Σ{u.upper()}@EXAMPLE.TEST"),
        (lambda u: f"Σ{u.upper()}@EXAMPLE.TEST", lambda u: f"ς{u}@example.test"),
        (lambda u: f"straße.{u}@example.test", lambda u: f"STRASSE.{u.upper()}@EXAMPLE.TEST"),
    ],
    ids=["final sigma then capital sigma", "capital sigma then final sigma", "sharp s then SS"],
)
def test_email_uniqueness_uses_unicode_case_fold(local_api, first, second):
    unique = foldable_unique()
    email = first(unique)
    reply = local_api.send(Request("POST", "/api/auth/register", register_body(email=email)))
    assert reply.status == 201
    assert reply.json()["user"]["email"] == email
    duplicate = local_api.send(Request("POST", "/api/auth/register", register_body(email=second(unique))))
    assert_error(duplicate, 409, "email_taken")


def test_concurrent_registration_of_case_folded_pair_yields_one_account(local_api, send_together):
    unique = foldable_unique()
    first = Request("POST", "/api/auth/register", register_body(email=f"ς{unique}@example.test"))
    second = Request("POST", "/api/auth/register", register_body(email=f"Σ{unique.upper()}@EXAMPLE.TEST"))
    left, right = send_together(first, second)
    assert left.error is None and right.error is None
    assert sorted([left.status, right.status]) == [201, 409]
    assert_error(left if left.status == 409 else right, 409, "email_taken")
