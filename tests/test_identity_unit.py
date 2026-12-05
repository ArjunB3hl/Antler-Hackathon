"""Unit tests for app.identity (stdlib only, no running stack needed)."""

from __future__ import annotations

from app.identity import email_key, find_key_collisions


def test_final_and_capital_sigma_share_a_key():
    assert email_key("ς@example.test") == email_key("Σ@EXAMPLE.TEST")


def test_sharp_s_folds_to_ss():
    assert email_key("straße@example.test") == email_key("STRASSE@EXAMPLE.TEST")


def test_key_is_nfc_but_not_compatibility_folded():
    # A decomposed e + combining acute equals the composed form after NFC.
    assert email_key("é@example.test") == email_key("é@example.test")
    # NFKC is not applied: the fullwidth A stays distinct from a plain a.
    assert email_key("Ａ@example.test") != email_key("a@example.test")


def test_key_does_not_trim():
    assert email_key(" a@example.test") != email_key("a@example.test")


def test_collisions_found_for_pair_that_lower_kept_apart():
    rows = [
        ("u1", "ςx@example.test"),
        ("u2", "plain@example.test"),
        ("u3", "ΣX@example.test"),
        ("u4", "other@example.test"),
    ]
    # Under the old rule the pair had different keys.
    assert rows[0][1].lower() != rows[2][1].lower()
    assert find_key_collisions(rows) == [["u1", "u3"]]


def test_no_collisions_for_clean_list():
    rows = [("u1", "a@example.test"), ("u2", "b@example.test"), ("u3", "σ@example.test")]
    assert find_key_collisions(rows) == []
