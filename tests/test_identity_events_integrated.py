"""Checks that need other areas on the merged tree (Astra's requests after the integration merge):
- an uploaded cover's `cover_url` appears in the org event list, the event detail and the public list;
- a ticket-type quantity PATCH racing REAL order holds never ends with quantity < sold + held,
  and never answers 5xx;
- a removed member gets 404 on every org-scoped read (EVENT-LIST-AUTH, database-assisted).
"""

from __future__ import annotations

import os
import uuid
from http.client import HTTPConnection
from urllib.parse import urlsplit

import pytest

from tests.http_harness import Request
from tests.identity_events_support import (
    add_ticket_type,
    assert_error,
    checked_id,
    create_event,
    create_org,
    db_sql,  # noqa: F401  (fixture)
    publish,
    published_event,
    register,
    send_many,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 248


def put_cover(path: str, user, data: bytes) -> int:
    boundary = f"ie{uuid.uuid4().hex}"
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"c.png\"\r\n"
            f"Content-Type: image/png\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    origin = urlsplit(os.environ["APP_BASE_URL"])
    conn = HTTPConnection(origin.hostname, origin.port, timeout=30)
    try:
        conn.request("PUT", path, body=body, headers={
            **user.auth, "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body))})
        response = conn.getresponse()
        response.read()
        return response.status
    finally:
        conn.close()


def test_cover_url_in_both_event_lists_and_detail(local_api):
    owner = register(local_api)
    org = create_org(local_api, owner)
    plain = published_event(local_api, owner, org["id"], title="No cover")
    event = published_event(local_api, owner, org["id"], title="With cover")
    assert put_cover(f"/api/orgs/{org['id']}/events/{event['id']}/cover", owner, PNG) == 200
    expected = f"/api/events/{event['id']}/cover"

    org_items = local_api.send(Request("GET", f"/api/orgs/{org['id']}/events", headers=owner.auth)).json()["items"]
    public_items = local_api.send(Request("GET", f"/api/events?org={org['slug']}")).json()["items"]
    detail = local_api.send(Request("GET", f"/api/orgs/{org['id']}/events/{event['id']}",
                                    headers=owner.auth)).json()["event"]
    for items in (org_items, public_items):
        by_id = {e["id"]: e for e in items}
        assert by_id[event["id"]]["cover_url"] == expected
        assert by_id[plain["id"]]["cover_url"] is None
    assert detail["cover_url"] == expected
    assert local_api.send(Request("GET", expected)).status == 200


def order_request(user, event_id: str, tt_id: str, quantity: int) -> Request:
    return Request("POST", f"/api/events/{event_id}/orders",
                   {"items": [{"ticket_type_id": tt_id, "quantity": quantity}]},
                   {**user.auth, "Idempotency-Key": uuid.uuid4().hex})


def test_db_assisted_quantity_patch_racing_real_order_holds(local_api, db_sql):
    owner = register(local_api)
    org = create_org(local_api, owner)
    buyers = [register(local_api) for _ in range(4)]
    for _ in range(4):
        event = create_event(local_api, owner, org["id"])
        tt = add_ticket_type(local_api, owner, org["id"], event["id"], quantity=20, max_per_order=10)
        assert publish(local_api, owner, org["id"], event["id"]).status == 200
        path = f"/api/orgs/{org['id']}/events/{event['id']}/ticket-types/{tt['id']}"
        requests = [order_request(b, event["id"], tt["id"], 4) for b in buyers]
        requests.insert(2, Request("PATCH", path, {"quantity": 10}, owner.auth))
        replies = send_many(local_api, requests)
        statuses = [r.status for r in replies]
        assert all(s is not None and s < 500 for s in statuses), statuses
        patch_reply = replies[2]
        assert patch_reply.status in (200, 409)
        if patch_reply.status == 409:
            assert patch_reply.json()["error"]["code"] == "quantity_below_sold"
        assert all(r.status in (201, 409) for i, r in enumerate(replies) if i != 2)
        row = db_sql(f"SELECT quantity, sold, held FROM ticket_types WHERE id = '{checked_id(tt['id'])}'")
        quantity, sold, held = (int(x) for x in row.split("|"))
        assert quantity >= sold + held
        held_by_orders = 4 * sum(1 for i, r in enumerate(replies) if i != 2 and r.status == 201)
        assert sold + held == held_by_orders
        assert quantity == (10 if patch_reply.status == 200 else 20)
        detail = local_api.send(Request("GET", f"/api/orgs/{org['id']}/events/{event['id']}",
                                        headers=owner.auth)).json()
        assert detail["ticket_types"][0]["remaining"] == quantity - sold - held >= 0


def test_db_assisted_removed_member_gets_404_on_org_reads(local_api, db_sql):
    owner = register(local_api)
    org = create_org(local_api, owner)
    event = create_event(local_api, owner, org["id"])
    staff = register(local_api)
    db_sql("INSERT INTO memberships (org_id, user_id, role) "
           f"VALUES ('{checked_id(org['id'])}', '{checked_id(staff.id)}', 'staff')")
    paths = [f"/api/orgs/{org['id']}", f"/api/orgs/{org['id']}/events",
             f"/api/orgs/{org['id']}/events/{event['id']}"]
    for path in paths:
        assert local_api.send(Request("GET", path, headers=staff.auth)).status == 200
    db_sql(f"DELETE FROM memberships WHERE org_id = '{checked_id(org['id'])}' "
           f"AND user_id = '{checked_id(staff.id)}'")
    create_event(local_api, owner, org["id"], title="Created after removal")
    for path in paths:
        assert_error(local_api.send(Request("GET", path, headers=staff.auth)), 404, "not_found")
