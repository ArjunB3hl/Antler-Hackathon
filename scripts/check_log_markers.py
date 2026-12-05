"""Check that secrets and attacker text never reach the service logs (finding A2).

Run from the repo root with the Compose stack up:

    .venv/bin/python scripts/check_log_markers.py                 # items 1-4
    .venv/bin/python scripts/check_log_markers.py --db-outage     # + item 5: stops and restarts db
    .venv/bin/python scripts/check_log_markers.py --migrations    # + item 6: RUNS `docker compose down -v`

Every marker is a fresh random string. The script sends it where a secret or
forged text would go, reads `docker compose logs` (all workers) and prints only
counts, never a marker or log content. Standard library only. Exit status 0
means every check passed.
"""

from __future__ import annotations

import argparse
import http.client
import json
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOST, PORT = "127.0.0.1", 8080
REPO = Path(__file__).resolve().parent.parent
failures: list[str] = []


def marker() -> str:
    return "mk" + secrets.token_hex(12)


def send(method: str, target: str, body: bytes | None = None, headers: dict | None = None, timeout: float = 10):
    conn = http.client.HTTPConnection(HOST, PORT, timeout=timeout)
    try:
        conn.request(method, target, body=body, headers=headers or {})
        response = conn.getresponse()
        response.read()
        return response.status
    except OSError as exc:
        return type(exc).__name__
    finally:
        conn.close()


def compose(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", "compose", *args], cwd=REPO, capture_output=True, text=True, check=check)


def logs() -> str:
    time.sleep(1.0)  # let every worker flush
    return compose("logs", "--no-color", "api").stdout


def wait_healthy(seconds: float = 90) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if send("GET", "/api/health", timeout=3) == 200:
            return True
        time.sleep(1)
    return False


def check(label: str, ok: bool, detail: str) -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}: {detail}")
    if not ok:
        failures.append(label)


def count(text: str, needles: list[str]) -> int:
    return sum(text.count(n) for n in needles)


def access_count(text: str, line_part: str) -> int:
    return sum(1 for line in text.splitlines() if f"gatehouse.access: {line_part}" in line)


def register_body(email: str, password: str, name: str, **extra) -> bytes:
    return json.dumps({"email": email, "password": password, "name": name, **extra}).encode()


def items_1_to_4() -> None:
    before = logs()

    # 1. Query strings never reach the log; the access line shows the path only.
    q_valid, q_unknown, unknown_path = marker(), marker(), marker()
    send("GET", f"/api/me?token={q_valid}&password={q_valid}")
    send("GET", f"/api/{unknown_path}?secret={q_unknown}")
    # 2. A Bearer token never reaches the log.
    bearer = marker()
    send("GET", "/api/me", headers={"Authorization": f"Bearer {bearer}"})
    # 3. Register bodies (one success, several rejections) never reach the log.
    pw, local, name = marker(), marker(), marker()
    statuses = [
        send("POST", "/api/auth/register", register_body(f"{local}@example.test", pw, name)),
        send("POST", "/api/auth/register", register_body(f"{local}x@example.test", pw[:9], name)),
        send("POST", "/api/auth/register", register_body(f"{local}@example.test", pw, name, role=name)),
        send("POST", "/api/auth/register", register_body(f" {local}", pw, name)),
        send("POST", "/api/auth/register", register_body(f"{local}y@example.test", pw, name + "\u0007")),
        send("POST", "/api/auth/register", register_body(f"{local}z@example.test", pw, name, **{name: pw})),
        send("POST", "/api/auth/register", b'{"email":"' + local.encode() + b'","password":'),
    ]
    # 4. Log forging through encoded CR/LF in the path and the query string.
    forged_path, forged_query = marker(), marker()
    send("GET", f"/api/forge%0A2026-12-05T00:00:00Z%20INFO%20gatehouse.access:%20{forged_path}%0D?x=%0D%0A{forged_query}")

    after = logs()
    new = after[len(before):] if after.startswith(before) else after
    check("1 query markers", count(after, [q_valid, q_unknown]) == 0, f"{count(after, [q_valid, q_unknown])} occurrences")
    me_lines = access_count(new, "GET /api/me 401")
    check("1 access line for /api/me (path only)", me_lines >= 2, f"{me_lines} new lines 'GET /api/me 401'")
    unknown_lines = access_count(new, f"GET /api/{unknown_path} 404")
    check("1 access line for unknown route (path only)", unknown_lines == 1, f"{unknown_lines} line(s)")
    check("2 bearer marker", count(after, [bearer]) == 0, f"{count(after, [bearer])} occurrences")
    check("3 register statuses", statuses[0] == 201 and all(s == 400 for s in statuses[1:]), f"{statuses}")
    check("3 password/email/name markers", count(after, [pw, local, name]) == 0, f"{count(after, [pw, local, name])} occurrences")
    path_lines = [line for line in after.splitlines() if forged_path in line]
    one_escaped = len(path_lines) == 1 and "gatehouse.access: GET /api/forge\\x0a" in path_lines[0]
    check("4 forged path appears once, inside one escaped access line", one_escaped, f"{len(path_lines)} line(s)")
    check("4 forged query marker", count(after, [forged_query]) == 0, f"{count(after, [forged_query])} occurrences")


def item_5() -> None:
    pw, local = marker(), marker()
    before = logs()
    compose("stop", "db")
    try:
        status = send("POST", "/api/auth/register", register_body(f"{local}@example.test", pw, "Outage"), timeout=90)
    finally:
        compose("start", "db")
    healthy = wait_healthy()
    after = logs()
    new = after[len(before):] if after.startswith(before) else after
    records = [line for line in new.splitlines() if "unhandled error on POST /api/auth/register" in line]
    sanitized = len(records) == 1 and all(p in records[0] for p in ("error_id=", "exception=", "frames=["))
    check("5 register during outage", status == 500, f"status {status}")
    check("5 exactly one sanitized error record", sanitized, f"{len(records)} record(s)")
    check("5 markers", count(after, [pw, local]) == 0, f"{count(after, [pw, local])} occurrences")
    raw = count(new, ["Traceback", "Exception in ASGI application"])
    check("5 raw traceback text", raw == 0, f"{raw} occurrences")
    check("5 healthy again", healthy, "health 200" if healthy else "not healthy")


def run_migrator(migrations_dir: Path | None) -> tuple[int, str]:
    args = ["run", "--rm", "--no-deps", "-T"]
    if migrations_dir is not None:
        args += ["-v", f"{migrations_dir}:/srv/gatehouse/app/migrations:ro"]
    result = compose(*args, "api", "python", "-m", "app.migrate", check=False)
    return result.returncode, result.stdout + result.stderr


def psql(sql: str) -> None:
    compose("exec", "-T", "db", "psql", "-q", "-U", "gatehouse", "-d", "gatehouse", "-c", sql)


def item_6() -> None:
    real = REPO / "app" / "migrations"
    compose("down", "-v")
    compose("up", "-d", "db")
    time.sleep(3)
    with tempfile.TemporaryDirectory() as tmp:
        only_0001 = Path(tmp) / "only_0001"
        only_0001.mkdir()
        shutil.copy(real / "0001_users_sessions.sql", only_0001)
        code, _ = run_migrator(only_0001)
        check("6 setup: schema 0001 only", code == 0, f"exit {code}")

        # a) collision fixture whose addresses carry a marker
        m = marker()
        psql(
            "INSERT INTO users (id, email, email_normalized, name, password_hash) VALUES "
            f"('00000000-0000-4000-8000-0000000000a1', 'ς{m}@example.test', lower('ς{m}@example.test'), 'A', 'x'), "
            f"('00000000-0000-4000-8000-0000000000b2', 'Σ{m.upper()}@example.test', lower('Σ{m.upper()}@example.test'), 'B', 'x')"
        )
        code, out = run_migrator(None)
        ok = code != 0 and "category=refused" in out and count(out, [m, m.upper(), m.lower()]) == 0
        check("6a collision refused, ids only", ok, f"exit {code}, markers {count(out, [m, m.upper(), m.lower()])}")
        print(f"      output: {out.strip()}" if count(out, [m, m.upper(), m.lower()]) == 0 else "      output withheld")
        psql("DELETE FROM users WHERE id = '00000000-0000-4000-8000-0000000000b2'")
        code, _ = run_migrator(None)
        check("6 setup: 0002 applies after resolving", code == 0, f"exit {code}")

        cases = {
            "6b undefined table": ("0003_broken.sql", f'SELECT * FROM "relation_{(m2 := marker())}";', m2),
            "6c unique violation with DETAIL": (
                "0003_duplicate.sql",
                "INSERT INTO users (id, email, email_normalized, name, password_hash) VALUES "
                f"('x1', 'a', '{(m3 := marker())}@example.test', 'n', 'h'), ('x2', 'b', '{m3}@example.test', 'n', 'h');",
                m3,
            ),
            "6d python migration error": (
                "0003_python_error.py",
                f"def migrate(conn):\n    raise ValueError('password={(m4 := marker())} {m4}')\n",
                m4,
            ),
        }
        for label, (filename, content, secret) in cases.items():
            broken = Path(tmp) / filename.replace(".", "_")
            shutil.copytree(real, broken, ignore=shutil.ignore_patterns("__pycache__"))
            (broken / filename).write_text(content, encoding="utf-8")
            code, out = run_migrator(broken)
            leaked = count(out, [secret])
            ok = code != 0 and "category=migration_error" in out and leaked == 0
            check(label, ok, f"exit {code}, markers {leaked}")
            print(f"      output: {out.strip()}" if leaked == 0 else "      output withheld")
    compose("down", "-v")
    compose("up", "-d")
    check("6 cleanup: fresh volume healthy", wait_healthy(), "down -v, up -d")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db-outage", action="store_true", help="item 5: stop db, send a request, start db")
    parser.add_argument("--migrations", action="store_true", help="item 6: runs docker compose down -v twice")
    options = parser.parse_args()
    if not wait_healthy(30):
        print("stack is not healthy on http://127.0.0.1:8080")
        return 2
    items_1_to_4()
    if options.db_outage:
        item_5()
    if options.migrations:
        item_6()
    print(f"{'all checks passed' if not failures else f'{len(failures)} check(s) failed'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
