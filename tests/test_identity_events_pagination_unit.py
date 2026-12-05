"""app.pagination: cursor signing, limit parsing and page assembly. No running stack needed."""

from __future__ import annotations

import base64

import pytest

pytest.importorskip("starlette")
pytest.importorskip("psycopg")

from app.errors import ApiError  # noqa: E402
from app.pagination import (  # noqa: E402
    DEFAULT_LIMIT,
    MAX_LIMIT,
    Page,
    build_page,
    decode_cursor,
    encode_cursor,
    parse_limit,
    parse_page,
)

KEY = b"k" * 64
OTHER_KEY = b"q" * 64
SCOPE = "org-events:3f2a"


def key() -> bytes:
    return KEY


def no_key() -> bytes:  # parse paths that must not need the key
    raise AssertionError("key requested")


def assert_400(fn, *args):
    with pytest.raises(ApiError) as info:
        fn(*args)
    assert info.value.status_code == 400
    assert info.value.code == "validation_error"


# --- limit -------------------------------------------------------------------------------


def test_limit_default_and_bounds():
    assert parse_limit([]) == DEFAULT_LIMIT == 50
    assert parse_limit(["1"]) == 1
    assert parse_limit(["100"]) == 100
    assert parse_limit(["101"]) == MAX_LIMIT
    assert parse_limit(["007"]) == 7
    assert parse_limit(["9" * 5000]) == 100  # huge is "over 100", not an error


@pytest.mark.parametrize("text", [
    "", "0", "00", "-1", "-0", "+5", " 5", "5 ", "1_0", "5.0", "1e2", "true", "false",
    "abc", "0x10", "٣", "５", "\x00", "5\n",
])
def test_bad_limits_are_400(text):
    assert_400(parse_limit, [text])


def test_repeated_limit_is_400():
    assert_400(parse_limit, ["10", "10"])


# --- cursors -------------------------------------------------------------------------------


def test_round_trip():
    for seq in (1, 2, 50, 2**31, 2**63 - 1):
        cursor = encode_cursor(KEY, SCOPE, seq)
        assert cursor.isascii() and "=" not in cursor and len(cursor) <= 64
        assert decode_cursor(KEY, SCOPE, cursor) == seq


def test_cursor_is_opaque_and_unique_per_scope():
    assert encode_cursor(KEY, SCOPE, 7) != encode_cursor(KEY, "org-events:other", 7)


def test_foreign_scope_or_key_rejected():
    cursor = encode_cursor(KEY, SCOPE, 10)
    assert_400(decode_cursor, KEY, "org-events:other", cursor)
    assert_400(decode_cursor, OTHER_KEY, SCOPE, cursor)


def test_every_single_character_change_rejected():
    cursor = encode_cursor(KEY, SCOPE, 12345)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    for i, ch in enumerate(cursor):
        for repl in (alphabet[(alphabet.index(ch) + 1) % 64], alphabet[(alphabet.index(ch) + 33) % 64]):
            tampered = cursor[:i] + repl + cursor[i + 1:]
            assert_400(decode_cursor, KEY, SCOPE, tampered)


def test_forged_seq_with_valid_shape_rejected():
    raw = bytearray(base64.urlsafe_b64decode(encode_cursor(KEY, SCOPE, 5) + "=="))
    raw[16] ^= 0x01  # last byte of the seq
    forged = base64.urlsafe_b64encode(bytes(raw)).rstrip(b"=").decode()
    assert_400(decode_cursor, KEY, SCOPE, forged)


@pytest.mark.parametrize("variant", [
    lambda c: c + "=",
    lambda c: c + "==",
    lambda c: c + "A",
    lambda c: c[:-1],
    lambda c: " " + c,
    lambda c: c + "\n",
    lambda c: c.replace("-", "+").replace("_", "/") if ("-" in c or "_" in c) else c + "+",
    lambda c: c * 2,
    lambda c: c[:20] + "." + c[21:],
    lambda c: c[:20] + "é" + c[21:],
    lambda c: "A" * 10_000,
    lambda c: "",
    lambda c: "null",
])
def test_malformed_cursors_rejected(variant):
    assert_400(decode_cursor, KEY, SCOPE, variant(encode_cursor(KEY, SCOPE, 99)))


def test_alternate_base64_spelling_of_same_bytes_rejected():
    cursor = encode_cursor(KEY, SCOPE, 99)
    # 33 bytes -> 44 chars, no unused bits; still check a flipped last char never decodes to ours.
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    for repl in alphabet:
        if repl != cursor[-1]:
            assert_400(decode_cursor, KEY, SCOPE, cursor[:-1] + repl)


def test_encode_refuses_out_of_range_seq():
    for seq in (0, -1, 2**63):
        with pytest.raises(ValueError):
            encode_cursor(KEY, SCOPE, seq)


# --- parse_page / build_page ---------------------------------------------------------------


def test_parse_page_first_page_needs_no_key():
    assert parse_page(no_key, SCOPE, [], []) == Page(limit=50, after=0)
    assert parse_page(no_key, SCOPE, ["500"], []) == Page(limit=100, after=0)


def test_parse_page_with_cursor():
    cursor = encode_cursor(KEY, SCOPE, 41)
    assert parse_page(key, SCOPE, ["10"], [cursor]) == Page(limit=10, after=41)


def test_parse_page_rejects_empty_or_repeated_cursor():
    cursor = encode_cursor(KEY, SCOPE, 41)
    assert_400(parse_page, key, SCOPE, [], [""])
    assert_400(parse_page, key, SCOPE, [], [cursor, cursor])


def test_limit_checked_before_cursor():
    assert_400(parse_page, no_key, SCOPE, ["0"], ["garbage"])


def rows(n: int, start: int = 1) -> list[tuple[int, str]]:
    return [(seq, f"item{seq}") for seq in range(start, start + n)]


def test_build_page_last_page_has_null_cursor():
    page = Page(limit=3, after=0)
    out = build_page(no_key, SCOPE, page, rows(3), seq_of=lambda r: r[0], to_json=lambda r: r[1])
    assert out == {"items": ["item1", "item2", "item3"], "next_cursor": None}
    empty = build_page(no_key, SCOPE, page, [], seq_of=lambda r: r[0], to_json=lambda r: r[1])
    assert empty == {"items": [], "next_cursor": None}


def test_build_page_cursor_points_at_last_returned_row():
    page = Page(limit=3, after=0)
    out = build_page(key, SCOPE, page, rows(4), seq_of=lambda r: r[0], to_json=lambda r: r[1])
    assert out["items"] == ["item1", "item2", "item3"]
    assert decode_cursor(KEY, SCOPE, out["next_cursor"]) == 3
