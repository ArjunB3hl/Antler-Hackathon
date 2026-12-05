"""Security audit 2: fair claiming, checked against the real claim statement in Postgres.

All rows are written inside one transaction that is rolled back, so the stack's own delivery
workers never see them (they are uncommitted) and nothing is left behind.
"""

from __future__ import annotations

from tests.webhooks_support import (  # noqa: F401  (require_own_stack is an autouse fixture)
    compose_prefix, create_org, register, require_own_stack, run_in_api,
)

SCRIPT = '''
from app.webhooks import delivery

async def main():
    a, b = PARAMS["a"], PARAMS["b"]
    out = {}
    async with await psycopg.AsyncConnection.connect(CONNINFO) as conn:
        async with conn.transaction(force_rollback=True):
            await conn.execute(
                "INSERT INTO webhooks (id, org_id, url, event_types, secret) VALUES "
                "(gen_random_uuid()::text, %s, 'https://example.invalid/a', ARRAY['order.paid'], 'x'), "
                "(gen_random_uuid()::text, %s, 'https://example.invalid/b', ARRAY['order.paid'], 'x')",
                (a, b))
            backlog = delivery.MAX_IN_FLIGHT * delivery.CLAIM_WINDOW_FACTOR + 50
            for org, n, base in ((a, backlog, "2000-01-01"), (b, 1, "2000-01-02")):
                await conn.execute(
                    "WITH ev AS (INSERT INTO webhook_events (id, org_id, type, body) "
                    "  SELECT gen_random_uuid()::text, %s, 'order.paid', '{}' FROM generate_series(1, %s) "
                    "  RETURNING id) "
                    "INSERT INTO webhook_deliveries (webhook_id, event_id, id, next_attempt_at) "
                    "SELECT w.id, ev.id, gen_random_uuid()::text, %s::timestamptz "
                    "FROM ev, webhooks w WHERE w.org_id = %s",
                    (org, n, base, org))
            first = await delivery.claim_on(conn, 16, [])
            counts = delivery.in_flight_counts(c.org_id for c in first)
            busy = delivery.busy_organizations(c.org_id for c in first)
            second = await delivery.claim_on(conn, 16, busy, counts)
            third = await delivery.claim_on(conn, 16, [], {a: 2})
            fourth = await delivery.claim_on(conn, 2, [], {a: 2})
            ours = {a, b}
            out = {
                "first": sorted(c.org_id for c in first if c.org_id in ours),
                "second": sorted(c.org_id for c in second if c.org_id in ours),
                "third_a": sum(1 for c in third if c.org_id == a),
                "fourth_a": sum(1 for c in fourth if c.org_id == a),
                "per_org": delivery.PER_ORG_IN_FLIGHT,
            }
    print(json.dumps(out))

asyncio.run(main())
'''


def test_a_backlogged_org_cannot_keep_another_orgs_delivery_from_being_claimed(local_api):
    compose_prefix()
    owner = register(local_api)
    a, b = create_org(local_api, owner), create_org(local_api, owner)
    out = run_in_api(SCRIPT, {"a": a, "b": b})
    cap = out["per_org"]
    # First claim: the backlog fills the candidate window, but org A gets at most its share.
    assert out["first"].count(a) <= cap
    # A now holds its share, so the next claim skips it and reaches B's single delivery.
    assert out["second"].count(b) == 1
    assert out["second"].count(a) <= cap
    assert out["first"].count(a) + out["second"].count(a) <= cap
    # An org already sending 2 gets at most cap - 2 more in one claim.
    assert out["third_a"] <= cap - 2
    # With only 2 free slots, an org with 2 in flight (under its cap) still gets 2 more.
    assert out["fourth_a"] == 2
