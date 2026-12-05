"""Door area log check: ticket codes, CSV contents and upload metadata never reach the logs.

Standalone (standard library only). It talks to the stack under test over HTTP and
reads that stack's logs through its Compose command; it restarts or stops nothing.

    APP_BASE_URL=http://127.0.0.1:18086 \\
    GATEHOUSE_COMPOSE='docker compose -p gatehouse-c-dev -f docker-compose.yml -f <override>' \\
    python3 scripts/log_markers_door.py

Both variables are required (no defaults). The Compose command must name a project with
`-p`, and the project `gatehouse` (the frozen default) is refused.

Every marker is a fresh random string planted where a secret or attacker-controlled text
would go; the real ticket codes issued during the run are counted as markers too. After
all cases have been sent, the `api` service's log (together with the one-shot
`migrate` service's log, where the migrator runs since hardening A3) and the `db` service's
log are read once, and the markers of each case are counted in each. One line per case
is printed, with the HTTP status and the counts only: never a marker, a ticket code or
any log content. Exit status: 0 all counts zero, 1 some marker was found, 2 setup failed.
"""

from __future__ import annotations

import json
import os
import secrets
import shlex
import subprocess
import sys
import uuid
from http.client import HTTPConnection
from urllib.parse import quote, urlsplit

PASSWORD = "correct horse battery"


class SetupFailed(Exception):
    pass


def _config() -> tuple[str, int, list[str]]:
    base = os.environ.get("APP_BASE_URL", "").strip()
    compose = os.environ.get("GATEHOUSE_COMPOSE", "").strip()
    if not base or not compose:
        raise SetupFailed("set APP_BASE_URL and GATEHOUSE_COMPOSE (no defaults)")
    origin = urlsplit(base)
    if origin.scheme != "http" or origin.hostname not in {"127.0.0.1", "localhost"} or not origin.port:
        raise SetupFailed("APP_BASE_URL must be http://127.0.0.1:<port>")
    command = shlex.split(compose)
    if "-p" not in command or command.index("-p") + 1 >= len(command):
        raise SetupFailed("GATEHOUSE_COMPOSE must name its project with -p")
    if command[command.index("-p") + 1] == "gatehouse":
        raise SetupFailed("refusing the frozen default project 'gatehouse'")
    return origin.hostname, origin.port, command


class Probe:
    def __init__(self, host: str, port: int) -> None:
        self.host, self.port = host, port
        self.cases: list[tuple[str, int | None, list[str]]] = []
        self._current: list[str] = []

    def marker(self) -> str:
        value = "MK" + secrets.token_hex(12)
        self._current.append(value)
        return value

    def secret(self, value: str) -> str:
        """Count a value issued at runtime (a ticket code) like a marker in this case."""
        self._current.append(value)
        return value

    def record(self, label: str, status: int | None) -> None:
        self.cases.append((label, status, self._current))
        self._current = []

    def send(self, method: str, path: str, body: bytes | None = None,
             headers: dict[str, str] | None = None) -> tuple[int | None, bytes]:
        conn = HTTPConnection(self.host, self.port, timeout=30)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            return response.status, response.read()
        except OSError:
            return None, b""
        finally:
            conn.close()

    def json(self, method: str, path: str, payload: dict, token: str | None = None,
             extra: dict[str, str] | None = None) -> tuple[int | None, dict | None]:
        headers = {"Content-Type": "application/json", **(extra or {})}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        status, data = self.send(method, path, json.dumps(payload).encode(), headers)
        try:
            return status, json.loads(data) if data else None
        except ValueError:
            return status, None

    def multipart(self, method: str, path: str, token: str, data: bytes, *, filename: str,
                  content_type: str) -> int | None:
        boundary = "door" + uuid.uuid4().hex
        body = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"{filename}\"\r\nContent-Type: {content_type}\r\n\r\n"
        ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
        status, _ = self.send(method, path, body, {
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        })
        return status


def _setup(p: Probe) -> tuple[str, str, str, list[str]]:
    """A user, org, published event with a free ticket type, and two real ticket codes."""
    status, data = p.json("POST", "/api/auth/register", {
        "email": f"door.logcheck.{uuid.uuid4().hex}@example.test", "password": PASSWORD,
        "name": "Door Log Check",
    })
    if status != 201 or not data:
        raise SetupFailed(f"register answered {status}")
    token = data["token"]
    status, data = p.json("POST", "/api/orgs", {"name": "Door Log Check",
                                               "slug": f"door-log-{uuid.uuid4().hex[:12]}"}, token)
    if status != 201 or not data:
        raise SetupFailed(f"create org answered {status}")
    org = data["org"]["id"]
    status, data = p.json("POST", f"/api/orgs/{org}/events", {
        "title": "Door Log Check", "timezone": "UTC",
        "starts_at_local": "2027-06-01T10:00", "ends_at_local": "2027-06-01T12:00",
    }, token)
    if status != 201 or not data:
        raise SetupFailed(f"create event answered {status}")
    event = data["event"]["id"]
    status, data = p.json("POST", f"/api/orgs/{org}/events/{event}/ticket-types",
                          {"name": "GA", "price_cents": 0, "quantity": 50}, token)
    if status != 201 or not data:
        raise SetupFailed(f"create ticket type answered {status}")
    ticket_type = data["ticket_type"]["id"]
    status, _ = p.json("POST", f"/api/orgs/{org}/events/{event}/publish", {}, token)
    if status != 200:
        raise SetupFailed(f"publish answered {status}")
    status, data = p.json("POST", f"/api/events/{event}/orders",
                          {"items": [{"ticket_type_id": ticket_type, "quantity": 2}]}, token,
                          {"Idempotency-Key": uuid.uuid4().hex})
    if status != 201 or not data or len(data.get("tickets", [])) != 2:
        raise SetupFailed(f"free order answered {status}")
    return token, org, event, [t["code"] for t in data["tickets"]]


def run_cases(p: Probe) -> None:
    token, org, event, codes = _setup(p)
    base = f"/api/orgs/{org}/events/{event}"
    auth = {"Authorization": f"Bearer {token}"}

    # 1. A real code checked in, then the same code again.
    code = p.secret(codes[0])
    status, _ = p.json("POST", f"{base}/check-in", {"code": code}, token)
    p.record("01 check-in real code (200)", status)
    p.secret(codes[0])
    status, _ = p.json("POST", f"{base}/check-in", {"code": codes[0]}, token)
    p.record("01b check-in same code again (409)", status)

    # 2. An unknown code.
    status, _ = p.json("POST", f"{base}/check-in", {"code": p.marker()}, token)
    p.record("02 check-in unknown marker code (404)", status)

    # 3. A real code plus an unexpected field named and valued by markers.
    status, _ = p.json("POST", f"{base}/check-in",
                       {"code": p.secret(codes[1]), p.marker(): p.marker()}, token)
    p.record("03 check-in real code with marker extra field (400)", status)

    # 4. A real code with a bogus token.
    status, _ = p.json("POST", f"{base}/check-in", {"code": p.secret(codes[1])},
                       "x" + p.marker())
    p.record("04 check-in real code, bogus token (401)", status)

    # 5. Import: markers in every cell and in the multipart filename.
    csv_text = (
        "email,name,ticket_type\n"
        f"{p.marker()}@example.test,{p.marker()},GA\n"
        f"bad{p.marker()},{p.marker()},GA\n"
        f"ok@example.test,{p.marker()},{p.marker()}\n"
    )
    status = p.multipart("POST", f"{base}/attendees/import", token, csv_text.encode(),
                         filename=p.marker() + ".csv", content_type="text/csv")
    p.record("05 import with marker cells and filename (200)", status)

    # 6. Import whose header is a marker.
    status = p.multipart("POST", f"{base}/attendees/import", token,
                         f"{p.marker()},x,y\n".encode(), filename="h.csv", content_type="text/csv")
    p.record("06 import with marker header (400)", status)

    # 7. Multipart framed with a marker boundary while the header names another one.
    body = (f"--{p.marker()}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"x.csv\"\r\n\r\n{p.marker()}\r\n").encode()
    status, _ = p.send("POST", f"{base}/attendees/import", body,
                       {**auth, "Content-Type": "multipart/form-data; boundary=another"})
    p.record("07 import with mismatched marker boundary (400)", status)

    # 8. Import of latin-1 bytes carrying a marker.
    raw = ("email,name,ticket_type\na@example.test," + p.marker() + "é,GA\n").encode("latin-1")
    status = p.multipart("POST", f"{base}/attendees/import", token, raw,
                         filename="l.csv", content_type="text/csv")
    p.record("08 import not UTF-8 with marker (400)", status)

    # 9. Cover: PNG signature then marker bytes, marker filename and part Content-Type.
    status = p.multipart("PUT", f"{base}/cover", token,
                         b"\x89PNG\r\n\x1a\n" + p.marker().encode(),
                         filename=p.marker() + ".png", content_type=p.marker())
    p.record("09 cover with marker bytes, filename, content type (200)", status)

    # 10. Cover: GIF bytes plus a marker.
    status = p.multipart("PUT", f"{base}/cover", token, b"GIF89a" + p.marker().encode(),
                         filename=p.marker(), content_type="image/gif")
    p.record("10 cover GIF with marker (400)", status)

    # 11. Attendee list with markers in q, cursor and limit.
    status, _ = p.send("GET", f"{base}/attendees?q={quote(p.marker())}", headers=auth)
    p.record("11a attendees ?q= marker (200)", status)
    status, _ = p.send("GET", f"{base}/attendees?cursor={quote(p.marker())}", headers=auth)
    p.record("11b attendees ?cursor= marker (400)", status)
    status, _ = p.send("GET", f"{base}/attendees?limit={quote(p.marker())}", headers=auth)
    p.record("11c attendees ?limit= marker (400)", status)

    # 12. Export: the response carries case 5's markers; it must not be logged. The real
    # codes are counted again here (the export must not carry or log them either).
    p.secret(codes[0])
    p.secret(codes[1])
    status, data = p.send("GET", f"{base}/attendees.csv", headers=auth)
    leaked_into_export = any(c.encode() in data for c in codes)
    p.record("12 export (200)" + ("; ticket code present in export" if leaked_into_export else ""),
             status if not leaked_into_export else -1)

    # 13. Markers as path ids.
    status, _ = p.send("GET", f"/api/orgs/{org}/events/{p.marker()}/attendees", headers=auth)
    p.record("13a marker as eventId on attendees (404)", status)
    status, _ = p.send("GET", f"/api/events/{p.marker()}/cover")
    p.record("13b marker as eventId on public cover (404)", status)


def main() -> int:
    try:
        host, port, compose = _config()
        probe = Probe(host, port)
        run_cases(probe)
        logs = {}
        for service in ("api", "migrate", "db"):
            result = subprocess.run([*compose, "logs", "--no-color", service],
                                    capture_output=True, text=True, timeout=120)
            if result.returncode != 0:
                raise SetupFailed(f"could not read the {service} log")
            logs[service] = result.stdout + result.stderr
        logs["api"] += logs.pop("migrate")  # since hardening A3 the migrator is its own one-shot service
    except SetupFailed as exc:
        print(f"setup failed: {exc}")
        return 2

    found = False
    for label, status, values in probe.cases:
        counts = {service: sum(text.count(v) for v in values) for service, text in logs.items()}
        bad = any(counts.values()) or status == -1
        found = found or bad
        print(f"{'FAIL' if bad else 'ok  '} {label}: status={status} markers={len(values)} "
              f"api={counts['api']} db={counts['db']}")
    print("door log markers: " + ("FOUND IN LOGS" if found else "none in api (incl. migrator) or db logs"))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
