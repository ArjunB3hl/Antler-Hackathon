"""Checkout hardening (security read of c955bc5 + 686fc93), through the public API.

F1: a promo code holding NUL must answer 400 invalid_promo_code, never the generic 500, and
must never reach a bound text parameter. Siblings: every other request string of create-order
that could carry NUL is refused before any query.
F2: seat de-duplication is linear, so one body near the 1 MiB cap with ~100,000 distinct
labels on one line answers promptly instead of stalling a worker's event loop.

Never prints tokens, codes or emails.
"""

from __future__ import annotations

import os
import uuid

from tests.db_assist import require_app_base_url
from tests.http_harness import LocalAPI, Request
from tests.orders_assist import (  # noqa: F401  (shop is a fixture)
    assert_error, line, publish, register, shop,
)
from tests.test_orders_addendum_b import checkout, priced_type, promo, seat_map, seated_type, seats

require_app_base_url()


# --- F1: NUL in promo_code -----------------------------------------------------------------


def test_a_nul_promo_code_is_invalid_promo_code_never_a_500_and_holds_nothing(local_api, shop):
    tt = priced_type(shop, price=1000, quantity=1)
    promo(shop, "SAVE10", discount_value=10)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)
    for code in ("\u0000", "SAVE\u000010", "SAVE10\u0000", "\u0000SAVE10"):
        assert_error(checkout(local_api, buyer, shop, [line(tt)], code=code), 400, "invalid_promo_code")
    # Nothing was held: the only ticket is still for sale, and the real code still redeems.
    reply = checkout(local_api, buyer, shop, [line(tt)], code="save10")
    assert reply.status == 201 and reply.json()["order"]["discount_cents"] == 100


def test_a_nul_promo_code_on_a_stored_key_does_not_break_its_replay(local_api, shop):
    tt = priced_type(shop, price=1000)
    promo(shop, "SAVE10", discount_value=10)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)
    key = uuid.uuid4().hex
    first = checkout(local_api, buyer, shop, [line(tt)], code="SAVE10", key=key)
    assert first.status == 201
    # Same key, NUL code: the 400 comes before the 409 (base precedence, as built).
    assert_error(checkout(local_api, buyer, shop, [line(tt)], code="SAVE\u000010", key=key),
                 400, "invalid_promo_code")
    again = checkout(local_api, buyer, shop, [line(tt)], code="SAVE10", key=key)
    assert again.status == 201 and again.json() == first.json()


def test_other_create_order_strings_with_nul_are_refused_before_any_query(local_api, shop):
    tt = seated_type(shop, ["A1"], price=500)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)
    # A ticket type id, a seat label, the event id in the path: all refused, none a 500.
    assert_error(checkout(local_api, buyer, shop, [{"ticket_type_id": "\u0000", "quantity": 1}]),
                 400, "validation_error")
    assert_error(checkout(local_api, buyer, shop, [seats(tt, "A\u00001")]), 400, "validation_error")
    reply = local_api.send(Request("POST", "/api/events/%00/orders", {"items": [line(tt)]},
                                   buyer.auth(uuid.uuid4().hex)))
    assert_error(reply, 404, "not_found")
    # A lone surrogate in the promo code is refused by the body reader.
    assert_error(checkout(local_api, buyer, shop, [seats(tt, "A1")], code="\ud800SAVE"),
                 400, "validation_error")
    assert seat_map(shop, tt) == {"A1": "available"}


# --- F2: linear seat de-duplication ---------------------------------------------------------

MANY = 100_000


def _labels() -> list[str]:
    return [f"S{i}" for i in range(MANY)]   # 2 to 6 characters, all distinct; body < 1 MiB


def test_one_line_with_100000_distinct_seat_labels_answers_its_400_within_2_seconds(shop):
    tt = seated_type(shop, ["A1", "A2"], price=500)
    publish(shop.api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(shop.api)
    patient = LocalAPI(os.environ["APP_BASE_URL"], timeout=120.0)
    reply = checkout(patient, buyer, shop, [seats(tt, *_labels())])
    # The status it always had: these seats do not exist for the type.
    assert_error(reply, 400, "validation_error")
    assert reply.elapsed_ms < 2000, f"took {reply.elapsed_ms:.0f} ms"
    assert seat_map(shop, tt) == {"A1": "available", "A2": "available"}


def test_a_repeated_label_among_100000_is_still_the_duplicate_seat_400(shop):
    tt = seated_type(shop, ["A1", "A2"], price=500)
    publish(shop.api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(shop.api)
    patient = LocalAPI(os.environ["APP_BASE_URL"], timeout=120.0)
    reply = checkout(patient, buyer, shop, [seats(tt, *_labels(), "s7")])
    assert_error(reply, 400, "validation_error")
    assert "twice" in reply.json()["error"]["message"]
    assert reply.elapsed_ms < 2000, f"took {reply.elapsed_ms:.0f} ms"
    # A small duplicate by case is refused the same way.
    assert_error(checkout(shop.api, buyer, shop, [seats(tt, "A1", "a1")]), 400, "validation_error")

