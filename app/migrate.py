"""Apply pending SQL migrations in filename order. Run as `python -m app.migrate`.

Each file runs in its own transaction and is recorded in schema_migrations.
A session-level advisory lock keeps two migrators from running at once. The
process exits non-zero on any failure, so the API container never starts on a
partial schema.
"""

from __future__ import annotations

import sys
from pathlib import Path

import psycopg

from app.config import ConfigError, load_settings
from app.db import DatabaseUnavailable, conninfo_for, connect_with_retry

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
# Arbitrary constant shared by every migrator. It must never change once used.
MIGRATION_LOCK_KEY = 0x67617465

_CREATE_LEDGER = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
)
"""


def apply_migrations(conn: psycopg.Connection) -> list[str]:
    """Apply every unrecorded migration file and return the names applied, in order."""
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_KEY,))
    try:
        with conn.cursor() as cur:
            cur.execute(_CREATE_LEDGER)
            cur.execute("SELECT version FROM schema_migrations")
            recorded = {row[0] for row in cur.fetchall()}

        applied: list[str] = []
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            version = path.stem
            if version in recorded:
                continue
            sql = path.read_text(encoding="utf-8")
            with conn.transaction():
                with conn.cursor() as cur:
                    # No parameters here, so the file may contain several statements.
                    cur.execute(sql)
                    cur.execute(
                        "INSERT INTO schema_migrations (version) VALUES (%s)", (version,)
                    )
            applied.append(version)
        return applied
    finally:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))


def main() -> int:
    try:
        settings = load_settings()
        conninfo = conninfo_for(settings.database)
        with connect_with_retry(conninfo) as conn:
            applied = apply_migrations(conn)
    except (ConfigError, DatabaseUnavailable, psycopg.Error) as exc:
        print(f"migration failed: {exc}", file=sys.stderr)
        return 1
    if applied:
        print(f"applied migrations: {', '.join(applied)}")
    else:
        print("migrations: schema is up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main())
