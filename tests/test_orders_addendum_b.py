"""Addendum B checkout: promo codes, seats, fees and tax, through the public API.

Promo codes, seated ticket types, fees and tax are set up through the organizer routes
(identity-events). Tests named `test_db_assisted_*` also use GATEHOUSE_COMPOSE to make an
order due or read a stored fingerprint. Never prints tokens, codes or emails.
"""

from __future__ import annotations

import hashlib
import json
import uuid

from app.pricing import quote_unit
from tests.db_assist import checked, db_sql, require_app_base_url  # noqa: F401  (db_sql is a fixture)
from tests.http_harness import Request
from tests.orders_assist import (  # noqa: F401  (shop is a fixture)
    TICKET_KEYS, User, assert_error, expire_now, holds_reconcile, line, order, publish, register,
    send_many, shop,
)

require_app_base_url()

SUCCESS = "4242424242424242"


# --- setup through the organizer routes ------------------------------------------------------


def set_tax(shop, bps: int) -> None:
    reply = shop.api.send(Request("PATCH", f"/api/orgs/{shop.org_id}/events/{shop.event_id}",
                                  {"tax_rate_bps": bps}, shop.owner.auth()))
    assert reply.status == 200, reply.status


def priced_type(shop, *, price: int, fee: int = 0, quantity: int = 50) -> str:
    return shop.ticket_type(quantity, price, fee_cents=fee)


def seated_type(shop, labels: list[str], *, price: int = 1000, fee: int = 0) -> str:
    reply = shop.api.send(Request(
        "POST", f"/api/orgs/{shop.org_id}/events/{shop.event_id}/ticket-types",
        {"name": "Seated", "price_cents": price, "seats": labels, "fee_cents": fee},
        shop.owner.auth()))
    assert reply.status == 201, reply.status
    return reply.json()["ticket_type"]["id"]


def promo(shop, code: str, **extra) -> str:
    body = {"code": code, "discount_type": "percent", "discount_value": 50, **extra}
    reply = shop.api.send(Request("POST", f"/api/orgs/{shop.org_id}/events/{shop.event_id}/promo-codes",
                                  body, shop.owner.auth()))
    assert reply.status == 201, reply.status
    return reply.json()["promo_code"]["id"]


def promo_redemptions(shop, promo_id: str) -> int:
    reply = shop.api.send(Request(
        "GET", f"/api/orgs/{shop.org_id}/events/{shop.event_id}/promo-codes?limit=200",
        headers=shop.owner.auth()))
    assert reply.status == 200
    (found,) = [p for p in reply.json()["items"] if p["id"] == promo_id]
    return found["redemptions"]


def seat_map(shop, tt: str) -> dict[str, str]:
    reply = shop.api.send(Request("GET", f"/api/events/{shop.event_id}/ticket-types/{tt}/seats?limit=200"))
    assert reply.status == 200
    return {s["label"]: s["status"] for s in reply.json()["items"]}


def checkout(api, user: User, shop, lines: list, *, code: str | None = None, key: str | None = None):
    body: dict = {"items": lines}
    if code is not None:
        body["promo_code"] = code
    return api.send(Request("POST", f"/api/events/{shop.event_id}/orders", body,
                            user.auth(key or uuid.uuid4().hex)))


def seats(tt: str, *labels: str) -> dict:
    return {"ticket_type_id": tt, "seats": list(labels)}


def pay(api, user: User, order_id: str):
    return api.send(Request("POST", f"/api/orders/{order_id}/pay", {"card_number": SUCCESS}, user.auth()))


def cancel(api, user: User, order_id: str):
    return api.send(Request("POST", f"/api/orders/{order_id}/cancel", None, user.auth()))


def get_order(api, user: User, order_id: str):
    reply = api.send(Request("GET", f"/api/orders/{order_id}", headers=user.auth()))
    assert reply.status == 200
    return reply.json()


def ledger(shop) -> dict:
    reply = shop.api.send(Request("GET", f"/api/orgs/{shop.org_id}/ledger?limit=200", headers=shop.owner.auth()))
    assert reply.status == 200
    return reply.json()


# --- checkpoint 1: prices ------------------------------------------------------------------


def test_the_addendum_example_charges_556_and_the_ledger_splits_fee_and_tax(local_api, shop):
    set_tax(shop, 1000)
    tt = priced_type(shop, price=1001, fee=4)
    promo(shop, "HALF", discount_value=50)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)

    reply = checkout(local_api, buyer, shop, [line(tt)], code="half")  # matched case-insensitively
    assert reply.status == 201
    o = reply.json()["order"]
    assert (o["subtotal_cents"], o["discount_cents"], o["fees_cents"], o["tax_cents"], o["total_cents"]) == (
        1001, 500, 4, 51, 556)
    assert o["promo_code"] == "HALF" and o["status"] == "pending"
    (it,) = o["items"]
    assert (it["unit_price_cents"], it["unit_discount_cents"], it["unit_fee_cents"], it["unit_tax_cents"]) == (
        1001, 500, 4, 51)

    paid = pay(local_api, buyer, o["id"])
    assert paid.status == 200
    body = paid.json()
    assert body["order"]["total_cents"] == 556 and body["order"]["status"] == "paid"
    (ticket,) = body["tickets"]
    assert set(ticket) == TICKET_KEYS
    assert (ticket["price_cents"], ticket["price_paid_cents"], ticket["fee_cents"], ticket["tax_cents"]) == (
        1001, 501, 4, 51)
    assert ticket["seat"] is None

    led = ledger(shop)
    (entry,) = [e for e in led["items"] if e["order_id"] == o["id"]]
    assert entry["amount_cents"] == 556 and "fee_cents" not in entry and "tax_cents" not in entry
    assert led["summary"]["gross_cents"] == 556
    assert (led["summary"]["fees_cents"], led["summary"]["tax_cents"]) == (4, 51)


def test_a_multi_unit_order_is_priced_per_ticket_and_only_eligible_types_are_discounted(local_api, shop):
    set_tax(shop, 1300)
    a = priced_type(shop, price=999, fee=100)
    b = priced_type(shop, price=505, fee=0)
    promo(shop, "AONLY", discount_value=33, ticket_type_ids=[a])
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)

    qa = quote_unit(price_cents=999, fee_cents=100, tax_rate_bps=1300, discount_type="percent", discount_value=33)
    qb = quote_unit(price_cents=505, fee_cents=0, tax_rate_bps=1300, eligible=False)
    assert (qa.discount_cents, qa.tax_cents, qb.discount_cents, qb.tax_cents) == (329, 100, 0, 66)

    reply = checkout(local_api, buyer, shop, [line(b, 2), line(a, 3)], code="AONLY")
    assert reply.status == 201
    o = reply.json()["order"]
    by_type = {i["ticket_type_id"]: i for i in o["items"]}
    assert (by_type[a]["quantity"], by_type[a]["unit_discount_cents"], by_type[a]["unit_fee_cents"],
            by_type[a]["unit_tax_cents"]) == (3, 329, 100, 100)
    assert (by_type[b]["quantity"], by_type[b]["unit_discount_cents"], by_type[b]["unit_fee_cents"],
            by_type[b]["unit_tax_cents"]) == (2, 0, 0, 66)
    assert o["subtotal_cents"] == 3 * 999 + 2 * 505
    assert o["discount_cents"] == 3 * 329
    assert o["fees_cents"] == 3 * 100
    assert o["tax_cents"] == 3 * qa.tax_cents + 2 * qb.tax_cents
    assert o["total_cents"] == 3 * qa.total_cents + 2 * qb.total_cents
    assert o["total_cents"] == o["subtotal_cents"] - o["discount_cents"] + o["fees_cents"] + o["tax_cents"]

    body = pay(local_api, buyer, o["id"]).json()
    assert sum(t["price_paid_cents"] + t["fee_cents"] + t["tax_cents"] for t in body["tickets"]) == o["total_cents"]
    led = ledger(shop)
    assert led["summary"]["fees_cents"] == o["fees_cents"] and led["summary"]["tax_cents"] == o["tax_cents"]


def test_changing_price_fee_or_tax_after_checkout_does_not_change_the_charge(local_api, shop):
    set_tax(shop, 1000)
    tt = priced_type(shop, price=2000, fee=150)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)
    o = checkout(local_api, buyer, shop, [line(tt, 2)]).json()["order"]
    expected = 2 * quote_unit(price_cents=2000, fee_cents=150, tax_rate_bps=1000).total_cents
    assert o["total_cents"] == expected

    base = f"/api/orgs/{shop.org_id}/events/{shop.event_id}"
    assert local_api.send(Request("PATCH", f"{base}/ticket-types/{tt}", {"price_cents": 9000, "fee_cents": 900},
                                  shop.owner.auth())).status == 200
    set_tax(shop, 2500)

    assert get_order(local_api, buyer, o["id"])["order"]["total_cents"] == expected
    body = pay(local_api, buyer, o["id"]).json()
    assert body["order"]["total_cents"] == expected
    assert {(t["price_paid_cents"], t["fee_cents"]) for t in body["tickets"]} == {(2000, 150)}
    (entry,) = [e for e in ledger(shop)["items"] if e["order_id"] == o["id"]]
    assert entry["amount_cents"] == expected


# --- checkpoint 2: races -------------------------------------------------------------------


def test_two_buyers_racing_for_the_same_seat_one_wins_one_gets_seat_unavailable(local_api, shop):
    tt = seated_type(shop, ["A1", "A2", "A3"])
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    u1, u2 = register(local_api), register(local_api)
    path = f"/api/events/{shop.event_id}/orders"
    replies = send_many(local_api, [
        Request("POST", path, {"items": [seats(tt, "A1")]}, u.auth(uuid.uuid4().hex)) for u in (u1, u2)
    ])
    assert sorted(r.status for r in replies) == [201, 409]
    (loser,) = [r for r in replies if r.status == 409]
    assert_error(loser, 409, "seat_unavailable")
    (winner,) = [r for r in replies if r.status == 201]
    assert winner.json()["order"]["items"][0]["seats"] == ["A1"]
    assert seat_map(shop, tt) == {"A1": "held", "A2": "available", "A3": "available"}
    assert shop.remaining(tt) == 2


def test_db_assisted_last_redemption_race_with_different_seats_one_wins(local_api, shop, db_sql):
    tt = seated_type(shop, ["A1", "A2", "A3"])
    pid = promo(shop, "LASTONE", max_redemptions=1)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    u1, u2 = register(local_api), register(local_api)
    path = f"/api/events/{shop.event_id}/orders"
    replies = send_many(local_api, [
        Request("POST", path, {"items": [seats(tt, label)], "promo_code": "LASTONE"}, u.auth(uuid.uuid4().hex))
        for u, label in ((u1, "A1"), (u2, "A2"))
    ])
    assert sorted(r.status for r in replies) == [201, 409]
    (loser,) = [r for r in replies if r.status == 409]
    assert_error(loser, 409, "promo_code_exhausted")
    assert promo_redemptions(shop, pid) == 1
    held = [label for label, status in seat_map(shop, tt).items() if status == "held"]
    assert len(held) == 1  # the loser's seat was never taken
    assert holds_reconcile(db_sql, tt)


def test_the_same_buyer_with_two_keys_gets_promo_code_already_used(local_api, shop):
    tt = priced_type(shop, price=1000)
    pid = promo(shop, "ONCEEACH")
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)
    assert checkout(local_api, buyer, shop, [line(tt)], code="ONCEEACH").status == 201
    assert_error(checkout(local_api, buyer, shop, [line(tt)], code="onceeach"), 409, "promo_code_already_used")
    assert promo_redemptions(shop, pid) == 1
    assert checkout(local_api, register(local_api), shop, [line(tt)], code="ONCEEACH").status == 201


def test_a_replay_with_reordered_seats_returns_the_same_order_and_redeems_once(local_api, shop):
    tt = seated_type(shop, ["A1", "A2", "A3"])
    pid = promo(shop, "REPLAY")
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)
    key = uuid.uuid4().hex
    first = checkout(local_api, buyer, shop, [seats(tt, "A2", "a1")], code="replay", key=key)
    assert first.status == 201
    again = checkout(local_api, buyer, shop, [seats(tt, "a2"), seats(tt, "A1")], code="REPLAY", key=key)
    assert again.status == 201 and again.json() == first.json()
    assert first.json()["order"]["items"][0]["seats"] == ["A1", "A2"]  # seat order, labels as created
    assert promo_redemptions(shop, pid) == 1
    # A different basket under the same key is a conflict, not a replay.
    assert_error(checkout(local_api, buyer, shop, [seats(tt, "A3")], code="REPLAY", key=key),
                 409, "idempotency_conflict")


# --- checkpoint 3: release -----------------------------------------------------------------


def test_an_unpaid_cancel_frees_the_seat_and_the_redemption(local_api, shop):
    tt = seated_type(shop, ["A1", "A2"])
    pid = promo(shop, "COMEBACK", max_redemptions=1)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)
    o = checkout(local_api, buyer, shop, [seats(tt, "A1")], code="COMEBACK").json()["order"]
    assert promo_redemptions(shop, pid) == 1 and seat_map(shop, tt)["A1"] == "held"

    assert cancel(local_api, buyer, o["id"]).status == 200
    assert promo_redemptions(shop, pid) == 0
    assert seat_map(shop, tt)["A1"] == "available"
    again = checkout(local_api, buyer, shop, [seats(tt, "A1")], code="COMEBACK")
    assert again.status == 201
    assert promo_redemptions(shop, pid) == 1


def test_db_assisted_expiry_frees_the_seat_and_the_redemption(local_api, shop, db_sql):
    tt = seated_type(shop, ["A1", "A2"])
    pid = promo(shop, "EXPIRES", max_redemptions=1)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)
    o = checkout(local_api, buyer, shop, [seats(tt, "A1")], code="EXPIRES").json()["order"]
    expire_now(db_sql, o["id"])

    again = checkout(local_api, buyer, shop, [seats(tt, "A1")], code="EXPIRES")
    assert again.status == 201
    assert get_order(local_api, buyer, o["id"])["order"]["status"] == "expired"
    assert promo_redemptions(shop, pid) == 1
    assert holds_reconcile(db_sql, tt)


def test_db_assisted_an_overdue_promo_order_on_another_type_is_expired_first(local_api, shop, db_sql):
    """B-PROMO-OVERDUE-EXPIRY: the pre-step expires overdue orders holding the requested promo
    even when they hold none of the requested types."""
    a, b = priced_type(shop, price=1000), priced_type(shop, price=1000)
    pid = promo(shop, "ONLYONE", max_redemptions=1)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    b1, b2 = register(local_api), register(local_api)

    first = checkout(local_api, b1, shop, [line(a)], code="ONLYONE").json()["order"]
    expire_now(db_sql, first["id"])
    # Same buyer, other type: not promo_code_already_used.
    mine = checkout(local_api, b1, shop, [line(b)], code="ONLYONE")
    assert mine.status == 201
    assert get_order(local_api, b1, first["id"])["order"]["status"] == "expired"
    assert promo_redemptions(shop, pid) == 1

    # Other buyer, other type, after the same buyer's new order goes overdue: not exhausted.
    expire_now(db_sql, mine.json()["order"]["id"])
    theirs = checkout(local_api, b2, shop, [line(b)], code="ONLYONE")
    assert theirs.status == 201
    assert get_order(local_api, b1, mine.json()["order"]["id"])["order"]["status"] == "expired"
    assert promo_redemptions(shop, pid) == 1
    assert holds_reconcile(db_sql, a, b)


# --- body shape and idempotency --------------------------------------------------------------


def test_an_invalid_line_never_replays_a_stored_201(local_api, shop):
    """B-MIXED-LINE-REPLAY: a line with neither or both of quantity / seats is a 400 even when
    the rest of the body matches a stored request under the same key."""
    tt = priced_type(shop, price=1000)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)
    key = uuid.uuid4().hex
    assert checkout(local_api, buyer, shop, [line(tt)], key=key).status == 201
    neither = {"ticket_type_id": tt}
    both = {"ticket_type_id": tt, "quantity": 1, "seats": ["A1"]}
    assert_error(checkout(local_api, buyer, shop, [line(tt), neither], key=key), 400, "validation_error")
    assert_error(checkout(local_api, buyer, shop, [line(tt), both], key=key), 400, "validation_error")


def test_db_assisted_a_body_without_promo_or_seats_fingerprints_as_before_addendum_b(local_api, shop, db_sql):
    """R1.8: keys stored before the upgrade still replay; the hashed value of a plain body is
    byte-identical to the pre-Addendum-B fingerprint {"event_id", "items"}."""
    a, b = priced_type(shop, price=1000), priced_type(shop, price=500)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)
    key = uuid.uuid4().hex
    first = checkout(local_api, buyer, shop, [line(b, 1), line(a, 2), line(b, 1)], key=key)
    assert first.status == 201
    legacy = json.dumps({"event_id": shop.event_id, "items": sorted([[a, 2], [b, 2]])},
                        sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    stored = db_sql("SELECT encode(fingerprint, 'hex') FROM idempotency_keys "
                    f"WHERE user_id = '{checked(buyer.id)}' AND order_id = '{checked(first.json()['order']['id'])}'")
    assert stored == hashlib.sha256(legacy.encode("ascii")).hexdigest()
    again = checkout(local_api, buyer, shop, [line(a, 2), line(b, 2)], key=key)
    assert again.status == 201 and again.json() == first.json()
