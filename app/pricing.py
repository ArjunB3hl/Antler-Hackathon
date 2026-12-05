"""Addendum B prices: the ONLY place a ticket's price, discount, fee and tax are calculated.

Pure (no SQL, no I/O). A ticket is priced once, when its order is created; the result is
stored per unit on the order line and copied to each ticket at issue, and nothing re-prices
it afterwards (payment charges the stored order total).

    discount   percent: floor(price_cents * value / 100); amount: min(value, price_cents);
               only for eligible ticket types; never applied to the fee
    price_paid price_cents - discount
    tax        (price_paid + fee) * tax_rate_bps / 10,000, to the nearest cent, halves up,
               per ticket (then summed over the order)

Example (the addendum's): 1,001c at 50% -> discount 500, paid 501; fee 4; tax at 1,000 bps
= round_half_up(50.5) = 51; total 556.
"""

from __future__ import annotations

from dataclasses import dataclass

PERCENT = "percent"
AMOUNT = "amount"


def unit_discount(price_cents: int, discount_type: str | None, discount_value: int | None) -> int:
    """The promo discount on one ticket of list price `price_cents` (0 without a promo)."""
    if discount_type is None or discount_value is None:
        return 0
    if discount_type == PERCENT:
        return price_cents * discount_value // 100
    if discount_type == AMOUNT:
        return min(discount_value, price_cents)
    raise ValueError("unknown discount type")


def unit_tax(price_paid_cents: int, fee_cents: int, tax_rate_bps: int) -> int:
    """Tax on one ticket: (paid + fee) * bps / 10,000, rounded to the nearest cent, half up."""
    return ((price_paid_cents + fee_cents) * tax_rate_bps + 5000) // 10000


@dataclass(frozen=True, slots=True)
class UnitQuote:
    price_cents: int        # list price
    discount_cents: int
    price_paid_cents: int   # price_cents - discount_cents
    fee_cents: int          # never discounted
    tax_cents: int

    @property
    def total_cents(self) -> int:
        return self.price_paid_cents + self.fee_cents + self.tax_cents


def quote_unit(
    *,
    price_cents: int,
    fee_cents: int,
    tax_rate_bps: int,
    discount_type: str | None = None,
    discount_value: int | None = None,
    eligible: bool = True,
) -> UnitQuote:
    """Price one ticket. `eligible` False (the promo does not cover this type) -> no discount."""
    discount = unit_discount(price_cents, discount_type, discount_value) if eligible else 0
    paid = price_cents - discount
    return UnitQuote(
        price_cents=price_cents,
        discount_cents=discount,
        price_paid_cents=paid,
        fee_cents=fee_cents,
        tax_cents=unit_tax(paid, fee_cents, tax_rate_bps),
    )
