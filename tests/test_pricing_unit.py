"""Unit tests for app/pricing.py (no running stack needed)."""

from __future__ import annotations

import pytest

from app.pricing import quote_unit, unit_discount, unit_tax


def test_the_addendum_example_1001_at_50_percent_with_fee_4_and_10_percent_tax():
    q = quote_unit(price_cents=1001, fee_cents=4, tax_rate_bps=1000,
                   discount_type="percent", discount_value=50)
    assert (q.price_cents, q.discount_cents, q.price_paid_cents, q.fee_cents, q.tax_cents) == (
        1001, 500, 501, 4, 51)
    assert q.total_cents == 556


def test_percent_discount_floors():
    assert unit_discount(999, "percent", 33) == 329   # 329.67 -> 329
    assert unit_discount(1, "percent", 99) == 0
    assert unit_discount(1000, "percent", 100) == 1000


def test_amount_discount_is_capped_at_the_price():
    assert unit_discount(500, "amount", 200) == 200
    assert unit_discount(500, "amount", 900) == 500
    assert unit_discount(0, "amount", 5) == 0


def test_no_promo_means_no_discount():
    assert unit_discount(1234, None, None) == 0
    q = quote_unit(price_cents=1234, fee_cents=0, tax_rate_bps=0)
    assert (q.discount_cents, q.price_paid_cents, q.tax_cents, q.total_cents) == (0, 1234, 0, 1234)


def test_ineligible_type_gets_no_discount_but_still_fee_and_tax():
    q = quote_unit(price_cents=1000, fee_cents=100, tax_rate_bps=1300,
                   discount_type="percent", discount_value=50, eligible=False)
    assert (q.discount_cents, q.price_paid_cents, q.tax_cents) == (0, 1000, 143)
    assert q.total_cents == 1243


def test_fee_is_never_discounted():
    q = quote_unit(price_cents=100, fee_cents=250, tax_rate_bps=0,
                   discount_type="amount", discount_value=10_000)
    assert (q.discount_cents, q.price_paid_cents, q.fee_cents, q.total_cents) == (100, 0, 250, 250)


@pytest.mark.parametrize(
    ("paid", "fee", "bps", "tax"),
    [
        (505, 0, 1000, 51),     # 50.5 -> 51 (half up)
        (500, 5, 1000, 51),     # the fee is taxed
        (504, 0, 1000, 50),     # 50.4 -> 50
        (506, 0, 1000, 51),     # 50.6 -> 51
        (1, 0, 5000, 1),        # 0.5 -> 1
        (1, 0, 4999, 0),        # 0.4999 -> 0
        (0, 0, 2500, 0),
        (100_000_000, 100_000_000, 2500, 50_000_000),
    ],
)
def test_tax_rounds_to_the_nearest_cent_halves_up(paid, fee, bps, tax):
    assert unit_tax(paid, fee, bps) == tax


def test_tax_is_per_ticket_then_summed_not_on_the_order_total():
    # Three tickets of 5c at 10%: 0.5c each -> 1c each -> 3c, not round(1.5c) = 2c.
    q = quote_unit(price_cents=5, fee_cents=0, tax_rate_bps=1000)
    assert q.tax_cents == 1
    assert 3 * q.tax_cents == 3


def test_zero_price_with_a_fee_is_not_free():
    q = quote_unit(price_cents=0, fee_cents=150, tax_rate_bps=1300)
    assert q.total_cents == 150 + 20   # 19.5 -> 20


def test_unknown_discount_type_is_refused():
    with pytest.raises(ValueError):
        unit_discount(100, "bogus", 5)
