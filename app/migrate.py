"""Apply pending migrations in filename order. Run as `python -m app.migrate`.

A migration is either `NNNN_name.sql` (run as one script) or `NNNN_name.py`
exposing `migrate(conn)`, for changes SQL cannot express (such as recomputing a
Python-defined key). Each file runs in its own transaction and is recorded in
schema_migrations under its file stem.

Failure output never includes exception text, SQL statements, DETAIL lines or
the connection string: only a fixed category, the migration version, the
exception type and, for database errors, the SQLSTATE. The one exception is
MigrationRefused, whose message is written by the migration and names ids only.
A session-level advisory lock keeps two migrators from running at once. The
process exits non-zero on any failure, so the API container never starts on a
partial schema.
"""

from __future__ import annotations

import importlib.util
import logging.config
import sys
from collections.abc import Callable
from pathlib import Path

import psycopg

from app.config import ConfigError, load_settings
from app.db import DatabaseUnavailable, MigrationRefused, conninfo_for, connect_with_retry
from app.logging_setup import LOGGING_CONFIG, escape_text
from app.runtime_role import ensure_runtime_role, runtime_settings

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
# Arbitrary constant shared by every migrator. It must never change once used.
MIGRATION_LOCK_KEY = 0x67617465

_CREATE_LEDGER = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
)
"""


class MigrationFailed(Exception):
    """A migration file raised. Carries the version and the original exception."""

    def __init__(self, version: str, cause: BaseException) -> None:
        super().__init__(version)
        self.version = version
        self.cause = cause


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
            try:
                with conn.transaction():
                    _run_one(conn, path)
                    with conn.cursor() as cur:
                        cur.execute(
                            "INSERT INTO schema_migrations (version) VALUES (%s)", (version,)
                        )
            except MigrationRefused:
                raise
            except Exception as exc:
                raise MigrationFailed(version, exc) from None
            applied.append(version)
        return applied
    finally:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))


def _sqlstate(exc: BaseException) -> str:
    state = getattr(exc, "sqlstate", None) if isinstance(exc, psycopg.Error) else None
    return f" sqlstate={state}" if state else ""


def describe_failure(exc: BaseException) -> str:
    """One line for stderr: category, version, type, SQLSTATE. Never str(exc) of a foreign error."""
    if isinstance(exc, MigrationFailed):
        cause = exc.cause
        return (
            f"migration failed: category=migration_error version={exc.version} "
            f"type={type(cause).__name__}{_sqlstate(cause)}"
        )
    if isinstance(exc, MigrationRefused):
        # Written by our own migrations: a count and user ids, never emails or keys.
        return f"migration failed: category=refused detail={exc}"
    if isinstance(exc, ConfigError):
        return "migration failed: category=configuration type=ConfigError"
    if isinstance(exc, DatabaseUnavailable):
        return "migration failed: category=database_unreachable type=DatabaseUnavailable"
    if isinstance(exc, psycopg.Error):
        return f"migration failed: category=database_error type={type(exc).__name__}{_sqlstate(exc)}"
    return f"migration failed: category=unexpected type={type(exc).__name__}"


def main() -> int:
    # Same sanitizing log configuration as the server, so any record the database
    # driver emits during migration is replaced by a fixed message.
    logging.config.dictConfig(LOGGING_CONFIG)
    try:
        settings = load_settings()
        runtime = runtime_settings()
        conninfo = conninfo_for(settings.database)
        with connect_with_retry(conninfo) as conn:
            applied = apply_migrations(conn)
            # Hardening A3: after the migrations, on every boot, re-assert the API's own role.
            created = ensure_runtime_role(conn, *runtime) if runtime is not None else None
    except Exception as exc:
        print(escape_text(describe_failure(exc)), file=sys.stderr)
        return 1
    if applied:
        print(f"applied migrations: {', '.join(applied)}")
    else:
        print("migrations: schema is up to date")
    if created is not None:
        print(f"runtime role {runtime[0]}: {'created' if created else 'present'}, grants applied")
    return 0


if __name__ == "__main__":
    sys.exit(main())
