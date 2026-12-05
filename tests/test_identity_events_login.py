"""POST /api/auth/login, POST /api/auth/logout and the per-email login rate limit.

Run against a running stack (never defaults to :8080):
    APP_BASE_URL=http://127.0.0.1:18085 GATEHOUSE_PSQL="docker compose -p gatehouse-b-dev \
        -f docker-compose.yml -f <override> exec -T db psql -U gatehouse -d gatehouse" \
        .venv/bin/python -m pytest -q tests/test_identity_events_login.py

Tests named `test_db_assisted_*` shift timestamps or install a temporary trigger through
GATEHOUSE_PSQL and skip when it is unset. Every test uses fresh addresses. Passwords and
tokens are compared as booleans, never printed.

Arjun's O1 rule: after TEN completed failed logins for one canonical email inside the rolling
60-second window, attempt ELEVEN is 429 `rate_limited` whether the password is right or wrong.
"""

from __future__ import annotations

import json
import os
import uuid
from http.client import HTTPConnection
from urllib.parse import urlsplit

import pytest

from tests.http_harness import Request
from tests.identity_events_support import (
    PASSWORD,
    assert_error,
    bearer,
    checked_id,
    checked_key,
    db_sql,  # noqa: F401  (fixture)
    register,
    send_many,
)

WRONG = "definitely the wrong password"
USER_KEYS = {"id", "email", "name", "created_at"}


def login(api, email: str, password: str):
    return api.send(Request("POST", "/api/auth/login", {"email": email, "password": password}))


def fresh_email() -> str:
    return f"ie.{uuid.uuid4().hex}@example.test"


def fail_times(api, email: str, n: int) -> None:
    for _ in range(n):
        assert_error(login(api, email, WRONG), 401, "unauthenticated")


def me_status(api, token: str) -> int:
    return api.send(Request("GET", "/api/me", headers=bearer(token))).status


def assert_rate_limited(reply) -> int:
    assert_error(reply, 429, "rate_limited")
    retry = reply.headers.get("Retry-After")
    assert retry is not None and retry.isdigit() and 1 <= int(retry) <= 60
    return int(retry)


@pytest.fixture
def user(local_api):
    return register(local_api)


# --- success and shape -------------------------------------------------------------------------


def test_login_returns_user_and_a_new_working_token(local_api, user):
    reply = login(local_api, user.email, PASSWORD)
    assert reply.status == 200
    body = reply.json()
    assert set(body) == {"user", "token"}
    assert set(body["user"]) == USER_KEYS
    assert body["user"]["id"] == user.id
    new_token_differs = body["token"] != user.token  # a bare boolean: a failure prints no token
    assert new_token_differs
    assert me_status(local_api, body["token"]) == 200
    assert me_status(local_api, user.token) == 200  # the registration session is untouched


def test_each_login_creates_a_separate_session(local_api, user):
    a = login(local_api, user.email, PASSWORD).json()["token"]
    b = login(local_api, user.email, PASSWORD).json()["token"]
    tokens_differ = a != b  # a bare boolean: a failure prints no token
    assert tokens_differ


@pytest.mark.parametrize("variant", ["upper", "mixed"])
def test_login_is_case_insensitive(local_api, user, variant):
    email = user.email.upper() if variant == "upper" else user.email[:3].upper() + user.email[3:]
    assert login(local_api, email, PASSWORD).status == 200


@pytest.mark.parametrize("registered,used", [
    ("ς{u}@example.test", "Σ{U}@EXAMPLE.TEST"),
    ("straße.{u}@example.test", "STRASSE.{U}@EXAMPLE.TEST"),
])
def test_login_uses_unicode_case_fold(local_api, registered, used):
    u = uuid.uuid4().hex
    email = registered.format(u=u)
    reply = local_api.send(Request("POST", "/api/auth/register",
                                   {"email": email, "password": PASSWORD, "name": "Fold"}))
    assert reply.status == 201
    assert login(local_api, used.format(U=u.upper()), PASSWORD).status == 200


def test_failures_count_across_spellings_of_one_address(local_api):
    u = uuid.uuid4().hex
    email = f"ς{u}@example.test"
    assert local_api.send(Request("POST", "/api/auth/register",
                                  {"email": email, "password": PASSWORD, "name": "Fold"})).status == 201
    fail_times(local_api, email, 5)
    fail_times(local_api, f"Σ{u.upper()}@EXAMPLE.TEST", 5)
    assert_rate_limited(login(local_api, f"σ{u}@example.test", PASSWORD))


# --- failures look identical -------------------------------------------------------------------


def test_wrong_password_and_unknown_email_are_identical(local_api, user):
    wrong = login(local_api, user.email, WRONG)
    unknown = login(local_api, fresh_email(), WRONG)
    assert wrong.status == unknown.status == 401
    assert wrong.body == unknown.body
    assert wrong.headers.get("WWW-Authenticate") == unknown.headers.get("WWW-Authenticate") == "Bearer"
    assert_error(wrong, 401, "unauthenticated")


@pytest.mark.parametrize("label,email,password", [
    ("malformed email", "not-an-email", PASSWORD),
    ("empty strings", "", ""),
    ("short password", None, "abcde"),
    ("2000-char password", None, "p" * 2000),
    ("255-char email", "a" * 243 + "@example.test", PASSWORD),
    ("NUL in email", "a\u0000b@example.test", PASSWORD),
])
def test_any_two_strings_are_401_not_400(local_api, user, label, email, password):
    reply = login(local_api, user.email if email is None else email, password)
    assert_error(reply, 401, "unauthenticated")


@pytest.mark.parametrize("payload", [
    {"email": "a@example.test"},
    {"password": PASSWORD},
    {"email": 5, "password": PASSWORD},
    {"email": "a@example.test", "password": None},
    {"email": "a@example.test", "password": PASSWORD, "extra": 1},
    [],
    "x",
])
def test_bad_bodies_are_400(local_api, payload):
    reply = local_api.send(Request("POST", "/api/auth/login", payload))
    assert_error(reply, 400, "validation_error")


@pytest.mark.parametrize("raw", [b"", b"{", b'{"email": "a", "password": NaN}',
                                 b'{"email": "\\ud800", "password": "x"}'])
def test_invalid_json_is_400(raw):
    origin = urlsplit(os.environ["APP_BASE_URL"])
    conn = HTTPConnection(origin.hostname, origin.port, timeout=10)
    try:
        conn.request("POST", "/api/auth/login", body=raw,
                     headers={"Content-Type": "application/json", "Content-Length": str(len(raw))})
        response = conn.getresponse()
        status, body = response.status, json.loads(response.read())
    finally:
        conn.close()
    assert status == 400 and body["error"]["code"] == "validation_error"


# --- logout --------------------------------------------------------------------------------------


def test_logout_revokes_only_the_presented_session(local_api, user):
    other = login(local_api, user.email, PASSWORD).json()["token"]
    reply = local_api.send(Request("POST", "/api/auth/logout", headers=user.auth))
    assert reply.status == 204
    assert reply.body == b""
    assert me_status(local_api, user.token) == 401
    assert me_status(local_api, other) == 200
    again = local_api.send(Request("POST", "/api/auth/logout", headers=user.auth))
    assert_error(again, 401, "unauthenticated")


def test_logout_ignores_any_body(local_api, user):
    reply = local_api.send(Request("POST", "/api/auth/logout", {"anything": [1, 2]}, user.auth))
    assert reply.status == 204
    assert me_status(local_api, user.token) == 401


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer garbage-token"},
                                     {"Authorization": "Basic abc"}])
def test_logout_without_valid_token_is_401(local_api, headers):
    assert_error(local_api.send(Request("POST", "/api/auth/logout", headers=headers)),
                 401, "unauthenticated")


def test_concurrent_logouts_of_one_session(local_api, user):
    replies = send_many(local_api, [Request("POST", "/api/auth/logout", headers=user.auth)] * 2)
    assert sorted(r.status for r in replies) in ([204, 401], [204, 204]) and \
        sorted(r.status for r in replies)[0] == 204
    assert me_status(local_api, user.token) == 401


# --- the rate limit (Arjun's O1), each case on its own fresh address ---------------------------


def test_ten_wrong_then_right_password_is_429(local_api, user):
    fail_times(local_api, user.email, 10)
    assert_rate_limited(login(local_api, user.email, PASSWORD))


def test_ten_wrong_then_wrong_again_is_429(local_api, user):
    fail_times(local_api, user.email, 10)
    assert_rate_limited(login(local_api, user.email, WRONG))
    assert_rate_limited(login(local_api, user.email, WRONG))


def test_nine_wrong_then_right_then_tenth_wrong_then_blocked(local_api, user):
    fail_times(local_api, user.email, 9)
    assert login(local_api, user.email, PASSWORD).status == 200  # a success clears nothing
    fail_times(local_api, user.email, 1)  # the tenth failure is still a 401
    assert_rate_limited(login(local_api, user.email, PASSWORD))


def test_other_address_unaffected(local_api, user):
    other = register(local_api)
    fail_times(local_api, user.email, 10)
    assert_rate_limited(login(local_api, user.email, PASSWORD))
    assert login(local_api, other.email, PASSWORD).status == 200
    assert_error(login(local_api, other.email, WRONG), 401, "unauthenticated")


def test_unregistered_address_is_limited_the_same_way(local_api):
    email = fresh_email()
    fail_times(local_api, email, 10)
    assert_rate_limited(login(local_api, email, WRONG))


def test_overlength_email_is_401_forever_never_429(local_api):
    email = "a" * 300 + "@example.test"
    for _ in range(12):
        assert_error(login(local_api, email, WRONG), 401, "unauthenticated")


def test_concurrent_correct_logins_all_succeed(local_api, user):
    replies = send_many(local_api, [Request("POST", "/api/auth/login",
                                            {"email": user.email, "password": PASSWORD})] * 40)
    assert [r.status for r in replies] == [200] * 40
    tokens = {r.json()["token"] for r in replies}
    assert len(tokens) == 40
    assert all(me_status(local_api, t) == 200 for t in list(tokens)[:10])


def test_concurrent_correct_logins_with_some_failures_recorded(local_api, user):
    fail_times(local_api, user.email, 6)
    replies = send_many(local_api, [Request("POST", "/api/auth/login",
                                            {"email": user.email, "password": PASSWORD})] * 30)
    assert [r.status for r in replies] == [200] * 30


def test_concurrent_wrong_logins_give_exactly_ten_401(local_api, user):
    replies = send_many(local_api, [Request("POST", "/api/auth/login",
                                            {"email": user.email, "password": WRONG})] * 30)
    statuses = [r.status for r in replies]
    assert statuses.count(401) == 10
    assert statuses.count(429) == 20
    assert_rate_limited(login(local_api, user.email, PASSWORD))


# --- database-assisted -------------------------------------------------------------------------


def _rows(db_sql, email: str) -> int:
    return int(db_sql(f"SELECT count(*) FROM login_attempts WHERE email_key = '{checked_key(email)}'"))


def _age_rows(db_sql, email: str, seconds: int, oldest_only: bool = False) -> None:
    key = checked_key(email)
    where = f"email_key = '{key}'"
    if oldest_only:
        where += (f" AND id = (SELECT id FROM login_attempts WHERE email_key = '{key}' "
                  "ORDER BY attempted_at, id LIMIT 1)")
    db_sql(f"UPDATE login_attempts SET attempted_at = attempted_at - interval '{int(seconds)} seconds' "
           f"WHERE {where}")


def test_db_assisted_refusals_are_not_recorded(local_api, user, db_sql):
    fail_times(local_api, user.email, 10)
    for password in (WRONG, PASSWORD, WRONG):
        assert_rate_limited(login(local_api, user.email, password))
    assert _rows(db_sql, user.email) == 10


def test_db_assisted_concurrent_wrong_logins_record_exactly_ten(local_api, user, db_sql):
    replies = send_many(local_api, [Request("POST", "/api/auth/login",
                                            {"email": user.email, "password": WRONG})] * 30)
    assert all(r.status in (401, 429) for r in replies)
    assert _rows(db_sql, user.email) == 10


def test_db_assisted_successes_record_nothing(local_api, user, db_sql):
    for _ in range(3):
        assert login(local_api, user.email, PASSWORD).status == 200
    assert _rows(db_sql, user.email) == 0


def _set_age(db_sql, email: str, seconds: int, oldest_only: bool = False) -> None:
    """Set rows to exactly `seconds` old by the database clock (independent of host speed)."""
    key = checked_key(email)
    where = f"email_key = '{key}'"
    if oldest_only:
        where += (f" AND id = (SELECT id FROM login_attempts WHERE email_key = '{key}' "
                  "ORDER BY attempted_at, id LIMIT 1)")
    db_sql(f"UPDATE login_attempts SET attempted_at = clock_timestamp() - interval '{int(seconds)} seconds' "
           f"WHERE {where}")


def test_db_assisted_recovery_when_one_failure_leaves_the_window(local_api, db_sql):
    right, wrong_case = register(local_api), register(local_api)
    for u in (right, wrong_case):
        fail_times(local_api, u.email, 10)
        assert_rate_limited(login(local_api, u.email, PASSWORD))
        _age_rows(db_sql, u.email, 61, oldest_only=True)  # nine remain inside the window
    assert login(local_api, right.email, PASSWORD).status == 200
    assert_error(login(local_api, wrong_case.email, WRONG), 401, "unauthenticated")  # tenth again
    assert_rate_limited(login(local_api, wrong_case.email, PASSWORD))


def test_db_assisted_window_edges(local_api, user, db_sql):
    fail_times(local_api, user.email, 10)
    _set_age(db_sql, user.email, 55)  # every row 55 s old: still inside
    retry = assert_rate_limited(login(local_api, user.email, PASSWORD))
    assert 1 <= retry <= 5  # the oldest leaves in (at most) 5 s, rounded up
    _set_age(db_sql, user.email, 61)  # every row 61 s old: outside
    assert login(local_api, user.email, PASSWORD).status == 200


def test_db_assisted_retry_after_follows_the_oldest_row(local_api, user, db_sql):
    fail_times(local_api, user.email, 10)
    _set_age(db_sql, user.email, 30, oldest_only=True)  # the others are younger
    retry = assert_rate_limited(login(local_api, user.email, PASSWORD))
    assert 29 <= retry <= 30  # 60 - 30 s, rounded up; minus at most the request's own latency


def test_db_assisted_expired_token_is_401(local_api, user, db_sql):
    token = login(local_api, user.email, PASSWORD).json()["token"]
    db_sql("UPDATE sessions SET expires_at = now() - interval '1 second' "
           f"WHERE user_id = '{checked_id(user.id)}'")
    assert me_status(local_api, token) == 401
    assert me_status(local_api, user.token) == 401
    assert login(local_api, user.email, PASSWORD).status == 200  # a fresh login works


def test_db_assisted_tokens_last_24_hours(local_api, user, db_sql):
    login(local_api, user.email, PASSWORD)
    hours = db_sql("SELECT round(extract(epoch FROM expires_at - created_at) / 3600) FROM sessions "
                   f"WHERE user_id = '{checked_id(user.id)}'").split()
    assert hours and set(hours) == {"24"}


def test_db_assisted_failed_session_insert_records_no_failure(local_api, user, db_sql):
    suffix = uuid.uuid4().hex[:12]
    uid = checked_id(user.id)
    db_sql(
        f"CREATE FUNCTION ie_fail_{suffix}() RETURNS trigger LANGUAGE plpgsql AS $f$ "
        f"BEGIN IF NEW.user_id = '{uid}' THEN RAISE EXCEPTION 'test trigger'; END IF; RETURN NEW; END $f$; "
        f"CREATE TRIGGER ie_fail_{suffix} BEFORE INSERT ON sessions FOR EACH ROW "
        f"EXECUTE FUNCTION ie_fail_{suffix}();"
    )
    try:
        reply = login(local_api, user.email, PASSWORD)
        assert reply.status is None or reply.status >= 500
    finally:
        db_sql(f"DROP TRIGGER ie_fail_{suffix} ON sessions; DROP FUNCTION ie_fail_{suffix}();")
    assert _rows(db_sql, user.email) == 0
    fail_times(local_api, user.email, 10)  # still ten failures needed
    assert_rate_limited(login(local_api, user.email, PASSWORD))


def test_db_assisted_verifier_failure_is_a_server_error_not_a_failed_login(local_api, user, db_sql):
    """Astra LOGIN-VERIFY: an invalid stored hash is a 500, records nothing, creates no session."""
    uid = checked_id(user.id)
    sessions_before = int(db_sql(f"SELECT count(*) FROM sessions WHERE user_id = '{uid}'"))
    db_sql(f"UPDATE users SET password_hash = 'not-a-valid-argon2-hash' WHERE id = '{uid}'")
    for password in (PASSWORD, WRONG):
        reply = login(local_api, user.email, password)
        assert_error(reply, 500, "internal_error")
    assert _rows(db_sql, user.email) == 0
    assert int(db_sql(f"SELECT count(*) FROM sessions WHERE user_id = '{uid}'")) == sessions_before


def test_db_assisted_success_rechecks_the_block_after_verifying(local_api, user, db_sql):
    """F3: a correct login that passed the precheck is still 429 if ten mismatches completed
    while it was verifying. Forced overlap, no timing: psql holds an ACCESS EXCLUSIVE lock on
    `users`, so the login's precheck reads the window (0 failures) and then waits on its user
    SELECT while holding the per-email lock. Once psql sees exactly that wait, it records ten
    failures (stamped by the database clock) and commits; the precheck then passes, the
    password verifies, and the success path must re-read the window and refuse. Success
    records nothing and creates no session."""
    import hashlib
    import time
    from concurrent.futures import ThreadPoolExecutor

    key = checked_key(user.email)
    uid = checked_id(user.id)
    lock = int.from_bytes(hashlib.sha256(b"gatehouse-login:" + key.encode()).digest()[:8], "big")
    classid, objid = lock >> 32, lock & 0xFFFFFFFF
    sessions_before = int(db_sql(f"SELECT count(*) FROM sessions WHERE user_id = '{uid}'"))
    holder = (
        "BEGIN; LOCK TABLE users IN ACCESS EXCLUSIVE MODE; "
        "DO $$ DECLARE deadline timestamptz := clock_timestamp() + interval '20 seconds'; BEGIN "
        "LOOP EXIT WHEN EXISTS (SELECT 1 FROM pg_locks w JOIN pg_locks a ON a.pid = w.pid "
        "WHERE w.relation = 'users'::regclass AND NOT w.granted AND a.locktype = 'advisory' "
        f"AND a.granted AND a.classid = {classid} AND a.objid = {objid}); "
        "IF clock_timestamp() > deadline THEN RAISE EXCEPTION 'f3 probe: the login never waited'; END IF; "
        "PERFORM pg_sleep(0.02); END LOOP; END $$; "
        f"INSERT INTO login_attempts (email_key, attempted_at) SELECT '{key}', clock_timestamp() "
        "FROM generate_series(1, 10); COMMIT;"
    )
    with ThreadPoolExecutor(1) as pool:
        held = pool.submit(db_sql, holder)
        deadline = time.monotonic() + 20
        while db_sql("SELECT count(*) FROM pg_locks WHERE relation = 'users'::regclass "
                     "AND mode = 'AccessExclusiveLock' AND granted") != "1":
            assert time.monotonic() < deadline and not held.done(), "the users lock was not taken"
            time.sleep(0.02)
        reply = login(local_api, user.email, PASSWORD)
        held.result()  # psql saw the login waiting, recorded ten failures and committed
    assert_rate_limited(reply)
    assert _rows(db_sql, user.email) == 10  # the refused success recorded nothing
    assert int(db_sql(f"SELECT count(*) FROM sessions WHERE user_id = '{uid}'")) == sessions_before


def test_oversized_passwords_never_block_the_account(local_api, user):
    """Security audit 11: a password over 1,024 characters is the same 401 but is not recorded,
    so twelve of them do not lock the account."""
    for _ in range(12):
        assert_error(login(local_api, user.email, "x" * 1025), 401, "unauthenticated")
    assert login(local_api, user.email, PASSWORD).status == 200
