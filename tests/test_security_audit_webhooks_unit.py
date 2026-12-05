"""Security audit of 5 December 2026, finding 2: bounds on webhook delivery work (unit level).

No database, no network. The claim query itself is exercised by tests/test_webhooks_delivery_db.py.
"""
from __future__ import annotations

import pytest

from app.webhooks import delivery, urlpolicy


def test_an_organization_is_busy_once_it_holds_its_share_of_the_send_slots():
    share = delivery.PER_ORG_IN_FLIGHT
    assert share < delivery.MAX_IN_FLIGHT
    assert delivery.busy_organizations([]) == []
    assert delivery.busy_organizations(["a"] * (share - 1) + ["b"]) == []
    assert delivery.busy_organizations(["a"] * share + ["b"]) == ["a"]
    assert delivery.busy_organizations(["a"] * share + ["b"] * (share + 2) + [""]) == ["a", "b"]


def test_the_claim_skips_busy_organizations_and_takes_turns():
    sql = " ".join(delivery._CLAIM.split())
    assert "w.org_id <> ALL (%s)" in sql
    assert "PARTITION BY org_id" in sql and "ORDER BY turn, next_attempt_at" in sql
    assert "FOR NO KEY UPDATE OF d SKIP LOCKED" in sql
    # busy orgs, candidate window, in-flight orgs and counts, per-org share, limit
    assert sql.count("%s") == 6


def test_delivery_lookups_are_refused_once_every_lookup_slot_is_taken(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(urlpolicy, "resolve_host_blocking",
                        lambda host, port: calls.append(host) or [])
    taken = 0
    try:
        while urlpolicy._DELIVERY_LOOKUPS.acquire(blocking=False):
            taken += 1
        assert taken == urlpolicy.MAX_DELIVERY_LOOKUPS
        with pytest.raises(urlpolicy.ResolutionFailed):
            urlpolicy.resolve_with_timeout("example.test", 443, timeout=0.2)
        assert calls == []           # no thread was started, nothing was looked up
    finally:
        for _ in range(taken):
            urlpolicy._DELIVERY_LOOKUPS.release()
    # With slots free again a lookup runs (and its slot is given back afterwards).
    with pytest.raises(urlpolicy.ResolutionFailed):   # the stub answers "no addresses"
        urlpolicy.resolve_with_timeout("example.test", 443, timeout=1.0)
    assert calls == ["example.test"]
    assert urlpolicy._DELIVERY_LOOKUPS.acquire(blocking=False)
    urlpolicy._DELIVERY_LOOKUPS.release()
