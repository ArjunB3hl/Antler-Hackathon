"""Check that secrets and attacker-controlled text never reach any service's logs (finding A2).

It runs ONLY against a disposable Compose project that you name explicitly; there is
no default project, compose file or URL, and it refuses the project name `gatehouse`
(the name in docker-compose.yml), so it can never touch the default stack:

    .venv/bin/python scripts/check_log_markers.py \\
        --project gatehouse-logcheck \\
        --compose-file docker-compose.yml --compose-file my-port.override.yml \\
        --base-url http://127.0.0.1:18081 \\
        [--db-outage] [--migrations]

The same values may come from LOGCHECK_PROJECT, LOGCHECK_COMPOSE_FILES (separated by
commas) and LOGCHECK_BASE_URL. Before sending anything it checks that the project's
`api` service publishes container port 8080 on the base URL's port.

--db-outage stops and restarts the project's `db` service (item 6).
--migrations RUNS `docker compose down -v` on the project, twice (item 7); the project
ends on a fresh, healthy volume.

Every marker is a fresh random string, placed where a secret or forged text would go.
Marker counts are reported separately for three sources: the `api` service's container
log, the `db` service's container log, and the migrator output (the boot-time `migrate`
service's container log plus the one-off `migrate` runs of item 7; since hardening A3 the
migrator runs in its own one-shot service, not in the api container). Only counts and fixed labels are printed, never a marker or log content.
Standard library only. Exit status 0 means every check passed.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parent.parent
FORBIDDEN_PROJECTS = {"gatehouse"}
UNMATCHED = "<unmatched>"
# What a sanitized psycopg / psycopg.pool record must look like after app.logging_setup.
FIXED_DRIVER_LINE = re.compile(
    r"\b(psycopg(?:\.[a-z_]+)*): database (?:pool|driver): [a-z][a-z ,'-]*(?: \([A-Za-z_][A-Za-z0-9_]*\))?$"
)


@dataclass
class Target:
    project: str
    files: list[str]
    host: str
    port: int


@dataclass
class Run:
    target: Target
    failures: list[str] = field(default_factory=list)
    markers: dict[str, list[str]] = field(default_factory=dict)  # item -> markers
    migrator_output: list[str] = field(default_factory=list)
    db_log_parts: list[str] = field(default_factory=list)
    api_log: str = ""

    # --- compose and HTTP -----------------------------------------------------------

    def compose(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        command = ["docker", "compose", "-p", self.target.project]
        for f in self.target.files:
            command += ["-f", f]
        return subprocess.run([*command, *args], cwd=REPO, capture_output=True, text=True, check=check)

    def send(self, method: str, target: str, body: bytes | None = None,
             headers: dict | None = None, timeout: float = 10):
        conn = http.client.HTTPConnection(self.target.host, self.target.port, timeout=timeout)
        try:
            conn.request(method, target, body=body, headers=headers or {})
            response = conn.getresponse()
            response.read()
            return response.status
        except OSError as exc:
            return type(exc).__name__
        finally:
            conn.close()

    def logs(self, service: str) -> str:
        time.sleep(1.0)  # let every worker flush
        return self.compose("logs", "--no-color", service).stdout

    def wait_healthy(self, seconds: float = 90) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.send("GET", "/api/health", timeout=3) == 200:
                return True
            time.sleep(1)
        return False

    # --- bookkeeping ----------------------------------------------------------------

    def marker(self, item: str) -> str:
        value = "mk" + secrets.token_hex(12)
        self.markers.setdefault(item, []).append(value)
        return value

    def check(self, label: str, ok: bool, detail: str) -> None:
        print(f"{'PASS' if ok else 'FAIL'}  {label}: {detail}")
        if not ok:
            self.failures.append(label)

    def note(self, label: str, detail: str) -> None:
        print(f"N/A   {label}: {detail}")


def count(text: str, needles: list[str]) -> int:
    # Markers are lowercase hex; also count upper-case copies (case-folded fixtures).
    return sum(text.count(n) + text.count(n.upper()) for n in needles)


def new_part(before: str, after: str) -> str:
    return after[len(before):] if after.startswith(before) else after


def access_lines(text: str, line_part: str) -> int:
    return sum(1 for line in text.splitlines() if f"gatehouse.access: {line_part} " in line)


def register_body(email: str, password: str, name: str, **extra) -> bytes:
    return json.dumps({"email": email, "password": password, "name": name, **extra}).encode()


# --- items 1-5 and 8: requests against the running stack ----------------------------------------


def item_1(run: Run) -> None:
    """Query strings of a matched and an unmatched route never reach any log."""
    before = run.logs("api")
    q1, q2 = run.marker("1"), run.marker("1")
    s1 = run.send("GET", f"/api/me?token={q1}&password={q1}")
    s2 = run.send("GET", f"/api/no-such-route?secret={q2}")
    new = new_part(before, run.logs("api"))
    run.check("1 statuses (matched 401, unmatched 404)", (s1, s2) == (401, 404), f"{s1}, {s2}")
    run.check("1 access line for the matched route is its template", access_lines(new, "GET /api/me 401") == 1,
              f"{access_lines(new, 'GET /api/me 401')} line(s) 'GET /api/me 401'")
    run.check(f"1 access line for the unmatched route is {UNMATCHED}",
              access_lines(new, f"GET {UNMATCHED} 404") == 1,
              f"{access_lines(new, f'GET {UNMATCHED} 404')} line(s) 'GET {UNMATCHED} 404'")


def item_2(run: Run) -> None:
    """A marker as an unmatched path segment, and as a path-parameter value of a matched route."""
    before = run.logs("api")
    seg = run.marker("2")
    s = run.send("GET", f"/api/{seg}")
    new = new_part(before, run.logs("api"))
    run.check("2 unmatched path segment answers 404", s == 404, f"{s}")
    run.check(f"2 access line for it is {UNMATCHED}", access_lines(new, f"GET {UNMATCHED} 404") == 1,
              f"{access_lines(new, f'GET {UNMATCHED} 404')} line(s)")

    # Parameterised routes exist only from slice 2 on. Probe the public event read.
    before = run.logs("api")
    param = run.marker("2")
    s = run.send("GET", f"/api/events/{param}")
    new = new_part(before, run.logs("api"))
    if access_lines(new, "GET /api/events/{event_id} 404") == 1:
        run.check("2 path-parameter value: access line is the template /api/events/{event_id}", True, "1 line")
    elif access_lines(new, f"GET {UNMATCHED} 404") == 1:
        run.note("2 path-parameter value", "this build has no parameterised route; marker counts still checked")
    else:
        run.check("2 path-parameter value: access line is a template or <unmatched>", False,
                  f"status {s}; neither a template nor {UNMATCHED} line was written")


def item_3(run: Run) -> None:
    """A Bearer token never reaches any log."""
    token = run.marker("3")
    s = run.send("GET", "/api/me", headers={"Authorization": f"Bearer {token}"})
    run.check("3 bearer request answers 401", s == 401, f"{s}")


def item_4(run: Run) -> None:
    """Registration bodies (success, rejections, duplicates) never reach the api or db log."""
    pw, local, name = run.marker("4"), run.marker("4"), run.marker("4")
    email = f"{local}@example.test"
    statuses = [
        run.send("POST", "/api/auth/register", register_body(email, pw, name)),
        run.send("POST", "/api/auth/register", register_body(f"{local}x@example.test", pw[:9], name)),
        run.send("POST", "/api/auth/register", register_body(f"{local}w@example.test", pw, name, role=name)),
        run.send("POST", "/api/auth/register", register_body(f" {local}", pw, name)),
        run.send("POST", "/api/auth/register", register_body(f"{local}y@example.test", pw, name + "\u0007")),
        run.send("POST", "/api/auth/register", register_body(f"{local}z@example.test", pw, name, **{name: pw})),
        run.send("POST", "/api/auth/register", b'{"email":"' + local.encode() + b'","password":'),
        run.send("POST", "/api/auth/register", register_body(email, pw, name)),  # duplicate
        run.send("POST", "/api/auth/register", register_body(email.upper(), pw, name)),  # case-folded duplicate
    ]
    expected = [201, 400, 400, 400, 400, 400, 400, 409, 409]
    run.check("4 register statuses (1 x 201, 6 x 400, 2 x 409 duplicate)", statuses == expected, f"{statuses}")


def item_5(run: Run) -> None:
    """Encoded CR/LF in the path cannot forge a line; the path is not logged at all."""
    before = run.logs("api")
    forged_path, forged_query = run.marker("5"), run.marker("5")
    s = run.send(
        "GET",
        f"/api/forge%0A2026-12-05T00:00:00Z%20INFO%20gatehouse.access:%20{forged_path}%0D"
        f"?x=%0D%0A{forged_query}",
    )
    new = new_part(before, run.logs("api"))
    fake = sum(1 for line in new.splitlines() if "| 2026-12-05T00:00:00Z" in line)
    run.check("5 forged request answers 404", s == 404, f"{s}")
    run.check("5 no injected log line", fake == 0, f"{fake} line(s) starting with the forged timestamp")
    run.check(f"5 access line is {UNMATCHED}", access_lines(new, f"GET {UNMATCHED} 404") == 1,
              f"{access_lines(new, f'GET {UNMATCHED} 404')} line(s)")


def item_8(run: Run) -> None:
    """Login and logout bodies and tokens never reach the api or db log."""
    before = run.logs("api")
    pw, local, wrong, unknown, bogus = (run.marker("8") for _ in range(5))
    email = f"{local}@example.test"
    reg_status = run.send("POST", "/api/auth/register", register_body(email, pw, "Login"))

    def login_body(e: str, p: str, **extra) -> bytes:
        return json.dumps({"email": e, "password": p, **extra}).encode()

    conn = http.client.HTTPConnection(run.target.host, run.target.port, timeout=10)
    try:
        conn.request("POST", "/api/auth/login", body=login_body(email.upper(), pw))
        response = conn.getresponse()
        token = json.loads(response.read() or b"{}").get("token", "")
        ok_status = response.status
    finally:
        conn.close()
    statuses = [
        reg_status,
        ok_status,
        run.send("POST", "/api/auth/login", login_body(email, wrong)),
        run.send("POST", "/api/auth/login", login_body(f"{unknown}@example.test", wrong)),
        run.send("POST", "/api/auth/login", login_body(email, pw, extra=wrong)),
        run.send("POST", "/api/auth/logout", headers={"Authorization": f"Bearer {bogus}"}),
        run.send("POST", "/api/auth/logout", body=login_body(email, pw),
                 headers={"Authorization": f"Bearer {token}"}),
        run.send("GET", "/api/me", headers={"Authorization": f"Bearer {token}"}),
    ]
    if token:
        # The issued token is a secret too: count it like a marker in every source.
        run.markers.setdefault("8", []).append(token)
    expected = [201, 200, 401, 401, 400, 401, 204, 401]
    run.check("8 login/logout statuses (201, 200, 401, 401, 400, 401, 204, 401)", statuses == expected,
              f"{statuses}")
    new = new_part(before, run.logs("api"))
    run.check("8 access lines use the templates",
              access_lines(new, "POST /api/auth/login 200") == 1 and
              access_lines(new, "POST /api/auth/logout 204") == 1,
              f"{access_lines(new, 'POST /api/auth/login 200')} login 200, "
              f"{access_lines(new, 'POST /api/auth/logout 204')} logout 204")


# --- item 6: database outage -----------------------------------------------------------------


def item_6(run: Run) -> None:
    """A real unhandled exception while the database is down, with markers in the request."""
    pw, local, query = run.marker("6"), run.marker("6"), run.marker("6")
    before = run.logs("api")
    run.compose("stop", "db")
    try:
        status = run.send(
            "POST", f"/api/auth/register?k={query}",
            register_body(f"{local}@example.test", pw, "Outage"), timeout=90,
        )
    finally:
        run.compose("start", "db")
    healthy = run.wait_healthy()
    new = new_part(before, run.logs("api"))
    records = [line for line in new.splitlines() if "unhandled error on POST /api/auth/register" in line]
    sanitized = len(records) == 1 and all(p in records[0] for p in ("error_id=", "exception=", "frames=["))
    run.check("6 register during outage answers 500", status == 500, f"status {status}")
    run.check("6 exactly one sanitized error record, labelled with the route template", sanitized,
              f"{len(records)} record(s)")
    driver = [line for line in new.splitlines() if re.search(r"\bpsycopg(\.[a-z_]+)*: ", line)]
    unfixed = [line for line in driver if not FIXED_DRIVER_LINE.search(line)]
    run.check("6 every psycopg / psycopg.pool line is a fixed message", not unfixed,
              f"{len(driver)} driver line(s), {len(unfixed)} not fixed")
    raw = sum(new.count(t) for t in ("Traceback", "Exception in ASGI application", "host=", "user=gatehouse"))
    run.check("6 no raw traceback or connection data", raw == 0, f"{raw} occurrence(s)")
    run.check("6 healthy again", healthy, "health 200" if healthy else "not healthy")


# --- item 7: migrator failures -------------------------------------------------------------


def run_migrator(run: Run, migrations_dir: Path | None) -> tuple[int, str]:
    args = ["run", "--rm", "--no-deps", "-T"]
    if migrations_dir is not None:
        args += ["-v", f"{migrations_dir}:/srv/gatehouse/app/migrations:ro"]
    result = run.compose(*args, "migrate", "python", "-m", "app.migrate", check=False)
    output = result.stdout + result.stderr
    run.migrator_output.append(output)
    return result.returncode, output


def psql(run: Run, sql: str) -> None:
    run.compose("exec", "-T", "db", "psql", "-q", "-U", "gatehouse", "-d", "gatehouse", "-c", sql)


def item_7(run: Run) -> None:
    real = REPO / "app" / "migrations"
    run.compose("down", "-v")
    run.compose("up", "-d", "db")
    time.sleep(3)
    with tempfile.TemporaryDirectory() as tmp:
        only_0001 = Path(tmp) / "only_0001"
        only_0001.mkdir()
        shutil.copy(real / "0001_users_sessions.sql", only_0001)
        code, _ = run_migrator(run, only_0001)
        run.check("7 setup: schema 0001 only", code == 0, f"exit {code}")

        # a) collision fixture whose addresses carry a marker
        m = run.marker("7")
        psql(run,
             "INSERT INTO users (id, email, email_normalized, name, password_hash) VALUES "
             f"('00000000-0000-4000-8000-0000000000a1', 'ς{m}@example.test', lower('ς{m}@example.test'), 'A', 'x'), "
             f"('00000000-0000-4000-8000-0000000000b2', 'Σ{m.upper()}@example.test', lower('Σ{m.upper()}@example.test'), 'B', 'x')")
        code, out = run_migrator(run, None)
        run.check("7a collision refused (exit != 0, category=refused)", code != 0 and "category=refused" in out,
                  f"exit {code}")
        psql(run, "DELETE FROM users WHERE id = '00000000-0000-4000-8000-0000000000b2'")
        code, _ = run_migrator(run, None)
        run.check("7 setup: real migrations apply after resolving", code == 0, f"exit {code}")

        m2, m3, m4 = run.marker("7"), run.marker("7"), run.marker("7")
        cases = {
            "7b broken SQL (undefined table named with a marker)": (
                "9999_broken.sql", f'SELECT * FROM "relation_{m2}";'),
            "7c unique violation whose DETAIL quotes a marker": (
                "9999_duplicate.sql",
                "INSERT INTO users (id, email, email_normalized, name, password_hash) VALUES "
                f"('x1', 'a', '{m3}@example.test', 'n', 'h'), ('x2', 'b', '{m3}@example.test', 'n', 'h');"),
            "7d python migration raising with a marker": (
                "9999_python_error.py",
                f"def migrate(conn):\n    raise ValueError('password={m4} {m4}')\n"),
        }
        for label, (filename, content) in cases.items():
            broken = Path(tmp) / filename.replace(".", "_")
            shutil.copytree(real, broken, ignore=shutil.ignore_patterns("__pycache__"))
            (broken / filename).write_text(content, encoding="utf-8")
            code, out = run_migrator(run, broken)
            run.check(f"{label}: exit != 0, category=migration_error",
                      code != 0 and "category=migration_error" in out, f"exit {code}")
    run.db_log_parts.append(run.logs("db"))  # the db log is lost by the next `down -v`
    run.compose("down", "-v")
    run.compose("up", "-d")
    run.check("7 cleanup: fresh volume healthy", run.wait_healthy(), "down -v, up -d")


# --- setup and report --------------------------------------------------------------------------


def report(run: Run) -> None:
    api = run.api_log
    db = "".join(run.db_log_parts)
    migrator = "".join(run.migrator_output)
    print("marker counts per source (api container log / db container log / migrate service output):")
    for item, markers in run.markers.items():
        a, d, m = count(api, markers), count(db, markers), count(migrator, markers)
        print(f"      item {item}: {len(markers)} marker(s) -> api={a} db={d} migrator={m}")
        run.check(f"{item} markers in every source", a == d == m == 0, f"api={a} db={d} migrator={m}")


def parse_target() -> tuple[Target, argparse.Namespace] | None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--project", default=os.environ.get("LOGCHECK_PROJECT"))
    parser.add_argument("--compose-file", action="append", dest="files")
    parser.add_argument("--base-url", default=os.environ.get("LOGCHECK_BASE_URL"))
    parser.add_argument("--db-outage", action="store_true", help="item 6: stops and starts the db service")
    parser.add_argument("--migrations", action="store_true", help="item 7: runs `docker compose down -v` twice")
    options = parser.parse_args()
    files = options.files or [f for f in os.environ.get("LOGCHECK_COMPOSE_FILES", "").split(",") if f.strip()]
    if not options.project or not files or not options.base_url:
        print("refusing to run: give --project, --compose-file (one or more) and --base-url "
              "(or LOGCHECK_PROJECT, LOGCHECK_COMPOSE_FILES, LOGCHECK_BASE_URL); there are no defaults")
        return None
    if options.project in FORBIDDEN_PROJECTS:
        print(f"refusing to run against project '{options.project}': use a disposable project name")
        return None
    url = urlsplit(options.base_url)
    if url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost"} or not url.port:
        print("refusing to run: --base-url must be http://127.0.0.1:<port> or http://localhost:<port>")
        return None
    return Target(options.project, files, url.hostname, url.port), options


def main() -> int:
    parsed = parse_target()
    if parsed is None:
        return 2
    target, options = parsed
    run = Run(target)
    published = run.compose("port", "api", "8080", check=False).stdout.strip()
    if not published.endswith(f":{target.port}"):
        print(f"refusing to run: project '{target.project}' does not publish api:8080 on port {target.port}")
        return 2
    if not run.wait_healthy(30):
        print("stack is not healthy at the base URL")
        return 2
    item_1(run)
    item_2(run)
    item_3(run)
    item_4(run)
    item_5(run)
    item_8(run)
    if options.db_outage:
        item_6(run)
    run.api_log = run.logs("api")
    run.migrator_output.append(run.logs("migrate"))  # the boot-time one-shot migrator
    if options.migrations:
        run.db_log_parts.append(run.logs("db"))  # items 1-6, before `down -v` discards it
        item_7(run)
        run.migrator_output.append(run.logs("migrate"))  # the fresh volume's boot migrator
    else:
        run.db_log_parts.append(run.logs("db"))
    report(run)
    print("all checks passed" if not run.failures else f"{len(run.failures)} check(s) failed")
    return 1 if run.failures else 0


if __name__ == "__main__":
    sys.exit(main())
