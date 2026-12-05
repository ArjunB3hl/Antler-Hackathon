"""Addendum B decisions settled by Arjun on 2026-12-05 (DECISIONS.md), through the public API.

1. Unicode letters are accepted in promo codes and seat labels: NFC first, then letters,
   ASCII digits and hyphens; codes stored and returned upper-cased (café-10 -> CAFÉ-10),
   labels kept as created and matched ignoring case.
2. An explicit numeric UTC offset on promo starts_at / ends_at is accepted; responses are
   UTC with Z, and end-after-start compares instants.

Fresh random data on every run; refuses to run without APP_BASE_URL. Never prints tokens,
codes or emails.
"""

from __future__ import annotations

import csv
import io
import uuid

from tests.db_assist import require_app_base_url
from tests.http_harness import Request
from tests.orders_assist import (  # noqa: F401  (shop is a fixture)
    assert_error, line, publish, register, shop,
)
from tests.test_orders_addendum_b import (
    checkout, pay, priced_type, promo_redemptions, seat_map, seated_type, seats,
)

require_app_base_url()

COMPOSED = "café-10"        # café-10, é as one code point
DECOMPOSED = "café-10"     # café-10, e + combining acute
UPPER = "CAFÉ-10"           # CAFÉ-10
SEAT = "Étage-1"            # Étage-1


def _promos_path(shop) -> str:
    return f"/api/orgs/{shop.org_id}/events/{shop.event_id}/promo-codes"


def create_promo(shop, code, **extra):
    body = {"code": code, "discount_type": "percent", "discount_value": 10, **extra}
    return shop.api.send(Request("POST", _promos_path(shop), body, shop.owner.auth()))


def patch_promo(shop, promo_id: str, body: dict):
    return shop.api.send(Request("PATCH", f"{_promos_path(shop)}/{promo_id}", body, shop.owner.auth()))


def listed_promo(shop, promo_id: str) -> dict:
    reply = shop.api.send(Request("GET", f"{_promos_path(shop)}?limit=200", headers=shop.owner.auth()))
    assert reply.status == 200
    (found,) = [p for p in reply.json()["items"] if p["id"] == promo_id]
    return found


def new_seated_type(shop, labels: list[str]):
    return shop.api.send(Request(
        "POST", f"/api/orgs/{shop.org_id}/events/{shop.event_id}/ticket-types",
        {"name": "Seated", "price_cents": 1000, "seats": labels}, shop.owner.auth()))


# --- Decision 1: promo codes ---------------------------------------------------------------


def test_1_a_unicode_promo_code_is_created_and_returned_upper_cased(local_api, shop):
    assert DECOMPOSED != COMPOSED
    reply = create_promo(shop, COMPOSED)
    assert reply.status == 201
    created = reply.json()["promo_code"]
    assert created["code"] == UPPER
    # There is no GET-one promo route: the list (and PATCH, below) are the reads.
    assert listed_promo(shop, created["id"])["code"] == UPPER
    patched = patch_promo(shop, created["id"], {"active": True})
    assert patched.status == 200 and patched.json()["promo_code"]["code"] == UPPER


def test_2_a_mixed_case_spelling_redeems_the_code(local_api, shop):
    tt = priced_type(shop, price=1000)
    promo_id = create_promo(shop, COMPOSED).json()["promo_code"]["id"]
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    reply = checkout(local_api, register(local_api), shop, [line(tt)], code="Café-10")
    assert reply.status == 201
    order = reply.json()["order"]
    assert order["promo_code"] == UPPER
    assert (order["subtotal_cents"], order["discount_cents"], order["total_cents"]) == (1000, 100, 900)
    assert promo_redemptions(shop, promo_id) == 1


def test_3_a_code_differing_only_by_case_is_taken(local_api, shop):
    assert create_promo(shop, COMPOSED).status == 201
    for code in (UPPER, "cAfÉ-10"):
        assert_error(create_promo(shop, code), 409, "promo_code_taken")


def test_4_the_decomposed_spelling_is_the_same_code(local_api, shop):
    assert DECOMPOSED != COMPOSED and len(DECOMPOSED) == len(COMPOSED) + 1
    tt = priced_type(shop, price=1000)
    promo_id = create_promo(shop, COMPOSED).json()["promo_code"]["id"]
    assert_error(create_promo(shop, DECOMPOSED), 409, "promo_code_taken")
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    reply = checkout(local_api, register(local_api), shop, [line(tt)], code=DECOMPOSED)
    assert reply.status == 201 and reply.json()["order"]["promo_code"] == UPPER
    assert reply.json()["order"]["discount_cents"] == 100
    assert promo_redemptions(shop, promo_id) == 1


def test_4b_the_composed_and_decomposed_spelling_replay_one_key(local_api, shop):
    tt = priced_type(shop, price=1000)
    create_promo(shop, COMPOSED)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer, key = register(local_api), uuid.uuid4().hex
    first = checkout(local_api, buyer, shop, [line(tt)], code=COMPOSED, key=key)
    assert first.status == 201
    again = checkout(local_api, buyer, shop, [line(tt)], code=DECOMPOSED, key=key)
    assert again.status == 201 and again.json() == first.json()


INVALID_CODES = ["café_10", "café 10", "café.10", "caf€-10",
                 "x́abc",          # a combining mark left over after NFC
                 "ab²c", "ab٣c",  # superscript two, Arabic-Indic three: not ASCII digits
                 "abc\U0001f600"]          # emoji


def test_5_invalid_punctuation_is_refused_on_create_and_at_checkout(local_api, shop):
    tt = priced_type(shop, price=1000)
    for code in INVALID_CODES:
        assert_error(create_promo(shop, code), 400, "validation_error")
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)
    for code in INVALID_CODES:
        assert_error(checkout(local_api, buyer, shop, [line(tt)], code=code), 400, "invalid_promo_code")


def test_6_lengths_count_characters_of_the_nfc_text(local_api, shop):
    assert_error(create_promo(shop, "É" * 3), 400, "validation_error")
    reply = create_promo(shop, "É" * 32)
    assert reply.status == 201 and reply.json()["promo_code"]["code"] == "É" * 32
    assert_error(create_promo(shop, "É" * 33), 400, "validation_error")
    # 32 decomposed É (E + U+0301, 64 code points) is 32 characters after NFC: taken.
    assert_error(create_promo(shop, "É" * 32), 409, "promo_code_taken")
    # The ASCII bounds are unchanged.
    assert_error(create_promo(shop, "abc"), 400, "validation_error")
    assert create_promo(shop, "abcd").status == 201
    assert create_promo(shop, "A" * 32).status == 201
    assert_error(create_promo(shop, "A" * 33), 400, "validation_error")


# --- Arjun 2026-12-05 (final candidate): the 32-character limit also applies to the returned
# upper-case form at creation; str.upper() turns ß (U+00DF) into SS.

SHARP_31 = "straße" + "a" * 25      # 31 characters; upper case: 32
SHARP_32 = "straße" + "a" * 26      # 32 characters; upper case would be 33


def test_6b_a_returned_code_of_exactly_32_characters_redeems_verbatim(local_api, shop):
    assert len(SHARP_31) == 31 and len(SHARP_31.upper()) == 32
    tt = priced_type(shop, price=1000)
    reply = create_promo(shop, SHARP_31)
    assert reply.status == 201
    returned = reply.json()["promo_code"]["code"]
    assert returned == "STRASSE" + "A" * 25 and len(returned) == 32
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    verbatim = checkout(local_api, register(local_api), shop, [line(tt)], code=returned)
    assert verbatim.status == 201
    assert verbatim.json()["order"]["promo_code"] == returned
    assert verbatim.json()["order"]["discount_cents"] == 100
    assert promo_redemptions(shop, reply.json()["promo_code"]["id"]) == 1
    # The original sharp-s spelling is the same code.
    original = checkout(local_api, register(local_api), shop, [line(tt)], code=SHARP_31)
    assert original.status == 201 and original.json()["order"]["promo_code"] == returned
    assert promo_redemptions(shop, reply.json()["promo_code"]["id"]) == 2


def test_6c_a_code_that_would_return_33_characters_is_refused_at_creation(local_api, shop):
    assert len(SHARP_32) == 32 and len(SHARP_32.upper()) == 33
    tt = priced_type(shop, price=1000)
    assert_error(create_promo(shop, SHARP_32), 400, "validation_error")
    reply = shop.api.send(Request("GET", f"{_promos_path(shop)}?limit=200", headers=shop.owner.auth()))
    assert reply.status == 200 and reply.json()["items"] == []
    # At checkout that spelling matches no stored code: answered as any unknown code.
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    assert_error(checkout(local_api, register(local_api), shop, [line(tt)], code=SHARP_32),
                 400, "invalid_promo_code")


def test_6d_the_ss_spelling_of_a_sharp_s_code_is_taken(local_api, shop):
    assert create_promo(shop, "straße-10").json()["promo_code"]["code"] == "STRASSE-10"
    for code in ("STRASSE-10", "strasse-10", "STRAßE-10"):
        assert_error(create_promo(shop, code), 409, "promo_code_taken")


# --- Decision 1: seat labels ---------------------------------------------------------------


def test_7_a_unicode_seat_label_is_kept_as_created_and_matched_ignoring_case(local_api, shop):
    tt = seated_type(shop, [SEAT, "Étage-2"], price=1000)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    assert seat_map(shop, tt) == {SEAT: "available", "Étage-2": "available"}
    buyer = register(local_api)
    reply = checkout(local_api, buyer, shop, [seats(tt, "étage-1")])
    assert reply.status == 201
    order = reply.json()["order"]
    assert [i["seats"] for i in order["items"]] == [[SEAT]]
    assert seat_map(shop, tt)[SEAT] == "held"
    assert_error(checkout(local_api, register(local_api), shop, [seats(tt, "ÉTAGE-1")]),
                 409, "seat_unavailable")
    paid = pay(local_api, buyer, order["id"])
    assert paid.status == 200
    assert [t["seat"] for t in paid.json()["tickets"]] == [SEAT]
    assert seat_map(shop, tt)[SEAT] == "sold"
    # The attendee list and the CSV export print it as created (UTF-8).
    base = f"/api/orgs/{shop.org_id}/events/{shop.event_id}"
    listed = local_api.send(Request("GET", f"{base}/attendees?limit=200", headers=shop.owner.auth()))
    assert listed.status == 200 and [a["seat"] for a in listed.json()["items"]] == [SEAT]
    exported = local_api.send(Request("GET", f"{base}/attendees.csv", headers=shop.owner.auth()))
    assert exported.status == 200
    rows = list(csv.DictReader(io.StringIO(exported.body.decode("utf-8"))))
    assert [r["seat"] for r in rows] == [SEAT]


def test_8_duplicate_by_case_invalid_punctuation_and_length_are_refused_as_today(local_api, shop):
    for labels in ([SEAT, "étage-1"],          # duplicate ignoring case
                   ["Straße", "STRASSE"],       # duplicate after case folding
                   ["Étage_1"], ["Étage 1"], ["Étage.1"],
                   ["É" * 11]):                   # 11 characters
        assert_error(new_seated_type(shop, labels), 400, "validation_error")
    assert new_seated_type(shop, ["É" * 10]).status == 201
    tt = seated_type(shop, [SEAT], price=1000)
    publish(local_api, shop.owner, shop.org_id, shop.event_id)
    buyer = register(local_api)
    for bad in ("Étage_1", "É" * 11):
        assert_error(checkout(local_api, buyer, shop, [seats(tt, bad)]), 400, "validation_error")
    # The same seat twice in one order, by case: refused as today.
    assert_error(checkout(local_api, buyer, shop, [seats(tt, SEAT, "éTAGE-1")]), 400, "validation_error")
    assert seat_map(shop, tt) == {SEAT: "available"}


# --- Decision 2: offsets -------------------------------------------------------------------


def test_9_an_offset_is_accepted_and_returned_in_utc_with_z(local_api, shop):
    reply = create_promo(shop, "OFFSET1", starts_at="2027-01-10T10:00:00-05:00")
    assert reply.status == 201
    created = reply.json()["promo_code"]
    assert created["starts_at"] == "2027-01-10T15:00:00Z"
    assert listed_promo(shop, created["id"])["starts_at"] == "2027-01-10T15:00:00Z"
    patched = patch_promo(shop, created["id"], {"ends_at": "2027-01-11T09:30:00+01:00"})
    assert patched.status == 200
    assert patched.json()["promo_code"]["ends_at"] == "2027-01-11T08:30:00Z"
    again = listed_promo(shop, created["id"])
    assert (again["starts_at"], again["ends_at"]) == ("2027-01-10T15:00:00Z", "2027-01-11T08:30:00Z")


def test_10_end_after_start_compares_instants_on_create_and_patch(local_api, shop):
    # Wall clock later, instant earlier (12:00Z < 15:00Z): refused.
    assert_error(create_promo(shop, "ORDER1", starts_at="2027-01-10T10:00:00-05:00",
                              ends_at="2027-01-10T12:00:00+00:00"), 400, "validation_error")
    # Wall clock earlier, instant later (09:00Z > 08:00Z): accepted.
    ok = create_promo(shop, "ORDER2", starts_at="2027-01-10T10:00:00+02:00", ends_at="2027-01-10T09:00:00Z")
    assert ok.status == 201
    assert (ok.json()["promo_code"]["starts_at"], ok.json()["promo_code"]["ends_at"]) == (
        "2027-01-10T08:00:00Z", "2027-01-10T09:00:00Z")
    # The same two through PATCH.
    late = create_promo(shop, "ORDER3", starts_at="2027-01-10T10:00:00-05:00").json()["promo_code"]
    assert_error(patch_promo(shop, late["id"], {"ends_at": "2027-01-10T12:00:00+00:00"}), 400, "validation_error")
    assert listed_promo(shop, late["id"])["ends_at"] is None
    early = create_promo(shop, "ORDER4", starts_at="2027-01-10T10:00:00+02:00").json()["promo_code"]
    patched = patch_promo(shop, early["id"], {"ends_at": "2027-01-10T09:00:00Z"})
    assert patched.status == 200 and patched.json()["promo_code"]["ends_at"] == "2027-01-10T09:00:00Z"


# --- ASCII fingerprints are unchanged -------------------------------------------------------


def test_ascii_fingerprints_are_byte_identical_to_the_pre_unicode_rule():
    """The stored fingerprint of an ASCII seated order, an ASCII promo order and a plain
    order, recomputed exactly as before this change (labels lower(), code upper())."""
    import hashlib
    import json

    from app.routes.orders import Basket, CreateOrderBody

    def before(canonical: dict) -> bytes:
        text = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(text.encode("ascii")).digest()

    ev, a, b = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    seated = CreateOrderBody.model_validate(
        {"items": [{"ticket_type_id": b, "seats": ["B2", "a1"]}, {"ticket_type_id": a, "quantity": 2}],
         "promo_code": "Save10"})
    assert Basket(ev, seated).fingerprint == before(
        {"event_id": ev, "items": sorted([(a, 2), (b, ["a1", "b2"])], key=lambda i: i[0]),
         "promo_code": "SAVE10"})
    plain = CreateOrderBody.model_validate({"items": [{"ticket_type_id": a, "quantity": 3}]})
    assert Basket(ev, plain).fingerprint == before({"event_id": ev, "items": [(a, 3)]})
