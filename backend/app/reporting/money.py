"""Signed cents and exact billing equivalents for Subscription Intelligence."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction

MAX_SAFE_JSON_INTEGER = 2**53 - 1

# ISO 4217 List One (2026-09-17), currencies with two minor-unit digits.
# https://www.six-group.com/en/products-services/financial-information/market-reference-data/data-standards.html
SUPPORTED_CURRENCIES = frozenset(
    """
    AED AFN ALL AMD AOA ARS AUD AWG AZN BAM BBD BDT BMD BND BOB BRL
    BSD BTN BWP BYN BZD CAD CDF CHF CNY COP CRC CUP CVE CZK DKK DOP
    DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GTQ GYD HKD HNL
    HTG HUF IDR ILS INR IRR JMD KES KGS KHR KPW KYD KZT LAK LBP LKR
    LRD LSL MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN
    NAD NGN NIO NOK NPR NZD PAB PEN PGK PHP PKR PLN QAR RON RSD RUB
    SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN SVC SYP SZL THB
    TJS TMT TOP TRY TTD TWD TZS UAH USD UYU UZS VED VES WST XCD XCG
    YER ZAR ZMW ZWG
    """.split()
)


def is_supported_currency(currency: str | None) -> bool:
    return isinstance(currency, str) and currency in SUPPORTED_CURRENCIES


def validate_currency(currency: str) -> None:
    if not is_supported_currency(currency):
        raise ValueError("expected a supported two-decimal ISO currency")


def validate_cents(cents: int) -> None:
    if type(cents) is not int:
        raise TypeError("cents must be an integer")
    if not -MAX_SAFE_JSON_INTEGER <= cents <= MAX_SAFE_JSON_INTEGER:
        raise OverflowError("cents exceed the safe JSON integer range")


@dataclass(frozen=True, slots=True)
class Money:
    currency: str
    cents: int

    def __post_init__(self) -> None:
        validate_currency(self.currency)
        validate_cents(self.cents)

    @classmethod
    def from_decimal(cls, currency: str, amount: Decimal) -> Money:
        """Convert an exact decimal amount in major currency units to cents."""
        if not isinstance(amount, Decimal):
            raise TypeError("amount must be a Decimal")
        if not amount.is_finite():
            raise ValueError("amount must be finite")
        if not amount:
            return cls(currency, 0)
        if amount.adjusted() >= 14:
            raise OverflowError("cents exceed the safe JSON integer range")
        if amount.adjusted() < -2:
            raise ValueError("amount must have exact cent precision")
        numerator, denominator = amount.as_integer_ratio()
        cents, remainder = divmod(numerator * 100, denominator)
        if remainder:
            raise ValueError("amount must have exact cent precision")
        return cls(currency, cents)

    def __add__(self, other: Money) -> Money:
        if not isinstance(other, Money):
            return NotImplemented
        if self.currency != other.currency:
            raise ValueError("amounts must use the same currency")
        return Money(self.currency, self.cents + other.cents)

    def __sub__(self, other: Money) -> Money:
        if not isinstance(other, Money):
            return NotImplemented
        return self + -other

    def __neg__(self) -> Money:
        return Money(self.currency, -self.cents)


def round_half_up(cents: int | Fraction) -> int:
    """Round exact cents to an integer, with ties away from zero."""
    if type(cents) is not int and not isinstance(cents, Fraction):
        raise TypeError("exact cents must be an integer or Fraction")
    whole, remainder = divmod(abs(cents.numerator), cents.denominator)
    rounded = whole + (2 * remainder >= cents.denominator)
    if cents < 0:
        rounded = -rounded
    validate_cents(rounded)
    return rounded


class Frequency(StrEnum):
    WEEKLY = "weekly"
    BIWEEKLY = "biweekly"
    MONTHLY = "monthly"
    QUARTERLY = "quarterly"
    SEMIANNUAL = "semiannual"
    ANNUAL = "annual"


_CHARGES_PER_YEAR = {
    Frequency.WEEKLY: 52,
    Frequency.BIWEEKLY: 26,
    Frequency.MONTHLY: 12,
    Frequency.QUARTERLY: 4,
    Frequency.SEMIANNUAL: 2,
    Frequency.ANNUAL: 1,
}


@dataclass(frozen=True, slots=True)
class Equivalents:
    monthly: Money
    annual: Money
    exact_monthly_cents: Fraction

    @property
    def exact_annual_cents(self) -> int:
        return self.annual.cents


def normalize(amount: Money, frequency: Frequency) -> Equivalents:
    """Project a positive expected charge at the version-one annual rate."""
    if amount.cents <= 0:
        raise ValueError("expected amount must be positive")
    annual = Money(
        amount.currency, amount.cents * _CHARGES_PER_YEAR[Frequency(frequency)]
    )
    exact_monthly_cents = Fraction(annual.cents, 12)
    monthly = Money(amount.currency, round_half_up(exact_monthly_cents))
    return Equivalents(monthly, annual, exact_monthly_cents)
