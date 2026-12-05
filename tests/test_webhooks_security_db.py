"""Security audit regressions for the webhook lane that need the stack's database."""

from __future__ import annotations

from tests.http_harness import Request
from tests.webhooks_support import (  # noqa: F401  (require_own_stack is an autouse fixture)
    checked_id, compose_prefix, create_org, create_webhook, psql, register, require_own_stack,
)


def test_finding_24_deleting_a_webhook_blanks_its_stored_secret(local_api):
    compose_prefix()
    owner = register(local_api)
    org = create_org(local_api, owner)
    kept = create_webhook(local_api, owner, org, "https://93.184.215.14/kept", ["order.paid"])
    gone = create_webhook(local_api, owner, org, "https://93.184.215.14/gone", ["order.paid"])
    reply = local_api.send(Request("DELETE", f"/api/orgs/{org}/webhooks/{gone.id}", None, owner.auth))
    assert reply.status == 204
    blank = psql(f"SELECT secret = '' FROM webhooks WHERE id = '{checked_id(gone.id)}'")
    still = psql(f"SELECT secret <> '' FROM webhooks WHERE id = '{checked_id(kept.id)}'")
    assert blank == "t" and still == "t"
    # Responses unchanged: the list shows the live webhook only, as before.
    reply = local_api.send(Request("GET", f"/api/orgs/{org}/webhooks", None, owner.auth))
    assert reply.status == 200
    assert [w["id"] for w in reply.json()["items"]] == [kept.id]
