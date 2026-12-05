"""Database connection strings, the async connection pool, and the startup wait for Postgres."""

from __future__ import annotations

import time

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg_pool import AsyncConnectionPool

from app.config import DatabaseSettings

CONNECT_TIMEOUT_SECONDS = 5


class DatabaseUnavailable(RuntimeError):
    """Postgres did not accept a connection within the allowed wait."""


class MigrationRefused(RuntimeError):
    """A migration found data it must not change. Its message names ids only, never values."""


def conninfo_for(db: DatabaseSettings) -> str:
    """Build a libpq connection string. The password is read from its file, not from the environment."""
    return make_conninfo(
        **{
            "host": db.host,
            "port": db.port,
            "dbname": db.name,
            "user": db.user,
            "password": db.read_password(),
            "connect_timeout": CONNECT_TIMEOUT_SECONDS,
        }
    )


def create_pool(conninfo: str) -> AsyncConnectionPool:
    """Create a pool that is not yet open. Broken connections are checked and replaced."""
    return AsyncConnectionPool(
        conninfo,
        min_size=2,
        max_size=10,
        open=False,
        check=AsyncConnectionPool.check_connection,
    )


def connect_with_retry(
    conninfo: str,
    *,
    budget_seconds: float = 50.0,
    interval_seconds: float = 1.0,
) -> psycopg.Connection:
    """Connect in autocommit mode, retrying until the budget runs out.

    `docker compose restart` does not honour depends_on, so the migrator must
    tolerate a database that is still starting.
    """
    deadline = time.monotonic() + budget_seconds
    while True:
        try:
            return psycopg.connect(conninfo, autocommit=True)
        except psycopg.OperationalError as exc:
            if time.monotonic() >= deadline:
                # The libpq error text is deliberately not kept: logs carry types only.
                raise DatabaseUnavailable(
                    f"database not reachable within {budget_seconds:.0f}s ({type(exc).__name__})"
                ) from None
            time.sleep(interval_seconds)
