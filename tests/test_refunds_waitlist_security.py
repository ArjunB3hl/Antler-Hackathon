"""Security audit regressions for the waitlist (public API only, tiny disposable fixtures).

    APP_BASE_URL=http://127.0.0.1:18088 .venv/bin/python -m pytest -q tests/test_refunds_waitlist_security.py
"""

from __future__ import annotations

import pytest

from tests.http_harness import Request
from tests.refunds_waitlist_support import (
    Shop, User, create_order, line, new_shop, register, require_app_base_url, why,
)

require_app_base_url()


def _send(api, method: str, path: str, user: User, body=None):
    return api.send(Request(method, path, body, user.auth()))


def join(api, shop: Shop, tt: str, user: User):
    return _send(api, "POST", f"/api/events/{shop.event_id}/ticket-types/{tt}/waitlist", user)


def position(api, shop: Shop, tt: str, user: User):
    reply = _send(api, "GET", f"/api/events/{shop.event_id}/ticket-types/{tt}/waitlist/me", user)
    assert reply.status == 200, why(reply)
    return reply.json()["position"]


def hold_last_unit(api, shop: Shop, tt: str, user: User) -> str:
    reply = create_order(api, user, shop.event_id, [line(tt, 1)])
    assert reply.status == 201, why(reply)
    assert reply.json()["order"]["status"] == "pending"
    assert shop.remaining(tt) == 0
    return reply.json()["order"]["id"]


def cancel(api, user: User, order_id: str) -> None:
    reply = _send(api, "POST", f"/api/orders/{order_id}/cancel", user)
    assert reply.status == 200, why(reply)


# --- audit 5: no promotion outside the type's sales window ---------------------------------------

WINDOWS = {
    "ended": {"sales_end": "2020-01-01T00:00:00Z"},
    "not_yet_open": {"sales_start": "2029-01-01T00:00:00Z"},
    "open": None,  # control: today's promotion still happens
}


@pytest.mark.parametrize("window", list(WINDOWS))
def test_audit5_release_outside_the_sales_window_promotes_nobody(local_api, window):
    shop = new_shop(local_api)
    tt = shop.ticket_type(1, price=1000)
    shop.publish()
    holder, waiter = register(local_api), register(local_api)
    order_id = hold_last_unit(local_api, shop, tt, holder)
    assert join(local_api, shop, tt, waiter).status == 201
    if WINDOWS[window] is not None:
        reply = _send(local_api, "PATCH", f"/api/orgs/{shop.org_id}/events/{shop.event_id}/ticket-types/{tt}",
                      shop.owner, WINDOWS[window])
        assert reply.status == 200, why(reply)

    cancel(local_api, holder, order_id)  # releases the unit

    if WINDOWS[window] is None:
        assert shop.remaining(tt) == 0  # the waiter holds it now
        reply = _send(local_api, "GET", f"/api/events/{shop.event_id}/ticket-types/{tt}/waitlist/me", waiter)
        assert reply.status == 404, why(reply)  # promoted: no longer waiting
    else:
        assert shop.remaining(tt) == 1  # back in stock, nobody holds it
        assert position(local_api, shop, tt, waiter) == 1  # still waiting, place kept


# --- audit 6: a release never promotes the releasing order's own user -----------------------------


@pytest.mark.parametrize("with_b", [True, False])
def test_audit6_cancelling_your_own_hold_does_not_promote_you(local_api, with_b):
    shop = new_shop(local_api)
    tt = shop.ticket_type(1, price=1000)
    shop.publish()
    a = register(local_api)
    order_id = hold_last_unit(local_api, shop, tt, a)
    assert join(local_api, shop, tt, a).status == 201  # A waits at position 1 behind their own hold
    b = register(local_api)
    if with_b:
        assert join(local_api, shop, tt, b).status == 201

    cancel(local_api, a, order_id)

    if with_b:
        assert shop.remaining(tt) == 0  # the unit went to B ...
        reply = _send(local_api, "GET", f"/api/events/{shop.event_id}/ticket-types/{tt}/waitlist/me", b)
        assert reply.status == 404, why(reply)  # ... promoted, so no longer waiting
    else:
        assert shop.remaining(tt) == 1  # back in stock
    assert position(local_api, shop, tt, a) == 1  # A was not promoted and keeps the entry
