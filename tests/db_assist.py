"""Database-assisted test helper: run one SQL statement in the stack under test.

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
