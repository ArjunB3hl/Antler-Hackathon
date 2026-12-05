"""Retry a whole transaction when Postgres aborts it as a deadlock victim or for serialization.

The global lock order (idempotency advisory lock -> organization -> membership -> event ->
order -> ticket types in ascending id -> tickets) should make deadlocks impossible; this is
the backstop so that, if one ever happens, the client never sees a 5xx for it. Postgres
rolls the victim back completely, so running the same function again on a fresh connection
is safe. After the last attempt the error propagates (a 500 with the fixed body).
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from typing import TypeVar

from psycopg import AsyncConnection
from psycopg.errors import DeadlockDetected, SerializationFailure

T = TypeVar("T")
ATTEMPTS = 4


async def with_deadlock_retry(pool, work: Callable[[AsyncConnection], Awaitable[T]]) -> T:
    """`work(conn)` must run its own `conn.transaction()` and have no effect outside it."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            async with pool.connection() as conn:
                return await work(conn)
        except (DeadlockDetected, SerializationFailure):
            if attempt == ATTEMPTS:
                raise
            await asyncio.sleep(random.uniform(0.005, 0.02) * attempt)
    raise AssertionError("unreachable")
