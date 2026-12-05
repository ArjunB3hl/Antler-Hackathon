"""Hardening A3: the API runs as its own PostgreSQL role, which can read and write rows but not
change the schema. Database-assisted (GATEHOUSE_PSQL, which connects as the owner role); skips
when it is unset. No password or secret is read or printed."""

from __future__ import annotations

import pytest

from tests.http_harness import Request
from tests.identity_events_support import db_sql  # noqa: F401  (fixture)

RUNTIME = "gatehouse_app"


def test_db_assisted_api_connections_use_the_runtime_role(local_api, db_sql):
    assert local_api.send(Request("GET", "/api/events")).status == 200  # the API has connected
    users = db_sql(
        "SELECT string_agg(DISTINCT usename, ',') FROM pg_stat_activity WHERE datname = current_database() "
        "AND backend_type = 'client backend' AND pid <> pg_backend_pid() AND application_name <> 'psql'"
    )
    assert users == RUNTIME


def test_db_assisted_runtime_role_attributes_and_ownership(db_sql):
    attrs = db_sql(
        "SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls "
        f"FROM pg_roles WHERE rolname = '{RUNTIME}'"
    )
    assert attrs == "t|f|f|f|f|f"
    assert db_sql("SELECT count(*) FROM pg_auth_members m JOIN pg_roles u ON u.oid = m.member "
                  f"WHERE u.rolname = '{RUNTIME}'") == "0"  # member of no role
    owned = db_sql("SELECT count(*) FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner "
                   f"WHERE r.rolname = '{RUNTIME}'")
    assert owned == "0"


def test_db_assisted_runtime_role_has_dml_but_no_ddl(db_sql):
    privs = db_sql(
        f"SELECT has_schema_privilege('{RUNTIME}', 'public', 'CREATE'), "
        f"has_schema_privilege('{RUNTIME}', 'public', 'USAGE'), "
        f"has_database_privilege('{RUNTIME}', current_database(), 'TEMPORARY'), "
        f"has_database_privilege('{RUNTIME}', current_database(), 'CREATE'), "
        f"has_table_privilege('{RUNTIME}', 'schema_migrations', 'SELECT'), "
        f"has_table_privilege('{RUNTIME}', 'ledger_entries', 'TRUNCATE')"
    )
    assert privs == "f|t|f|f|f|f"
    missing = db_sql(
        "SELECT count(*) FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' "
        f"AND c.relname <> 'schema_migrations' AND NOT has_table_privilege('{RUNTIME}', c.oid, "
        "'SELECT,INSERT,UPDATE,DELETE')"
    )
    assert missing == "0"


@pytest.mark.parametrize("ddl", [
    "CREATE TABLE a3_probe (x int)",
    "ALTER TABLE users ADD COLUMN a3_probe int",
    "DROP TABLE app_secrets",
    "CREATE TEMP TABLE a3_probe (x int)",
    "TRUNCATE ledger_entries",
])
def test_db_assisted_runtime_role_is_refused_ddl(db_sql, ddl):
    """SET LOCAL ROLE gives this session exactly the runtime role's privileges, and the transaction
    always rolls back. A DDL that succeeds raises, so psql fails and so does this test; a refusal
    (SQLSTATE 42501 insufficient_privilege) is caught and reported as `refused`."""
    out = db_sql(
        "BEGIN; SET LOCAL ROLE gatehouse_app; "
        f"DO $$ BEGIN EXECUTE '{ddl}'; RAISE EXCEPTION 'a3 probe: DDL was allowed'; "
        "EXCEPTION WHEN insufficient_privilege THEN NULL; END $$; "
        "SELECT 'refused'; ROLLBACK;"
    )
    assert out.splitlines()[-1] == "refused"
