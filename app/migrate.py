"""Apply pending migrations in filename order. Run as `python -m app.migrate`.

A migration is either `NNNN_name.sql` (run as one script) or `NNNN_name.py`
exposing `migrate(conn)`, for changes SQL cannot express (such as recomputing a
Python-defined key). Each file runs in its own transaction and is recorded in
schema_migrations under its file stem.
A session-level advisory lock keeps two migrators from running at once. The
process exits non-zero on any failure, so the API container never starts on a
partial schema.
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Callable
from pathlib import Path

import psycopg

from app.config import ConfigError, load_settings
from app.db import DatabaseUnavailable, MigrationRefused, conninfo_for, connect_with_retry

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
# Arbitrary constant shared by every migrator. It must never change once used.
MIGRATION_LOCK_KEY = 0x67617465

_CREATE_LEDGER = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
)
"""


def migration_files() -> list[Path]:
    """Every .sql and .py migration, in filename order. Two files may not share a stem."""
    files = sorted(
        (p for p in MIGRATIONS_DIR.iterdir() if p.suffix in (".sql", ".py") and p.stem[:1].isdigit()),
        key=lambda p: p.name,
    )
    stems = [p.stem for p in files]
    if len(stems) != len(set(stems)):
        raise MigrationRefused("two migration files share a version number")
    return files


def _load_python_migration(path: Path) -> Callable[[psycopg.Connection], None]:
    spec = importlib.util.spec_from_file_location(f"gatehouse_migration_{path.stem}", path)
    if spec is None or spec.loader is None:
        raise MigrationRefused(f"cannot load migration {path.stem}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.migrate


def _run_one(conn: psycopg.Connection, path: Path) -> None:
    if path.suffix == ".py":
        _load_python_migration(path)(conn)
    else:
        with conn.cursor() as cur:
            # No parameters here, so the file may contain several statements.
            cur.execute(path.read_text(encoding="utf-8"))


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
        for path in migration_files():
            version = path.stem
            if version in recorded:
                continue
            with conn.transaction():
                _run_one(conn, path)
                with conn.cursor() as cur:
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
    except (ConfigError, DatabaseUnavailable, MigrationRefused, psycopg.Error) as exc:
        print(f"migration failed: {exc}", file=sys.stderr)
        return 1
    if applied:
        print(f"applied migrations: {', '.join(applied)}")
    else:
        print("migrations: schema is up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main())
