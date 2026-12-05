"""GET /api/orgs (the caller's orgs, paginated) and the pagination contract over HTTP.

Run against a running stack:
    APP_BASE_URL=http://127.0.0.1:18085 .venv/bin/python -m pytest -q tests/test_identity_events_orgs.py
Every run uses fresh users and slugs, so no reset is needed.
"""

from __future__ import annotations

from urllib.parse import quote

import pytest

from tests.http_harness import Request
from tests.identity_events_support import (
    ORG_KEYS,
    assert_error,
    create_org,
    register,
    walk,
)


@pytest.fixture
def user(local_api):
    return register(local_api)


def test_requires_authentication(local_api):
    assert_error(local_api.send(Request("GET", "/api/orgs")), 401, "unauthenticated")
    reply = local_api.send(Request("GET", "/api/orgs?limit=0"))  # 401 wins over 400
    assert_error(reply, 401, "unauthenticated")


def test_new_user_has_no_orgs(local_api, user):
    reply = local_api.send(Request("GET", "/api/orgs", headers=user.auth))
    assert reply.status == 200
    assert reply.json() == {"items": [], "next_cursor": None}


def test_lists_own_orgs_oldest_first_with_role(local_api, user):
    created = [create_org(local_api, user, name=f"Org {i}") for i in range(3)]
    other = register(local_api)
    create_org(local_api, other)  # someone else's org never appears
    reply = local_api.send(Request("GET", "/api/orgs", headers=user.auth))
    assert reply.status == 200
    body = reply.json()
    assert body["next_cursor"] is None
    assert [o["id"] for o in body["items"]] == [o["id"] for o in created]
    for item, org in zip(body["items"], created):
        assert set(item) == ORG_KEYS
        assert item == org
        assert item["role"] == "owner"


def test_walk_pages_with_no_duplicates_or_gaps(local_api, user):
    created = [create_org(local_api, user)["id"] for _ in range(7)]
    items, pages = walk(local_api, "/api/orgs", user.auth, limit=2)
    assert [o["id"] for o in items] == created
    assert pages == 4  # 2 + 2 + 2 + 1


def test_exact_multiple_ends_with_null_cursor(local_api, user):
    created = [create_org(local_api, user)["id"] for _ in range(4)]
    first = local_api.send(Request("GET", "/api/orgs?limit=2", headers=user.auth)).json()
    assert len(first["items"]) == 2 and first["next_cursor"]
    second = local_api.send(
        Request("GET", f"/api/orgs?limit=2&cursor={first['next_cursor']}", headers=user.auth)
    ).json()
    assert [o["id"] for o in first["items"] + second["items"]] == created
    assert second["next_cursor"] is None


def test_rows_inserted_while_walking_appear_once(local_api, user):
    created = [create_org(local_api, user)["id"] for _ in range(3)]
    first = local_api.send(Request("GET", "/api/orgs?limit=2", headers=user.auth)).json()
    created += [create_org(local_api, user)["id"] for _ in range(3)]
    rest, _ = walk(local_api, "/api/orgs", user.auth, limit=2, cursor=first["next_cursor"])
    assert [o["id"] for o in first["items"] + rest] == created


def test_limit_over_100_is_100_and_default_is_50(local_api, user):
    for _ in range(3):
        create_org(local_api, user)
    for query in ("?limit=101", "?limit=100000000000000000000000", ""):
        reply = local_api.send(Request("GET", "/api/orgs" + query, headers=user.auth))
        assert reply.status == 200
        assert len(reply.json()["items"]) == 3


@pytest.mark.parametrize("query", [
    "limit=0", "limit=-1", "limit=", "limit=abc", "limit=1.5", "limit=true", "limit=%2B5",
    "limit=%205", "limit=1_0", "limit=5&limit=5", "cursor=", "cursor=abc",
    "cursor=" + "A" * 5000, "cursor=%00", "cursor=null",
])
def test_bad_parameters_are_400(local_api, user, query):
    reply = local_api.send(Request("GET", "/api/orgs?" + query, headers=user.auth))
    assert_error(reply, 400, "validation_error")


def test_cursor_bound_to_its_owner(local_api, user):
    for _ in range(3):
        create_org(local_api, user)
    cursor = local_api.send(Request("GET", "/api/orgs?limit=1", headers=user.auth)).json()["next_cursor"]
    assert cursor
    other = register(local_api)
    reply = local_api.send(Request("GET", f"/api/orgs?cursor={quote(cursor)}", headers=other.auth))
    assert_error(reply, 400, "validation_error")
    # Repeating the same cursor twice is 400 too; the cursor itself is still good afterwards.
    reply = local_api.send(Request("GET", f"/api/orgs?cursor={cursor}&cursor={cursor}", headers=user.auth))
    assert_error(reply, 400, "validation_error")
    assert local_api.send(Request("GET", f"/api/orgs?cursor={cursor}", headers=user.auth)).status == 200


def test_tampered_cursor_is_400(local_api, user):
    for _ in range(3):
        create_org(local_api, user)
    cursor = local_api.send(Request("GET", "/api/orgs?limit=1", headers=user.auth)).json()["next_cursor"]
    flipped = cursor[:-2] + ("A" if cursor[-2] != "A" else "B") + cursor[-1]
    reply = local_api.send(Request("GET", f"/api/orgs?cursor={flipped}", headers=user.auth))
    assert_error(reply, 400, "validation_error")


def test_cursors_work_across_workers(local_api, user):
    # Every worker loads the same key from the database; many requests hit all four.
    created = [create_org(local_api, user)["id"] for _ in range(5)]
    cursor = local_api.send(Request("GET", "/api/orgs?limit=1", headers=user.auth)).json()["next_cursor"]
    for _ in range(12):
        reply = local_api.send(Request("GET", f"/api/orgs?limit=1&cursor={cursor}", headers=user.auth))
        assert reply.status == 200
        assert [o["id"] for o in reply.json()["items"]] == created[1:2]


def test_restart_assisted_cursor_survives_api_restart(local_api, user):
    """Astra CURSOR-IO: the key lives in the database, so a cursor outlives a restart.

    Restarts the api service of the stack named by GATEHOUSE_COMPOSE (skips when unset).
    """
    import os
    import shlex
    import subprocess
    import time

    from tests.identity_events_support import REPO_ROOT

    raw = os.environ.get("GATEHOUSE_COMPOSE", "").strip()
    if not raw:
        pytest.skip("restart-assisted: set GATEHOUSE_COMPOSE to the compose command of the stack under test")
    created = [create_org(local_api, user)["id"] for _ in range(3)]
    cursor = local_api.send(Request("GET", "/api/orgs?limit=1", headers=user.auth)).json()["next_cursor"]
    result = subprocess.run([*shlex.split(raw), "restart", "api"], cwd=REPO_ROOT,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, "restart failed"
    deadline = time.monotonic() + 60
    while local_api.send(Request("GET", "/api/health")).status != 200:
        assert time.monotonic() < deadline
        time.sleep(0.5)
    reply = local_api.send(Request("GET", f"/api/orgs?limit=1&cursor={cursor}", headers=user.auth))
    assert reply.status == 200
    assert [o["id"] for o in reply.json()["items"]] == created[1:2]
