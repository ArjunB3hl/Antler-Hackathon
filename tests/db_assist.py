"""Test helpers: the APP_BASE_URL guard, and running one SQL statement in the stack under test.

The compose command comes from GATEHOUSE_COMPOSE (for example
`docker compose -p myproject -f docker-compose.yml -f my.override.yml`). There is no
default: when it is unset, database-assisted tests are skipped with a clear reason, so
they can never write into a stack other than the one under test. Only values that match
UUID_RE are ever interpolated into SQL.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
SKIP_REASON = "database-assisted: set GATEHOUSE_COMPOSE to the compose command of the stack under test"
NO_BASE_URL = "set APP_BASE_URL to the stack under test (these tests never fall back to port 8080)"


def require_app_base_url() -> None:
    """Call at module level: skip the whole module unless APP_BASE_URL is set explicitly.

    tests/conftest.py falls back to http://127.0.0.1:8080, which may be a stack that must
    not receive writes; a forgotten variable must never send these tests there.
    """
    if not os.environ.get("APP_BASE_URL", "").strip():
        pytest.skip(NO_BASE_URL, allow_module_level=True)


def compose_prefix() -> list[str] | None:
    raw = os.environ.get("GATEHOUSE_COMPOSE", "").strip()
    return shlex.split(raw) if raw else None


def checked(value: str) -> str:
    assert UUID_RE.fullmatch(value)
    return value


@pytest.fixture
def db_sql():
    """`db_sql(statement) -> stdout` (unaligned, tuples only). Skips when GATEHOUSE_COMPOSE is unset."""
    prefix = compose_prefix()
    if prefix is None:
        pytest.skip(SKIP_REASON)

    def run(sql: str) -> str:
        result = subprocess.run(
            [*prefix, "exec", "-T", "db", "psql", "-U", "gatehouse", "-d", "gatehouse",
             "-v", "ON_ERROR_STOP=1", "-qAt", "-c", sql],
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, "psql failed"
        return result.stdout.strip()

    return run


def count_markers(text: str, markers: tuple[str, ...]) -> int:
    """How many times any marker occurs in `text`. Only the count ever leaves this function."""
    return sum(text.count(marker) for marker in markers)


def assert_no_markers(where: str, count: int) -> None:
    """Fail with a sanitized message (a count and a place, never text or markers)."""
    if count:
        pytest.fail(f"{count} forbidden marker occurrence(s) found in {where}", pytrace=False)


@pytest.fixture
def log_marker_count():
    """`log_marker_count(service, markers, since) -> int` for the stack under test.

    The raw log text stays inside this fixture; callers get only a count. Skips when
    GATEHOUSE_COMPOSE is unset.
    """
    prefix = compose_prefix()
    if prefix is None:
        pytest.skip(SKIP_REASON)

    def run(service: str, markers: tuple[str, ...], since: str = "15m") -> int:
        result = subprocess.run(
            [*prefix, "logs", "--no-color", "--since", since, service],
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=60,
        )
        if result.returncode != 0:
            pytest.fail("compose logs failed", pytrace=False)
        return count_markers(result.stdout + result.stderr, markers)

    return run
