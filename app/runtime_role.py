"""The API's own PostgreSQL role (hardening A3). Run by the migrator, after the migrations.

The migrator connects as the bootstrap owner (the role that owns every table). After applying
migrations it makes sure the runtime role exists with exactly these properties, on every boot:

- LOGIN; NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS; member of no role;
- CONNECT on this database, USAGE on schema public, SELECT/INSERT/UPDATE/DELETE on every table
  and USAGE/SELECT on every sequence of schema public (schema_migrations excluded), and the same
  through ALTER DEFAULT PRIVILEGES for tables and sequences the owner creates later;
- no CREATE on schema public and no TEMPORARY on the database (revoked from PUBLIC, idempotent).

Password: generated once (secrets.token_hex) into a file on the runtime-secret volume, which only
the migrator writes and the API mounts read-only. Every boot re-asserts the SAME password, so a
restart never invalidates a running API. The plaintext never leaves this process: the statement
that sets it carries only a SCRAM-SHA-256 verifier computed client-side by libpq
(PGconn.encrypt_password), never the password itself, and nothing here logs or raises with a value.
"""

from __future__ import annotations

import os
import re
import secrets
from pathlib import Path

import psycopg
from psycopg import sql

from app.config import ConfigError

ROLE_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")
# Same constant as app.migrate.MIGRATION_LOCK_KEY: role changes serialize with migrations.
LOCK_KEY = 0x67617465


def runtime_settings(env=None) -> tuple[str, Path] | None:
    """(role, password file) from RUNTIME_DATABASE_USER / RUNTIME_DATABASE_PASSWORD_FILE, or None
    when neither is set (a migrator run without a runtime role, e.g. a one-off check)."""
    source = os.environ if env is None else env
    user = (source.get("RUNTIME_DATABASE_USER") or "").strip()
    path = (source.get("RUNTIME_DATABASE_PASSWORD_FILE") or "").strip()
    if not user and not path:
        return None
    if not user or not path:
        raise ConfigError("RUNTIME_DATABASE_USER and RUNTIME_DATABASE_PASSWORD_FILE go together")
    if ROLE_NAME.fullmatch(user) is None:
        raise ConfigError("RUNTIME_DATABASE_USER must be a lowercase identifier")
    return user, Path(path)


def _password(path: Path) -> str:
    """The runtime password, generated on first use. Written atomically with mode 0400."""
    try:
        existing = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        existing = ""
    except OSError:
        raise ConfigError(f"cannot read the runtime password file at {path}") from None
    if existing:
        return existing
    value = secrets.token_hex(32)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(value)
        os.replace(tmp, path)
    except OSError:
        raise ConfigError(f"cannot write the runtime password file at {path}") from None
    return value


def ensure_runtime_role(conn: psycopg.Connection, role: str, password_file: Path) -> bool:
    """Create or re-assert the runtime role and its grants. Returns True if it was created."""
    password = _password(password_file)
    # libpq computes the SCRAM verifier locally; only the verifier is sent to the server.
    verifier = conn.pgconn.encrypt_password(
        password.encode("utf-8"), role.encode("utf-8"), b"scram-sha-256"
    ).decode("ascii")
    del password
    r = sql.Identifier(role)
    attrs = sql.SQL("LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT")
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))
        try:
            with conn.transaction():
                cur.execute("SELECT current_user, current_database()")
                owner, database = cur.fetchone()
                if owner == role:
                    raise ConfigError("the runtime role must differ from the migration owner")
                cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
                created = cur.fetchone() is None
                verb = "CREATE ROLE" if created else "ALTER ROLE"
                cur.execute(sql.SQL("{} {} WITH {} PASSWORD {}").format(
                    sql.SQL(verb), r, attrs, sql.Literal(verifier)))
                # Member of no role (in particular not of the owner).
                cur.execute(
                    "SELECT g.rolname FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid "
                    "JOIN pg_roles u ON u.oid = m.member WHERE u.rolname = %s", (role,))
                for (group,) in cur.fetchall():
                    cur.execute(sql.SQL("REVOKE {} FROM {}").format(sql.Identifier(group), r))
                o, d = sql.Identifier(owner), sql.Identifier(database)
                for statement in (
                    "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
                    "REVOKE TEMPORARY ON DATABASE {d} FROM PUBLIC",
                    "REVOKE ALL ON SCHEMA public FROM {r}",
                    "GRANT CONNECT ON DATABASE {d} TO {r}",
                    "GRANT USAGE ON SCHEMA public TO {r}",
                    "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {r}",
                    "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {r}",
                    "REVOKE ALL ON TABLE schema_migrations FROM {r}",
                    "ALTER DEFAULT PRIVILEGES FOR ROLE {o} IN SCHEMA public "
                    "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {r}",
                    "ALTER DEFAULT PRIVILEGES FOR ROLE {o} IN SCHEMA public "
                    "GRANT USAGE, SELECT ON SEQUENCES TO {r}",
                ):
                    cur.execute(sql.SQL(statement).format(r=r, d=d, o=o))
        finally:
            cur.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
    return created
