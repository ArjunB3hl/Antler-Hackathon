"""Spec pagination rules on both webhook lists: `limit` defaults to 50, and over 100 is 100.

Rows are inserted directly (database-assisted) so 101 of them cost one statement each.
Needs APP_BASE_URL and GATEHOUSE_COMPOSE.
"""

from __future__ import annotations

import uuid

from tests.http_harness import Request
from tests.webhooks_support import (  # noqa: F401  (require_own_stack is an autouse fixture)
    checked_id, create_org, create_webhook, psql, register, require_own_stack,
)

PUBLIC_URL = "https://93.184.215.14/h"


def _page(api, user, path: str) -> dict:
    reply = api.send(Request("GET", path, headers=user.auth))
    assert reply.status == 200
    return reply.json()


def test_webhook_list_defaults_to_50_and_clamps_to_100(local_api):
    owner = register(local_api)
    org = create_org(local_api, owner)
    psql("INSERT INTO webhooks (id, org_id, url, event_types, secret) "
         f"SELECT gen_random_uuid()::text, '{checked_id(org)}', '{PUBLIC_URL}', ARRAY['order.paid'], "
         "gen_random_uuid()::text FROM generate_series(1, 101)")
    default = _page(local_api, owner, f"/api/orgs/{org}/webhooks")
    assert len(default["items"]) == 50 and default["next_cursor"]
    clamped = _page(local_api, owner, f"/api/orgs/{org}/webhooks?limit=1000")
    assert len(clamped["items"]) == 100 and clamped["next_cursor"]
    rest = _page(local_api, owner, f"/api/orgs/{org}/webhooks?limit=100&cursor={clamped['next_cursor']}")
    assert len(rest["items"]) == 1 and rest["next_cursor"] is None
    seen = [i["id"] for i in clamped["items"] + rest["items"]]
    assert len(set(seen)) == 101


def test_deliveries_list_defaults_to_50_and_clamps_to_100(local_api):
    owner = register(local_api)
    org = create_org(local_api, owner)
    hook = create_webhook(local_api, owner, org, PUBLIC_URL, ["order.paid"])
    event_id, delivery_id = str(uuid.uuid4()), str(uuid.uuid4())
    # Inserted as already failed, so the delivery worker leaves it alone.
    psql(
        f"INSERT INTO webhook_events (id, org_id, type, body) VALUES ('{event_id}', '{checked_id(org)}', 'order.paid', '{{}}');"
        f"INSERT INTO webhook_deliveries (id, webhook_id, event_id, status, attempts) VALUES "
        f"('{delivery_id}', '{checked_id(hook.id)}', '{event_id}', 'failed', 5);"
        "INSERT INTO webhook_attempts (id, webhook_id, delivery_id, attempt, status_code) "
        f"SELECT gen_random_uuid()::text, '{hook.id}', '{delivery_id}', n, 500 FROM generate_series(1, 101) n"
    )
    path = f"/api/orgs/{org}/webhooks/{hook.id}/deliveries"
    default = _page(local_api, owner, path)
    assert len(default["items"]) == 50 and default["next_cursor"]
    assert [i["attempt"] for i in default["items"]] == list(range(1, 51))
    clamped = _page(local_api, owner, path + "?limit=500")
    assert len(clamped["items"]) == 100 and clamped["next_cursor"]
