"""The background expiry sweep: every API worker expires due pending orders every 250 ms.

One event per transaction (global lock order: event FOR SHARE -> that event's due orders in
ascending id, skipping rows another transaction holds -> ticket types ascending), so it never
meets an event-cancel cascade half-way. Pay, order cancel and the create-order pre-step do not
rely on it: they judge expiry themselves under their own locks.

It survives database outages (one sanitized log line when a failure streak starts, one when
it ends; the exception type only, never a message) and stops on its own once the worker's pool
is closed at shutdown.
"""

from __future__ import annotations

import asyncio
import logging

from psycopg_pool import AsyncConnectionPool

from app.inventory import expire_due_orders_of_event
from app.txretry import with_deadlock_retry

INTERVAL_SECONDS = 0.25
EVENTS_PER_TICK = 50
ORDERS_PER_EVENT = 100

log = logging.getLogger("gatehouse.expiry")

_EVENTS_WITH_DUE_ORDERS = """
SELECT DISTINCT event_id FROM orders
WHERE status = 'pending' AND expires_at <= clock_timestamp()
LIMIT %s
"""


async def sweep_once(pool: AsyncConnectionPool) -> int:
    """Expire what is due now, one event per transaction. Returns how many orders expired."""
    async with pool.connection() as conn:
        cur = await conn.execute(_EVENTS_WITH_DUE_ORDERS, (EVENTS_PER_TICK,))
        events = [row[0] for row in await cur.fetchall()]
    expired = 0
    for event_id in events:

        async def one_event(conn, event_id=event_id) -> int:
            async with conn.transaction():
                return await expire_due_orders_of_event(
                    conn, event_id=event_id, limit=ORDERS_PER_EVENT
                )

        expired += await with_deadlock_retry(pool, one_event)
    return expired


async def run_sweep(pool: AsyncConnectionPool) -> None:
    failing = False
    while not pool.closed:
        try:
            await sweep_once(pool)
            if failing:
                log.info("expiry sweep recovered")
                failing = False
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001 - the sweep must outlive any single failure
            if pool.closed:
                return
            if not failing:
                log.warning("expiry sweep failed (%s); retrying", type(exc).__name__)
                failing = True
        try:
            await asyncio.sleep(INTERVAL_SECONDS)
        except asyncio.CancelledError:
            return


def start_expiry_sweep(pool: AsyncConnectionPool) -> asyncio.Task:
    """Lifespan, after the pool is open: start this worker's sweep task."""
    return asyncio.get_running_loop().create_task(run_sweep(pool), name="expiry-sweep")
