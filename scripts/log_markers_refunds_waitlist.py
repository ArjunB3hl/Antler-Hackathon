"""Log-marker check for the refunds-waitlist area: no secret or request text reaches any log.

Standalone, standard library only. It sends requests to the stack at APP_BASE_URL and reads
that stack's logs through the compose command in GATEHOUSE_COMPOSE, for example

    APP_BASE_URL=http://127.0.0.1:18088 \\
    GATEHOUSE_COMPOSE='docker compose -p gatehouse-e-dev -f docker-compose.yml -f /abs/override.yml' \\
    python3 scripts/log_markers_refunds_waitlist.py

Both variables are required (no defaults); the compose project must publish api:8080 on
APP_BASE_URL's port, and the project name `gatehouse` is refused. Nothing is restarted,
stopped or reset: it only creates fresh users, an org and events.

Sources read: the `api` container log together with the one-shot `migrate` service's log (where
the migrator runs since hardening A3) and the `db` container log. Markers are fresh random
strings placed in ticket ids, Idempotency-Key values, unknown body fields, path parameters
and ignored bodies; the real ticket codes of every voided ticket and every fixture user's
bearer token are counted as markers too. One line per case is printed with statuses and
counts only, never a marker, code, key, token or request. Exit status 1 if any count is above
0 or a status is not the expected one, 2 if it refuses to run.
"""

from __future__ import annotations

import http.client
import json
import os
import secrets
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parent.parent
PASSWORD = "correct horse battery"
GOOD_CARD = "4242424242424242"


class Check:
    def __init__(self, host: str, port: int, compose: list[str]) -> None:
        self.host, self.port, self.compose = host, port, compose
        self.failed = False
        self.cases: list[tuple[str, list, list, list[str]]] = []  # label, statuses, expected, markers
        self.tokens: list[str] = []

    # --- plumbing -----------------------------------------------------------------------

    def send(self, method: str, path: str, body=None, token: str | None = None,
             key: str | None = None, raw: bytes | None = None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if key is not None:
            headers["Idempotency-Key"] = key
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        conn = http.client.HTTPConnection(self.host, self.port, timeout=30)
        try:
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            payload = resp.read()
            try:
                parsed = json.loads(payload) if payload else None
            except ValueError:
                parsed = None
            return resp.status, parsed
        except OSError as exc:
            return type(exc).__name__, None
        finally:
            conn.close()

    def logs(self, service: str) -> str:
        result = subprocess.run([*self.compose, "logs", "--no-color", service],
                                cwd=REPO, capture_output=True, text=True)
        return result.stdout + result.stderr

    def case(self, label: str, statuses: list, expected: list, markers: list[str]) -> None:
        self.cases.append((label, statuses, expected, markers))

    @staticmethod
    def marker() -> str:
        return "mk" + secrets.token_hex(12)

    # --- fixtures -----------------------------------------------------------------------

    def user(self) -> str:
        email = f"lm.{uuid.uuid4().hex}@example.test"
        status, body = self.send("POST", "/api/auth/register",
                                 {"email": email, "password": PASSWORD, "name": "Marker"})
        assert status == 201, f"register answered {status}"
        self.tokens.append(body["token"])
        return body["token"]

    def shop(self, owner: str, quantity: int, price: int) -> tuple[str, str, str]:
        status, body = self.send("POST", "/api/orgs",
                                 {"name": "Markers", "slug": f"lm-{uuid.uuid4().hex[:16]}"}, owner)
        assert status == 201, f"create org answered {status}"
        org = body["org"]["id"]
        status, body = self.send("POST", f"/api/orgs/{org}/events", {
            "title": "Markers", "timezone": "UTC",
            "starts_at_local": "2030-06-01T19:00", "ends_at_local": "2030-06-01T23:00"}, owner)
        assert status == 201, f"create event answered {status}"
        event = body["event"]["id"]
        status, body = self.send("POST", f"/api/orgs/{org}/events/{event}/ticket-types",
                                 {"name": "GA", "price_cents": price, "quantity": quantity}, owner)
        assert status == 201, f"create ticket type answered {status}"
        tt = body["ticket_type"]["id"]
        status, _ = self.send("POST", f"/api/orgs/{org}/events/{event}/publish", token=owner)
        assert status == 200, f"publish answered {status}"
        return org, event, tt

    def buy(self, buyer: str, event: str, tt: str, qty: int) -> tuple[str, list[dict]]:
        status, body = self.send("POST", f"/api/events/{event}/orders",
                                 {"items": [{"ticket_type_id": tt, "quantity": qty}]},
                                 buyer, key=uuid.uuid4().hex)
        assert status == 201, f"create order answered {status}"
        order = body["order"]["id"]
        if body["order"]["status"] != "paid":
            self.send("POST", f"/api/orders/{order}/pay", {"card_number": GOOD_CARD}, buyer)
        status, body = self.send("GET", f"/api/orders/{order}", token=buyer)
        assert status == 200, f"order read answered {status}"
        return order, body["tickets"]


# --- cases ----------------------------------------------------------------------------------


def refunds(c: Check) -> None:
    owner, buyer = c.user(), c.user()
    org, event, tt = c.shop(owner, quantity=10, price=0)
    order, tickets = c.buy(buyer, event, tt, 3)
    ids = [t["id"] for t in tickets]
    codes = [t["code"] for t in tickets]
    path = f"/api/orgs/{org}/orders/{order}/refunds"

    m_ids = [c.marker(), c.marker()]
    s1, _ = c.send("POST", path, {"ticket_ids": m_ids}, owner, key=uuid.uuid4().hex)
    m_ids_mixed = c.marker()
    s2, _ = c.send("POST", path, {"ticket_ids": [ids[0], m_ids_mixed]}, owner, key=uuid.uuid4().hex)
    c.case("refund: markers as ticket ids (400, 400)", [s1, s2], [400, 400], m_ids + [m_ids_mixed])

    m_field, m_value = c.marker(), c.marker()
    s, _ = c.send("POST", path, {"ticket_ids": ids[:1], m_field: m_value}, owner, key=uuid.uuid4().hex)
    c.case("refund: unknown field name and value (400)", [s], [400], [m_field, m_value])

    m_bad_key = c.marker() + "é"
    s, _ = c.send("POST", path, raw=json.dumps({"ticket_ids": ids[:1]}).encode(), token=owner,
                  key=m_bad_key.encode("utf-8").decode("latin-1"))
    c.case("refund: non-ASCII Idempotency-Key (400)", [s], [400], [m_bad_key[:-1]])

    m_key = c.marker()
    s_ok, _ = c.send("POST", path, {"ticket_ids": ids[:2]}, owner, key=m_key)
    s_replay, _ = c.send("POST", path, {"ticket_ids": list(reversed(ids[:2]))}, owner, key=m_key)
    s_conflict, _ = c.send("POST", path, {"ticket_ids": ids[2:]}, owner, key=m_key)
    s_again, _ = c.send("POST", path, {"ticket_ids": ids[:1]}, owner, key=c.marker())
    c.case("refund: marker key, then replay, conflict, already refunded (201, 201, 409, 409)",
           [s_ok, s_replay, s_conflict, s_again], [201, 201, 409, 409], [m_key] + codes[:2])

    m_order, m_org = c.marker(), c.marker()
    s1, _ = c.send("POST", f"/api/orgs/{org}/orders/{m_order}/refunds", {"ticket_ids": ids}, owner, key="k")
    s2, _ = c.send("POST", f"/api/orgs/{m_org}/orders/{order}/refunds", {"ticket_ids": ids}, owner, key="k")
    c.case("refund: markers as path ids (404, 404)", [s1, s2], [404, 404], [m_order, m_org])

    # A priced order, when the stack can pay it, so a non-zero refund is logged as well.
    _org2, event2, tt2 = c.shop(owner, quantity=2, price=700)
    order2, tickets2 = c.buy(buyer, event2, tt2, 1)
    if tickets2:
        m_key2 = c.marker()
        s, _ = c.send("POST", f"/api/orgs/{_org2}/orders/{order2}/refunds",
                      {"ticket_ids": [tickets2[0]["id"]]}, owner, key=m_key2)
        c.case("refund: priced ticket with marker key (201)", [s], [201], [m_key2, tickets2[0]["code"]])
    else:
        print("N/A   refund: priced ticket (no pay route on this stack)")


def waitlist(c: Check) -> None:
    owner, holder, waiter = c.user(), c.user(), c.user()
    org, event, tt = c.shop(owner, quantity=1, price=0)
    order, tickets = c.buy(holder, event, tt, 1)
    wl = f"/api/events/{event}/ticket-types/{tt}/waitlist"

    m_body = c.marker()
    statuses = [
        c.send("POST", wl, {m_body: m_body}, waiter)[0],
        c.send("GET", wl + "/me", token=waiter)[0],
        c.send("POST", wl, token=waiter)[0],
        c.send("DELETE", wl, {m_body: m_body}, waiter)[0],
        c.send("DELETE", wl, token=waiter)[0],
        c.send("GET", wl + "/me", token=waiter)[0],
    ]
    c.case("waitlist: join (ignored body), position, join again, leave, leave again, position",
           statuses, [201, 200, 409, 204, 404, 404], [m_body])

    m_event, m_tt = c.marker(), c.marker()
    statuses = [
        c.send("POST", f"/api/events/{m_event}/ticket-types/{tt}/waitlist", token=waiter)[0],
        c.send("GET", f"/api/events/{event}/ticket-types/{m_tt}/waitlist/me", token=waiter)[0],
        c.send("DELETE", f"/api/events/{m_event}/ticket-types/{m_tt}/waitlist", token=waiter)[0],
    ]
    c.case("waitlist: markers as path ids (404 x 3)", statuses, [404, 404, 404], [m_event, m_tt])

    # Promotion: the waiter rejoins, the holder's ticket is refunded, the waiter gets it.
    assert c.send("POST", wl, token=waiter)[0] == 201
    s, _ = c.send("POST", f"/api/orgs/{org}/orders/{order}/refunds",
                  {"ticket_ids": [tickets[0]["id"]]}, owner, key=uuid.uuid4().hex)
    promoted_codes: list[str] = []
    status, body = c.send("GET", "/api/me/tickets", token=waiter)
    if status == 200 and body:
        promoted_codes = [t["code"] for t in body.get("items", [])]
    c.case(f"waitlist: refund promotes the waiter (201; {len(promoted_codes)} promoted code(s) counted)",
           [s], [201], [tickets[0]["code"]] + promoted_codes)


def cancel(c: Check) -> None:
    owner, buyer = c.user(), c.user()
    org, event, tt = c.shop(owner, quantity=5, price=0)
    _order, tickets = c.buy(buyer, event, tt, 3)
    m_event, m_body = c.marker(), c.marker()
    statuses = [
        c.send("POST", f"/api/orgs/{org}/events/{m_event}/cancel", token=owner)[0],
        c.send("POST", f"/api/orgs/{org}/events/{event}/cancel", {m_body: m_body}, owner)[0],
        c.send("POST", f"/api/orgs/{org}/events/{event}/cancel", token=owner)[0],
    ]
    c.case("event cancel: marker path id, cancel (ignored body), cancel again (404, 200, 409)",
           statuses, [404, 200, 409], [m_event, m_body] + [t["code"] for t in tickets])


# --- main -----------------------------------------------------------------------------------


def count(text: str, needles: list[str]) -> int:
    return sum(text.count(n) for n in needles if n)


def main() -> int:
    base = os.environ.get("APP_BASE_URL", "").strip()
    raw_compose = os.environ.get("GATEHOUSE_COMPOSE", "").strip()
    if not base or not raw_compose:
        print("refusing to run: set APP_BASE_URL and GATEHOUSE_COMPOSE (no defaults)")
        return 2
    url = urlsplit(base)
    if url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost"} or not url.port:
        print("refusing to run: APP_BASE_URL must be http://127.0.0.1:<port>")
        return 2
    compose = shlex.split(raw_compose)
    if "-p" not in compose or compose[compose.index("-p") + 1] == "gatehouse":
        print("refusing to run: GATEHOUSE_COMPOSE must name a project with -p, never `gatehouse`")
        return 2
    published = subprocess.run([*compose, "port", "api", "8080"], cwd=REPO,
                               capture_output=True, text=True).stdout.strip()
    if not published.endswith(f":{url.port}"):
        print("refusing to run: the compose project does not publish api:8080 on APP_BASE_URL's port")
        return 2

    c = Check(url.hostname, url.port, compose)
    refunds(c)
    waitlist(c)
    cancel(c)
    time.sleep(1.0)  # let every worker flush
    api, db = c.logs("api") + c.logs("migrate"), c.logs("db")

    for label, statuses, expected, markers in c.cases:
        a, d = count(api, markers), count(db, markers)
        ok = statuses == expected and a == 0 and d == 0
        c.failed |= not ok
        print(f"{'PASS' if ok else 'FAIL'}  {label}: statuses {statuses}; "
              f"{len(markers)} marker(s) -> api+migrator={a} db={d}")
    a, d = count(api, c.tokens), count(db, c.tokens)
    ok = a == 0 and d == 0
    c.failed |= not ok
    print(f"{'PASS' if ok else 'FAIL'}  bearer tokens of {len(c.tokens)} fixture user(s): api+migrator={a} db={d}")
    print("all checks passed" if not c.failed else "some checks failed")
    return 1 if c.failed else 0


if __name__ == "__main__":
    sys.exit(main())
