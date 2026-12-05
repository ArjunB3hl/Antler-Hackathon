"""Log-marker checks for the identity-events area, for what check_log_markers.py does not cover.

    APP_BASE_URL=http://127.0.0.1:18085 \\
    GATEHOUSE_COMPOSE="docker compose -p gatehouse-b-dev -f docker-compose.yml -f <port override>" \\
        python3 scripts/log_markers_identity.py

Cases:
  login-429        ten failed logins then two more (one with the right password) reach 429
  login-db-lost    the database connection of an in-flight login is lost: psql holds the
                   login's per-email advisory lock, the app's backend is seen waiting on it,
                   and exactly that one backend is terminated (pg_terminate_backend). No
                   service is stopped or restarted. This is a connection lost mid-request,
                   not a database that is down at connect time (that needs a stop; see
                   check_log_markers.py --db-outage).
  members          member add / role change / removal with markers in the email, the role,
                   unknown fields, broken JSON, path ids, the query string and the token
  list-params      ?org=, ?cursor= (raw and a well-formed forged cursor) and ?limit= markers
                   on the public event list and the org-scoped lists

Every marker is fresh and random; passwords are markers and tokens are the real ones the
server issued at runtime, and both are counted as well. Counts are read from the `api`
container log, the one-shot `migrate` service's container log (since hardening A3 the
migrator runs there, not in the api container) and the `db` container log. Only counts, statuses and fixed
labels are printed. Nothing is stopped or restarted. Exit 0: every count is 0 and every
case reached the path it targets; 1: a count > 0 or a case missed its path; 2: refused.
Standard library only.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parent.parent
FROZEN_PROJECTS = {"gatehouse", "gatehouse-s2"}
LOGIN_FAILURE_LIMIT = 10


def refuse(reason: str) -> None:
    print(f"REFUSED: {reason}")
    sys.exit(2)


class Stack:
    def __init__(self) -> None:
        base = os.environ.get("APP_BASE_URL", "")
        compose = os.environ.get("GATEHOUSE_COMPOSE", "")
        if not base or not compose:
            refuse("set APP_BASE_URL and GATEHOUSE_COMPOSE explicitly (there are no defaults)")
        origin = urlsplit(base)
        if origin.scheme != "http" or origin.hostname not in {"127.0.0.1", "localhost"} or not origin.port:
            refuse("APP_BASE_URL must be http://127.0.0.1:<port>")
        self.host, self.port = origin.hostname, origin.port
        self.compose_cmd = shlex.split(compose)
        if "-p" not in self.compose_cmd:
            refuse("GATEHOUSE_COMPOSE must name its project with -p")
        project = self.compose_cmd[self.compose_cmd.index("-p") + 1]
        if project in FROZEN_PROJECTS:
            refuse("that project is one of the frozen stacks")
        published = self.compose("port", "api", "8080").stdout.strip()
        if not published.endswith(f":{self.port}"):
            refuse("APP_BASE_URL's port is not the api port of that project")

    def compose(self, *args: str, **kw) -> subprocess.CompletedProcess:
        return subprocess.run([*self.compose_cmd, *args], cwd=REPO, capture_output=True,
                              text=True, **kw)

    def psql_cmd(self, sql: str) -> list[str]:
        return [*self.compose_cmd, "exec", "-T", "db", "psql", "-U", "gatehouse", "-d", "gatehouse",
                "-v", "ON_ERROR_STOP=1", "-qAt", "-c", sql]

    def sql(self, sql: str) -> str:
        result = subprocess.run(self.psql_cmd(sql), cwd=REPO, capture_output=True, text=True,
                                timeout=60)
        if result.returncode != 0:
            raise RuntimeError("psql failed")
        return result.stdout.strip()

    def send(self, method: str, target: str, body=None, token: str | None = None,
             timeout: float = 30.0) -> tuple[int | str, bytes]:
        headers = {}
        if body is not None:
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            conn.request(method, target, body=body, headers=headers)
            response = conn.getresponse()
            return response.status, response.read()
        except OSError as exc:
            return type(exc).__name__, b""
        finally:
            conn.close()

    def logs(self, service: str) -> str:
        return self.compose("logs", "--no-color", service).stdout


class Run:
    def __init__(self, stack: Stack) -> None:
        self.stack = stack
        self.needles: dict[str, list[str]] = {}
        self.missed: dict[str, list[str]] = {}

    def marker(self, case: str) -> str:
        value = "mk" + secrets.token_hex(12)
        self.needles.setdefault(case, []).append(value)
        return value

    def secret(self, case: str, value: str) -> str:
        """Count a runtime secret (a token the server issued) like a marker."""
        self.needles.setdefault(case, []).append(value)
        return value

    def expect(self, case: str, label: str, got, want) -> None:
        wanted = want if isinstance(want, (set, tuple, list)) else {want}
        if got not in wanted:
            self.missed.setdefault(case, []).append(f"{label}={got}")

    def register(self, case: str) -> tuple[str, str, str, str]:
        """Return (user id, email, password, token); password and token are counted."""
        email = f"{self.marker(case)}@example.test"
        password = self.marker(case)
        status, body = self.stack.send("POST", "/api/auth/register",
                                       {"email": email, "password": password, "name": "Log Check"})
        if status != 201:
            raise RuntimeError(f"register answered {status}")
        data = json.loads(body)
        return data["user"]["id"], email, password, self.secret(case, data["token"])


# --- cases --------------------------------------------------------------------------------


def login_429(run: Run) -> None:
    case = "login-429"
    _, email, password, _ = run.register(case)
    for i in range(LOGIN_FAILURE_LIMIT):
        status, _ = run.stack.send("POST", "/api/auth/login",
                                   {"email": email, "password": run.marker(case)})
        run.expect(case, f"failure{i + 1}", status, 401)
    status, _ = run.stack.send("POST", "/api/auth/login", {"email": email, "password": run.marker(case)})
    run.expect(case, "wrong-while-blocked", status, 429)
    status, _ = run.stack.send("POST", "/api/auth/login", {"email": email, "password": password})
    run.expect(case, "right-while-blocked", status, 429)
    status, _ = run.stack.send("POST", "/api/auth/login",
                               {"email": email.upper(), "password": password, run.marker(case): password})
    run.expect(case, "unknown-field-while-blocked", status, (400, 429))


def _lock_id(email: str) -> int:
    # Mirrors app.routes.auth._lock_id for an ASCII lower-case email (its email_key is itself).
    digest = hashlib.sha256(b"gatehouse-login:" + email.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def login_db_lost(run: Run) -> None:
    case = "login-db-lost"
    stack = run.stack
    _, email, password, _ = run.register(case)
    tag = uuid.uuid4().hex  # not a marker: it appears in the holder's own statement text
    holder = subprocess.Popen(
        stack.psql_cmd(f"BEGIN; SELECT pg_advisory_xact_lock({_lock_id(email)}); "
                       f"SELECT pg_sleep(60) /* holder {tag} */; COMMIT;"),
        cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    result: dict[str, int | str] = {}
    try:
        holder_pid = _wait(stack, f"SELECT pid FROM pg_stat_activity WHERE query LIKE '%holder {tag}%' "
                                  "AND state = 'active' AND pid <> pg_backend_pid()", str.isdigit)
        if holder_pid is None:
            run.expect(case, "holder", "not-started", "started")
            return
        login = threading.Thread(target=lambda: result.update(status=stack.send(
            "POST", f"/api/auth/login?{run.marker(case)}=1",
            {"email": email, "password": password}, timeout=60)[0]))
        login.start()
        waiter = _wait(stack, f"SELECT pid FROM pg_stat_activity WHERE {int(holder_pid)} = "
                              "ANY(pg_blocking_pids(pid)) LIMIT 1", str.isdigit)
        if waiter is None:
            run.expect(case, "login-waiting", "not-seen", "seen")
        else:
            stack.sql(f"SELECT pg_terminate_backend({int(waiter)})")
        login.join(timeout=90)
    finally:
        stack.sql(f"SELECT pg_cancel_backend(pid) FROM pg_stat_activity "
                  f"WHERE query LIKE '%holder {tag}%' AND pid <> pg_backend_pid()")
        holder.wait(timeout=60)
    run.expect(case, "login-with-lost-connection", result.get("status"), (500, 503))
    # The worker keeps serving afterwards.
    status, _ = stack.send("POST", "/api/auth/login", {"email": email, "password": run.marker(case)})
    run.expect(case, "next-login", status, 401)


def _wait(stack: Stack, sql: str, ok, seconds: float = 30) -> str | None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = stack.sql(sql)
        if ok(value):
            return value
        time.sleep(0.2)
    return None


def members(run: Run) -> None:
    case = "members"
    s = run.stack
    _, _, _, owner = run.register(case)
    target_id, target_email, _, target_token = run.register(case)
    status, body = s.send("POST", "/api/orgs", {"name": "Log Check", "slug": f"lc-{uuid.uuid4().hex[:16]}"},
                          token=owner)
    if status != 201:
        raise RuntimeError(f"create org answered {status}")
    org = json.loads(body)["org"]["id"]
    base = f"/api/orgs/{org}/members"
    m = lambda: run.marker(case)  # noqa: E731

    checks = [
        ("add-unknown-email", "POST", base, {"email": f"{m()}@example.test", "role": "staff"}, owner, 404),
        ("add-marker-role", "POST", base, {"email": target_email, "role": m()}, owner, 400),
        ("add-unknown-field", "POST", base, {"email": target_email, "role": "staff", m(): m()}, owner, 400),
        ("add-broken-json", "POST", base, b'{"email":"' + m().encode() + b'","role":', owner, 400),
        ("add-overlong-email", "POST", base, {"email": m() * 12 + "@example.test", "role": "staff"}, owner, 404),
        ("add-marker-org", "POST", f"/api/orgs/{m()}/members", {"email": target_email, "role": "staff"},
         owner, 404),
        ("add-marker-query", "POST", f"{base}?{m()}={m()}", {"email": target_email, "role": "staff"}, owner, 201),
        ("add-marker-token", "POST", base, {"email": target_email, "role": "staff"}, m(), 401),
        ("patch-marker-role", "PATCH", f"{base}/{target_id}", {"role": m()}, owner, 400),
        ("patch-unknown-field", "PATCH", f"{base}/{target_id}", {"role": "staff", m(): m()}, owner, 400),
        ("patch-marker-user", "PATCH", f"{base}/{m()}", {"role": "staff"}, owner, 404),
        ("patch-by-staff", "PATCH", f"{base}/{target_id}", {"role": m()}, target_token, (400, 403)),
        ("delete-marker-user", "DELETE", f"{base}/{m()}", None, owner, 404),
        ("delete-marker-token", "DELETE", f"{base}/{target_id}", None, m(), 401),
        ("delete-marker-query", "DELETE", f"{base}/{target_id}?{m()}={m()}", None, owner, 204),
    ]
    for label, method, target, body, token, want in checks:
        status, _ = s.send(method, target, body, token=token)
        run.expect(case, label, status, want)


def list_params(run: Run) -> None:
    case = "list-params"
    s = run.stack
    _, _, _, owner = run.register(case)
    status, body = s.send("POST", "/api/orgs", {"name": "Log Check", "slug": f"lc-{uuid.uuid4().hex[:16]}"},
                          token=owner)
    if status != 201:
        raise RuntimeError(f"create org answered {status}")
    org = json.loads(body)["org"]["id"]

    def forged() -> str:
        # Right length and alphabet for a cursor, so it reaches the signature check.
        return (run.marker(case) + run.marker(case))[:44]

    m = lambda: run.marker(case)  # noqa: E731
    checks = [
        ("public-org", f"/api/events?org={m()}", None, 200),
        ("public-org-repeated", f"/api/events?org={m()}&org={m()}", None, 400),
        ("public-cursor", f"/api/events?cursor={m()}", None, 400),
        ("public-cursor-forged", f"/api/events?cursor={forged()}", None, 400),
        ("public-limit", f"/api/events?limit={m()}", None, 400),
        ("my-orgs-cursor", f"/api/orgs?cursor={forged()}", owner, 400),
        ("my-orgs-limit", f"/api/orgs?limit={m()}", owner, 400),
        ("org-events-cursor", f"/api/orgs/{org}/events?cursor={m()}", owner, 400),
        ("org-events-limit", f"/api/orgs/{org}/events?limit={m()}", owner, 400),
        ("members-cursor", f"/api/orgs/{org}/members?cursor={forged()}", owner, 400),
        ("members-limit", f"/api/orgs/{org}/members?limit={m()}&cursor={m()}", owner, 400),
        ("org-events-stranger-cursor", f"/api/orgs/{m()}/events?cursor={m()}", owner, 404),
    ]
    for label, target, token, want in checks:
        status, _ = s.send("GET", target, token=token)
        run.expect(case, label, status, want)


CASES = [("login-429", login_429), ("login-db-lost", login_db_lost), ("members", members),
         ("list-params", list_params)]


def count(text: str, needles: list[str]) -> int:
    return sum(text.count(n) + (text.count(n.upper()) if n.upper() != n else 0) for n in needles)


def main() -> int:
    stack = Stack()
    run = Run(stack)
    errors: dict[str, str] = {}
    for name, fn in CASES:
        try:
            fn(run)
        except Exception as exc:  # report the type only; messages may carry request data
            errors[name] = type(exc).__name__
    time.sleep(1.5)  # let every worker flush
    api, db = stack.logs("api") + stack.logs("migrate"), stack.logs("db")
    failed = False
    for name, _ in CASES:
        needles = run.needles.get(name, [])
        a, d = count(api, needles), count(db, needles)
        missed = run.missed.get(name, [])
        bad = a > 0 or d > 0 or bool(missed) or name in errors
        failed |= bad
        detail = f"{len(needles)} planted -> api={a} db={d}"
        if missed:
            detail += f"; missed path: {', '.join(missed)}"
        if name in errors:
            detail += f"; error: {errors[name]}"
        print(f"{'FAIL' if bad else 'PASS'}  {name}: {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
