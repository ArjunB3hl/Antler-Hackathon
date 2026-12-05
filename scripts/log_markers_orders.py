"""Orders log check: card numbers, idempotency keys, bodies, query strings, tokens and ticket
codes sent to the order routes never reach any log.

Standalone (standard library only). It reads two environment variables, with no defaults:

    APP_BASE_URL=http://127.0.0.1:18083 \\
    GATEHOUSE_COMPOSE='docker compose -p gatehouse-s2dev -f docker-compose.yml -f my-port.override.yml' \\
        python3 scripts/log_markers_orders.py

It only sends HTTP requests and reads `docker compose logs`; it never starts, stops, restarts
or rebuilds anything. It refuses a GATEHOUSE_COMPOSE without an explicit `-p` project, or one
naming a frozen project (gatehouse, gatehouse-s2, gatehouse-a2, gatehouse-s3), and checks that
the project's `api` service publishes container port 8080 on APP_BASE_URL's port. It writes
disposable fixtures (users, an org, events, orders) into that project's database.

Every planted value is a fresh random marker, put where a secret or attacker-controlled text
goes: card numbers (plus the spec's two fixed test cards), Idempotency-Key values, request
bodies, query strings, bearer tokens issued at runtime, and every ticket code returned at
runtime. Cases: pay success, pay decline, invalid card, duplicate/replay, rollback (requests
that fail after validation), order cancel, and the lists (me orders, me tickets, org orders,
ledger).

Sources: the `api` container log, the `db` container log, and the migrator output. The migrator
runs inside the api container before the server starts (Dockerfile CMD), so its output is the
api log's lines that are not timestamped log records; any service whose name contains
"migrat" is read as migrator output too.

Output: one line per case with marker counts only, never a marker or log content. Exit 1 if
any count is above 0; exit 2 if it refused to run or a case's requests did not get the
statuses that put the markers on the intended code path; otherwise 0.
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
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

REPO = Path(__file__).resolve().parent.parent
FROZEN_PROJECTS = {"gatehouse", "gatehouse-s2", "gatehouse-a2", "gatehouse-s3"}
SUCCESS_CARD = "4242424242424242"
DECLINE_CARD = "4000000000000002"
LOG_RECORD = re.compile(r"^(?:\S+\s+\|\s+)?\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z ")

CASES = ["pay success", "pay decline", "invalid card", "duplicate/replay", "rollback",
         "order cancel", "lists"]


def marker() -> str:
    return "mk" + secrets.token_hex(12)


def digits(n: int = 16) -> str:
    return "".join(str(secrets.randbelow(10)) for _ in range(n))


class Client:
    def __init__(self, host: str, port: int) -> None:
        self.host, self.port = host, port

    def send(self, method: str, target: str, body=None, token: str | None = None,
             key: str | None = None, raw: bytes | None = None) -> tuple[object, dict]:
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if key is not None:
            headers["Idempotency-Key"] = key
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        if data is not None:
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection(self.host, self.port, timeout=30)
        try:
            conn.request(method, target, body=data, headers=headers)
            response = conn.getresponse()
            payload = response.read()
            try:
                parsed = json.loads(payload) if payload else {}
            except ValueError:
                parsed = {}
            return response.status, parsed if isinstance(parsed, dict) else {}
        except OSError as exc:
            return type(exc).__name__, {}
        finally:
            conn.close()


class Check:
    def __init__(self, client: Client) -> None:
        self.c = client
        self.markers: dict[str, list[str]] = {case: [] for case in CASES}
        self.bad_status: dict[str, int] = {case: 0 for case in CASES}

    def plant(self, case: str, value: str | None = None) -> str:
        value = value or marker()
        self.markers[case].append(value)
        return value

    def expect(self, case: str, got, want: int) -> None:
        if got != want:
            self.bad_status[case] += 1

    # --- fixtures ------------------------------------------------------------------------

    def user(self, case: str) -> tuple[str, str]:
        local, pw, name = self.plant(case), self.plant(case), self.plant(case)
        status, body = self.c.send("POST", "/api/auth/register",
                                   {"email": f"{local}@example.test", "password": pw, "name": name})
        self.expect(case, status, 201)
        token = body.get("token", "")
        if token:
            self.plant(case, token)
        return body.get("user", {}).get("id", ""), token

    def shop(self, case: str, price: int, quantity: int) -> dict:
        _owner_id, owner = self.user(case)
        status, body = self.c.send("POST", "/api/orgs",
                                   {"name": self.plant(case), "slug": f"lm-{secrets.token_hex(8)}"}, owner)
        self.expect(case, status, 201)
        org = body.get("org", {}).get("id", "none")
        status, body = self.c.send("POST", f"/api/orgs/{org}/events", {
            "title": self.plant(case), "timezone": "UTC",
            "starts_at_local": "2030-06-01T19:00", "ends_at_local": "2030-06-01T23:00",
        }, owner)
        self.expect(case, status, 201)
        event = body.get("event", {}).get("id", "none")
        status, body = self.c.send("POST", f"/api/orgs/{org}/events/{event}/ticket-types",
                                   {"name": self.plant(case), "price_cents": price, "quantity": quantity}, owner)
        self.expect(case, status, 201)
        tt = body.get("ticket_type", {}).get("id", "none")
        status, _ = self.c.send("POST", f"/api/orgs/{org}/events/{event}/publish", token=owner)
        self.expect(case, status, 200)
        return {"owner": owner, "org": org, "event": event, "tt": tt}

    def create(self, case: str, shop: dict, token: str, qty: int = 1, key: str | None = None,
               want: int = 201) -> tuple[str, str]:
        key = key or self.plant(case)
        q = self.plant(case)
        status, body = self.c.send("POST", f"/api/events/{shop['event']}/orders?note={q}",
                                   {"items": [{"ticket_type_id": shop["tt"], "quantity": qty}]}, token, key)
        self.expect(case, status, want)
        return body.get("order", {}).get("id", "none"), key

    def pay(self, case: str, order_id: str, token: str, card, want: int) -> dict:
        q = self.plant(case)
        status, body = self.c.send("POST", f"/api/orders/{order_id}/pay?card={quote(str(card))}&q={q}",
                                   {"card_number": card}, token)
        self.expect(case, status, want)
        for ticket in body.get("tickets", []) or []:
            if isinstance(ticket, dict) and ticket.get("code"):
                self.plant(case, ticket["code"])
        return body

    # --- cases ---------------------------------------------------------------------------

    def pay_success(self) -> None:
        case = "pay success"
        self.plant(case, SUCCESS_CARD)
        shop = self.shop(case, price=1500, quantity=5)
        _uid, buyer = self.user(case)
        order_id, _ = self.create(case, shop, buyer, qty=2)
        self.pay(case, order_id, buyer, SUCCESS_CARD, 200)
        # Free order: created paid, tickets issued at once.
        free = self.shop(case, price=0, quantity=2)
        status, body = self.c.send("POST", f"/api/events/{free['event']}/orders?q={self.plant(case)}",
                                   {"items": [{"ticket_type_id": free["tt"], "quantity": 1}]},
                                   buyer, self.plant(case))
        self.expect(case, status, 201)
        for ticket in body.get("tickets", []) or []:
            if isinstance(ticket, dict) and ticket.get("code"):
                self.plant(case, ticket["code"])

    def pay_decline(self) -> None:
        case = "pay decline"
        self.plant(case, DECLINE_CARD)
        shop = self.shop(case, price=900, quantity=2)
        _uid, buyer = self.user(case)
        order_id, _ = self.create(case, shop, buyer)
        self.pay(case, order_id, buyer, DECLINE_CARD, 402)

    def invalid_card(self) -> None:
        case = "invalid card"
        shop = self.shop(case, price=900, quantity=2)
        _uid, buyer = self.user(case)
        order_id, _ = self.create(case, shop, buyer)
        self.pay(case, order_id, buyer, self.plant(case, digits()), 400)
        self.pay(case, order_id, buyer, self.plant(case), 400)
        self.pay(case, order_id, buyer, int(self.plant(case, "9" + digits(15))), 400)
        status, _ = self.c.send("POST", f"/api/orders/{order_id}/pay",
                                {"card_number": SUCCESS_CARD, self.plant(case): self.plant(case)}, buyer)
        self.expect(case, status, 400)
        status, _ = self.c.send("POST", f"/api/orders/{order_id}/pay", token=buyer,
                                raw=b'{"card_number":"' + self.plant(case).encode() + b'"')
        self.expect(case, status, 400)

    def duplicate_replay(self) -> None:
        case = "duplicate/replay"
        shop = self.shop(case, price=700, quantity=5)
        _uid, buyer = self.user(case)
        order_id, key = self.create(case, shop, buyer)
        self.create(case, shop, buyer, key=key, want=201)          # replay: same key, same body
        self.create(case, shop, buyer, qty=2, key=key, want=409)   # same key, different body
        self.pay(case, order_id, buyer, SUCCESS_CARD, 200)
        self.pay(case, order_id, buyer, SUCCESS_CARD, 409)         # paying twice

    def rollback(self) -> None:
        case = "rollback"
        shop = self.shop(case, price=500, quantity=1)
        _uid, buyer = self.user(case)
        self.create(case, shop, buyer, qty=2, want=409)            # sold out, nothing written
        status, _ = self.c.send("POST", f"/api/events/{shop['event']}/orders",
                                {"items": [{"ticket_type_id": shop["tt"], "quantity": 1}],
                                 self.plant(case): self.plant(case)}, buyer, self.plant(case))
        self.expect(case, status, 400)
        order_id, _ = self.create(case, shop, buyer)
        status, _ = self.c.send("POST", f"/api/orders/{order_id}/cancel", token=buyer)
        self.expect(case, status, 200)
        self.pay(case, order_id, buyer, self.plant(case, digits()), 400)
        self.pay(case, order_id, buyer, SUCCESS_CARD, 409)         # not pending: rolled back

    def order_cancel(self) -> None:
        case = "order cancel"
        shop = self.shop(case, price=500, quantity=3)
        _uid, buyer = self.user(case)
        _other_id, other = self.user(case)
        order_id, _ = self.create(case, shop, buyer)
        q = self.plant(case)
        body = {self.plant(case): self.plant(case), "card_number": self.plant(case, digits())}
        status, _ = self.c.send("POST", f"/api/orders/{order_id}/cancel?q={q}", body, other)
        self.expect(case, status, 404)
        status, _ = self.c.send("POST", f"/api/orders/{order_id}/cancel?q={q}", body, buyer)
        self.expect(case, status, 200)
        status, _ = self.c.send("POST", f"/api/orders/{order_id}/cancel?q={q}", body, buyer)
        self.expect(case, status, 409)
        status, _ = self.c.send("POST", f"/api/orders/{self.plant(case)}/cancel", token=buyer)
        self.expect(case, status, 404)

    def lists(self) -> None:
        case = "lists"
        shop = self.shop(case, price=0, quantity=3)
        _uid, buyer = self.user(case)
        status, body = self.c.send("POST", f"/api/events/{shop['event']}/orders",
                                   {"items": [{"ticket_type_id": shop["tt"], "quantity": 2}]},
                                   buyer, self.plant(case))
        self.expect(case, status, 201)
        for ticket in body.get("tickets", []) or []:
            if isinstance(ticket, dict) and ticket.get("code"):
                self.plant(case, ticket["code"])
        owner = shop["owner"]
        for path, token in (("/api/me/orders", buyer), ("/api/me/tickets", buyer),
                            (f"/api/orgs/{shop['org']}/orders", owner),
                            (f"/api/orgs/{shop['org']}/ledger", owner)):
            status, _ = self.c.send("GET", f"{path}?limit=1&x={self.plant(case)}", token=token)
            self.expect(case, status, 200)
            status, _ = self.c.send("GET", f"{path}?cursor={self.plant(case)}", token=token)
            self.expect(case, status, 400)
            status, _ = self.c.send("GET", f"{path}?limit={self.plant(case)}", token=token)
            self.expect(case, status, 400)
        status, _ = self.c.send("GET", f"/api/orgs/{shop['org']}/ledger?q={self.plant(case)}", token=buyer)
        self.expect(case, status, 404)
        status, _ = self.c.send("GET", "/api/me/tickets", token=self.plant(case))
        self.expect(case, status, 401)


def count(text: str, needles: list[str]) -> int:
    return sum(text.count(n) + (text.count(n.upper()) if n.upper() != n else 0) for n in needles)


def main() -> int:
    base_url = os.environ.get("APP_BASE_URL", "")
    compose_cmd = os.environ.get("GATEHOUSE_COMPOSE", "")
    if not base_url or not compose_cmd:
        print("refusing to run: set APP_BASE_URL and GATEHOUSE_COMPOSE (no defaults)")
        return 2
    url = urlsplit(base_url)
    if url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost"} or not url.port:
        print("refusing to run: APP_BASE_URL must be http://127.0.0.1:<port> or http://localhost:<port>")
        return 2
    compose = shlex.split(compose_cmd)
    project = None
    for i, arg in enumerate(compose):
        if arg in ("-p", "--project-name") and i + 1 < len(compose):
            project = compose[i + 1]
        elif arg.startswith("--project-name="):
            project = arg.split("=", 1)[1]
    if not project or project in FROZEN_PROJECTS:
        print("refusing to run: GATEHOUSE_COMPOSE must name a non-frozen project with -p")
        return 2

    def run(*args: str) -> str:
        return subprocess.run([*compose, *args], cwd=REPO, capture_output=True, text=True).stdout

    if not run("port", "api", "8080").strip().endswith(f":{url.port}"):
        print("refusing to run: the project's api service does not publish 8080 on APP_BASE_URL's port")
        return 2
    client = Client(url.hostname, url.port)
    if client.send("GET", "/api/health")[0] != 200:
        print("refusing to run: the stack is not healthy at APP_BASE_URL")
        return 2

    check = Check(client)
    check.pay_success()
    check.pay_decline()
    check.invalid_card()
    check.duplicate_replay()
    check.rollback()
    check.order_cancel()
    check.lists()

    time.sleep(1.5)  # let every worker flush
    api_all = run("logs", "--no-color", "api")
    api_lines, migrator_lines = [], []
    for line in api_all.splitlines():
        body = line.split(" | ", 1)[1] if " | " in line else line
        (api_lines if LOG_RECORD.match(body) else migrator_lines).append(line)
    api_log = "\n".join(api_lines)
    migrator_log = "\n".join(migrator_lines)
    for service in run("config", "--services").split():
        if "migrat" in service:
            migrator_log += "\n" + run("logs", "--no-color", service)
    db_log = run("logs", "--no-color", "db")

    leaked = status_failures = 0
    for case in CASES:
        needles = check.markers[case]
        a, d, m = count(api_log, needles), count(db_log, needles), count(migrator_log, needles)
        leaked += a + d + m
        status_failures += check.bad_status[case]
        print(f"{case}: {len(needles)} marker(s) -> api={a} db={d} migrator={m}; "
              f"unexpected statuses={check.bad_status[case]}")
    if leaked:
        print(f"FAIL: {leaked} marker occurrence(s) in logs")
        return 1
    if status_failures:
        print(f"INCOMPLETE: {status_failures} request(s) did not reach the intended code path")
        return 2
    print("PASS: no marker in any log")
    return 0


if __name__ == "__main__":
    sys.exit(main())
