"""app.org_reads.member_snapshot (Astra EVENT-LIST-AUTH), without a running stack.

The membership check and the listing must run in ONE read-only REPEATABLE READ transaction
on ONE connection, with the isolation level set first. Under REPEATABLE READ, Postgres
gives every statement of the transaction the snapshot taken at its first query, so a
removal and a new draft that commit after the check are both invisible to the listing.
"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace

import pytest

pytest.importorskip("starlette")
pytest.importorskip("psycopg")

from app.errors import ApiError  # noqa: E402
from app.org_reads import member_snapshot  # noqa: E402
from app.orgs import OWNER_ONLY  # noqa: E402

ORG = "11111111-1111-4111-8111-111111111111"
USER = {"id": "22222222-2222-4222-8222-222222222222"}


class Recorder:
    def __init__(self, role):
        self.role = role
        self.log: list[str] = []
        self.connections = 0
        self.depth = 0

    @contextlib.asynccontextmanager
    async def connection(self):
        self.connections += 1
        rec = self

        class Conn:
            @contextlib.asynccontextmanager
            async def transaction(self):
                rec.depth += 1
                rec.log.append("BEGIN")
                try:
                    yield
                except BaseException:
                    rec.log.append("ROLLBACK")
                    raise
                else:
                    rec.log.append("COMMIT")
                finally:
                    rec.depth -= 1

            async def execute(self, sql, params=None):
                rec.log.append(("in-tx " if rec.depth else "no-tx ") + sql.split()[0] + " " + sql.split()[1])
                role = rec.role

                class Cur:
                    async def fetchone(self):
                        return (role,) if role else None

                return Cur()

        yield Conn()


def run(pool, body, allowed=None):
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(pool=pool)))

    async def scenario():
        kwargs = {} if allowed is None else {"allowed_roles": allowed}
        async with member_snapshot(request, ORG, USER, **kwargs) as (conn, role):
            await body(conn, role)

    asyncio.run(scenario())


def test_check_and_listing_share_one_read_only_snapshot():
    pool = Recorder("staff")
    seen = {}

    async def body(conn, role):
        seen["role"] = role
        await conn.execute("SELECT id FROM events WHERE org_id = %s", (ORG,))

    run(pool, body)
    assert seen["role"] == "staff"
    assert pool.connections == 1
    assert pool.log == [
        "BEGIN",
        "in-tx SET TRANSACTION",  # isolation level first, before any query takes a snapshot
        "in-tx SELECT role",  # require_member
        "in-tx SELECT id",  # the listing, same transaction
        "COMMIT",
    ]


def test_non_member_is_404_before_the_body_runs():
    pool = Recorder(None)
    ran = []

    async def body(conn, role):
        ran.append(True)

    with pytest.raises(ApiError) as info:
        run(pool, body)
    assert info.value.status_code == 404 and not ran
    assert pool.log[-1] == "ROLLBACK"


def test_wrong_role_is_403():
    async def body(conn, role):
        raise AssertionError("must not run")

    with pytest.raises(ApiError) as info:
        run(Recorder("staff"), body, allowed=OWNER_ONLY)
    assert info.value.status_code == 403


def test_errors_inside_the_block_roll_back_and_propagate():
    pool = Recorder("owner")

    async def body(conn, role):
        raise ApiError(400, "validation_error", "bad cursor")

    with pytest.raises(ApiError) as info:
        run(pool, body)
    assert info.value.status_code == 400
    assert pool.log[-1] == "ROLLBACK"
