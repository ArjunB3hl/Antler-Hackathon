"""Log-marker check for the webhooks area (cases W1-W6). Standalone, standard library only.

Plants fresh random markers (and the real signing secret obtained at runtime) where a secret
or attacker-controlled text could reach a log line, then counts their occurrences in the
api container log (together with the one-shot migrate service's log, where the migrator
runs since hardening A3) and in the db container log. Prints one line per case with
counts only, never a marker, a secret or a marker-bearing URL. Exit status: 0 when every
count is 0 and every request got its expected status, 1 otherwise, 2 for a setup problem.

    APP_BASE_URL=http://127.0.0.1:18087 \\
    GATEHOUSE_COMPOSE='docker compose -p gatehouse-d-dev -f docker-compose.yml -f /abs/override.yml' \\
    python3 scripts/log_markers_webhooks.py

It restarts or stops nothing. Cases that deliver (W5 receiver part, W6) need the stack to run
with WEBHOOK_ALLOWED_HOSTS containing WEBHOOK_TEST_ALLOWED_HOST (default host.docker.internal)
and use a receiver this script starts on 127.0.0.1; without the allow-list they are skipped
and the output says so. A small WEBHOOK_RETRY_BASE_SECONDS (for example 0.5) keeps W6 short.

Intended, not leaks: the secret in the 201 body, and the signature headers the receiver sees.
"""

from __future__ import annotations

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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parent.parent
ALLOWED_HOST = os.environ.get("WEBHOOK_TEST_ALLOWED_HOST", "host.docker.internal")
PASSWORD = "correct horse battery"
# The only lines the delivery loop may write.
FIXED_WEBHOOK_LINE = re.compile(
    r"gatehouse\.webhooks: webhook delivery: (?:cycle failed \([A-Za-z_][A-Za-z0-9_]*\); retrying"
    r"|recording failed \([A-Za-z_][A-Za-z0-9_]*\))$"
)


def marker() -> str:
    return "mk" + secrets.token_hex(12)


class SetupError(Exception):
    pass


# --- environment -----------------------------------------------------------------------------


def base_url() -> tuple[str, int]:
    raw = os.environ.get("APP_BASE_URL", "").strip()
    if not raw:
        raise SetupError("APP_BASE_URL is required (never the default stack)")
    parts = urlsplit(raw)
    if parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost") or not parts.port:
        raise SetupError("APP_BASE_URL must be http://127.0.0.1:<port>")
    if parts.port == 8080:
        raise SetupError("refusing port 8080 (the frozen candidate)")
    return parts.hostname, parts.port


def compose_prefix() -> list[str]:
    raw = os.environ.get("GATEHOUSE_COMPOSE", "").strip()
    if not raw:
        raise SetupError("GATEHOUSE_COMPOSE is required")
    prefix = shlex.split(raw)
    if "-p" not in prefix or prefix[prefix.index("-p") + 1] == "gatehouse":
        raise SetupError("GATEHOUSE_COMPOSE must name a non-default project with -p")
    return prefix


def run(prefix: list[str], *args: str, stdin: str | None = None, timeout: float = 120) -> str:
    result = subprocess.run([*prefix, *args], cwd=REPO, input=stdin, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        raise SetupError(f"compose command failed: {args[0]}")
    return result.stdout + result.stderr


def logs(prefix: list[str], service: str) -> str:
    return run(prefix, "logs", "--no-color", service)


# --- HTTP ------------------------------------------------------------------------------------


class Api:
    def __init__(self, host: str, port: int) -> None:
        self.host, self.port = host, port

    def call(self, method: str, path: str, body=None, token: str | None = None) -> tuple[int, dict]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=30)
        headers = {"Content-Type": "application/json"} if body is not None else {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            conn.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, (json.loads(data) if data else {})
        finally:
            conn.close()


def owner_and_org(api: Api) -> tuple[str, str]:
    status, data = api.call("POST", "/api/auth/register",
                            {"email": f"lm.{uuid.uuid4().hex}@example.test", "password": PASSWORD, "name": "LM"})
    if status != 201:
        raise SetupError("register failed")
    token = data["token"]
    status, data = api.call("POST", "/api/orgs", {"name": "LM Org", "slug": f"lm-{uuid.uuid4().hex[:16]}"}, token)
    if status != 201:
        raise SetupError("org create failed")
    return token, data["org"]["id"]


# --- receiver --------------------------------------------------------------------------------


class Receiver:
    def __init__(self) -> None:
        self.bodies: list[bytes] = []
        self.paths: list[str] = []
        self.lock = threading.Lock()
        self.plan = lambda n: (200, 0.0, {})
        me = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                with me.lock:
                    me.bodies.append(body)
                    me.paths.append(self.path)
                    n = len(me.paths)
                status, delay, extra = me.plan(n)
                if delay:
                    time.sleep(delay)
                try:
                    self.send_response(status)
                    for k, v in extra.items():
                        self.send_header(k, v)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def count(self) -> int:
        with self.lock:
            return len(self.paths)

    def wait(self, n: int, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.count() >= n:
                return True
            time.sleep(0.1)
        return self.count() >= n

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


_RECORD = '''
import asyncio, json, sys
import psycopg
from app.config import load_settings
from app.db import conninfo_for
from app.webhooks.events import record_event
P = json.loads(sys.argv[1])
async def main():
    async with await psycopg.AsyncConnection.connect(conninfo_for(load_settings().database)) as conn:
        async with conn.transaction():
            await record_event(conn, org_id=P["org_id"], event_type=P["type"], data=P["data"])
asyncio.run(main())
'''


def record(prefix: list[str], org_id: str, event_type: str, data: dict) -> None:
    run(prefix, "exec", "-T", "api", "python", "-", json.dumps({"org_id": org_id, "type": event_type, "data": data}),
        stdin=_RECORD)


# --- the check -------------------------------------------------------------------------------


class Report:
    def __init__(self) -> None:
        self.failed = False
        self.cases: list[tuple[str, list[str], list[str]]] = []  # (label, markers, problems)

    def add(self, label: str, markers: list[str], problems: list[str] | None = None) -> None:
        self.cases.append((label, markers, problems or []))

    def finish(self, prefix: list[str], since: str) -> int:
        api_log, db_log = logs(prefix, "api") + logs(prefix, "migrate"), logs(prefix, "db")
        # Control: this run's own access lines (route templates, never ids) must be readable,
        # or a 0 below proves nothing. W2 and W4 alone write four of these.
        recent = run(prefix, "logs", "--no-color", "--since", since, "api")
        seen = recent.count("gatehouse.access: POST /api/orgs/{org_id}/webhooks 400")
        self.failed |= seen < 4
        print(f"control (this run's webhook 400 access lines in api log, want >= 4): {seen} "
              f"{'ok' if seen >= 4 else 'FAIL'}")
        for label, markers, problems in self.cases:
            a = sum(api_log.count(m) for m in markers)
            d = sum(db_log.count(m) for m in markers)
            bad = a or d or problems
            self.failed |= bool(bad)
            note = f" problems={','.join(problems)}" if problems else ""
            print(f"{label}: markers={len(markers)} api_log={a} db_log={d}{note} {'FAIL' if bad else 'ok'}")
        stray = [line for line in api_log.splitlines() if "gatehouse.webhooks" in line
                 and not FIXED_WEBHOOK_LINE.search(line.rstrip())]
        self.failed |= bool(stray)
        print(f"W6b webhook log lines not in the fixed set: {len(stray)} {'FAIL' if stray else 'ok'}")
        return 1 if self.failed else 0


def main() -> int:
    try:
        host, port = base_url()
        prefix = compose_prefix()
    except SetupError as exc:
        print(f"setup: {exc}")
        return 2
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 2))
    api = Api(host, port)
    report = Report()
    receiver = Receiver()
    try:
        token, org = owner_and_org(api)
        hooks = f"/api/orgs/{org}/webhooks"

        # W1 create: path, query and fragment markers; the real secret.
        m1, m2, m3 = marker(), marker(), marker()
        status, data = api.call("POST", hooks, {"url": f"https://93.184.215.14/h/{m1}?token={m2}#{m3}",
                                                "events": ["order.paid"]}, token)
        secret = data.get("secret", "") if status == 201 else ""
        hook_id = data.get("webhook", {}).get("id", "") if status == 201 else ""
        report.add("W1 create (url path/query/fragment, secret)", [m1, m2, m3] + ([secret] if secret else []),
                   [] if status == 201 and secret else [f"status {status}"])

        # W2 rejected URLs: error messages are fixed text.
        m4, m5, m6, m7 = marker(), marker(), marker(), marker()
        problems = []
        for url in (f"http://127.0.0.1/{m4}?q={m5}", f"ftp://{m6}.example/", "a" * 3000 + m7):
            status, _ = api.call("POST", hooks, {"url": url, "events": ["order.paid"]}, token)
            if status != 400:
                problems.append(f"status {status}")
        report.add("W2 rejected urls", [m4, m5, m6, m7], problems)

        # W3 list, delete, deliveries of an unknown webhook.
        problems = []
        for method, path, want in (("GET", hooks, 200), ("GET", f"{hooks}/{uuid.uuid4()}/deliveries", 404),
                                   ("DELETE", f"{hooks}/{hook_id}", 204)):
            status, _ = api.call(method, path, None, token)
            if status != want:
                problems.append(f"status {status}")
        report.add("W3 list/delete/unknown (secret, url markers)", [m1, m2] + ([secret] if secret else []), problems)

        # W4 unknown field name and value.
        m8, m9 = marker(), marker()
        status, _ = api.call("POST", hooks, {"url": "https://93.184.215.14/h", "events": ["order.paid"], m8: m9}, token)
        report.add("W4 unknown field", [m8, m9], [] if status == 400 else [f"status {status}"])

        # Can this stack deliver to our receiver?
        m12, m13 = marker(), marker()
        status, data = api.call("POST", hooks, {"url": f"http://{ALLOWED_HOST}:{receiver.port}/r/{m12}?k={m13}",
                                                "events": ["order.paid"]}, token)
        delivering = status == 201
        live_secret = data.get("secret", "") if delivering else ""
        live_id = data.get("webhook", {}).get("id", "") if delivering else ""

        # W5 producer data carrying a ticket code.
        m10, m11 = marker(), marker()
        receiver.plan = lambda n: (200, 0.0, {})
        record(prefix, org, "order.paid", {"order": {"id": m10, "tickets": [{"id": "t", "code": m11}]}})
        stored = run(prefix, "exec", "-T", "db", "psql", "-U", "gatehouse", "-d", "gatehouse", "-qAt", "-c",
                     f"SELECT count(*) FROM webhook_events WHERE strpos(body, '{m11}') > 0")
        problems = [] if stored.strip() == "0" else ["code stored in webhook_events"]
        if delivering:
            if not receiver.wait(1, 30):
                problems.append("not delivered")
            elif any(m11.encode() in b for b in receiver.bodies) or any(b'"code"' in b for b in receiver.bodies):
                problems.append("code reached the receiver")
            report.add("W5 producer data with ticket code (logs, db body, receiver)", [m10, m11], problems)
        else:
            report.add("W5 producer data with ticket code (logs, db body; receiver part SKIPPED: host not allow-listed)",
                       [m10, m11], problems)

        # W6 delivery failure paths: 500, redirect, timeout, then 200; black-holed name; deleted webhook.
        if delivering:
            m14, m15, m16 = marker(), marker(), marker()
            receiver.bodies.clear(); receiver.paths.clear()
            receiver.plan = lambda n: {1: (500, 0.0, {}), 2: (302, 0.0, {"Location": f"http://x/{m14}"}),
                                       3: (200, 7.0, {})}.get(n, (200, 0.0, {}))
            record(prefix, org, "order.paid", {"order": {"id": marker()}})
            problems = [] if receiver.wait(4, 90) else ["retries incomplete"]
            status, _ = api.call("POST", hooks, {"url": f"https://{m15}.invalid/x", "events": ["order.paid"]}, token)
            if status != 201:
                problems.append(f"blackhole status {status}")
            status, data = api.call("POST", hooks, {"url": f"http://{ALLOWED_HOST}:{receiver.port}/d/{m16}",
                                                    "events": ["order.paid"]}, token)
            gone = data.get("webhook", {}).get("id", "")
            api.call("DELETE", f"{hooks}/{gone}", None, token)
            api.call("DELETE", f"{hooks}/{live_id}", None, token)
            record(prefix, org, "order.paid", {"order": {"id": marker()}})
            time.sleep(4)  # let the black-holed delivery fail closed at least once
            report.add("W6 delivery 500/302/timeout/blackhole/deleted (url, secret markers)",
                       [m12, m13, m14, m15, m16, live_secret], problems)
        else:
            print("W6 delivery failure paths: SKIPPED (receiver host not in WEBHOOK_ALLOWED_HOSTS)")
        return report.finish(prefix, since)
    except SetupError as exc:
        print(f"setup: {exc}")
        return 2
    finally:
        receiver.close()


if __name__ == "__main__":
    sys.exit(main())
