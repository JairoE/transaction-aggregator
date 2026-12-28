from dataclasses import FrozenInstanceError
from decimal import Decimal, localcontext
from fractions import Fraction

import pytest

from app.reporting.domain import Frequency, Money, normalize
from app.reporting.money import MAX_SAFE_JSON_INTEGER, round_half_up


@pytest.mark.parametrize("currency", ["USD", "EUR", "CAD", "CHF", "XCD"])
def test_signed_money_arithmetic_preserves_currency(currency):
    purchase = Money(currency, 1200)
    refund = Money(currency, -500)

    assert purchase + refund == Money(currency, 700)
    assert refund - purchase == Money(currency, -1700)
    assert -refund == Money(currency, 500)
    assert purchase - purchase == Money(currency, 0)
    with pytest.raises(FrozenInstanceError):
        purchase.cents = 0


def test_money_rejects_mixed_currency_arithmetic():
    with pytest.raises(ValueError, match="same currency"):
        Money("USD", 1200) + Money("EUR", -500)
    with pytest.raises(ValueError, match="same currency"):
        Money("USD", 1200) - Money("EUR", 500)


@pytest.mark.parametrize(
    "currency", [None, "", "usd", " USD", "ZZZ", "JPY", "KWD", "CLF", "XAU", "XXX"]
)
def test_money_rejects_unknown_or_non_cent_currencies(currency):
    with pytest.raises(ValueError, match="supported two-decimal ISO currency"):
        Money(currency, 100)


@pytest.mark.parametrize("cents", [True, False, 1.0, Decimal("1"), Fraction(1), "1"])
def test_money_rejects_non_integer_cents(cents):
    with pytest.raises(TypeError, match="cents must be an integer"):
        Money("USD", cents)


@pytest.mark.parametrize("sign", [-1, 1])
def test_money_and_arithmetic_enforce_signed_json_bounds(sign):
    limit = Money("USD", sign * MAX_SAFE_JSON_INTEGER)
    assert limit.cents == sign * (2**53 - 1)
    assert limit + -limit == Money("USD", 0)
    with pytest.raises(OverflowError):
        Money("USD", sign * (MAX_SAFE_JSON_INTEGER + 1))
    with pytest.raises(OverflowError):
        limit + Money("USD", sign)
    with pytest.raises(OverflowError):
        limit - Money("USD", -sign)


@pytest.mark.parametrize(
    ("amount", "cents"),
    [
        ("1.20", 120),
        ("-1.230", -123),
        ("0E-50000", 0),
        ("0.01", 1),
        ("90071992547409.91", MAX_SAFE_JSON_INTEGER),
    ],
)
def test_exact_decimal_conversion_ignores_decimal_context(amount, cents):
    with localcontext() as context:
        context.prec = 1
        assert Money.from_decimal("CAD", Decimal(amount)) == Money("CAD", cents)


@pytest.mark.parametrize(
    ("amount", "error"),
    [
        (1.23, TypeError),
        (Decimal("-0.001"), ValueError),
        (Decimal("1.005"), ValueError),
        (Decimal("NaN"), ValueError),
        (Decimal("Infinity"), ValueError),
        (Decimal("-90071992547409.92"), OverflowError),
        (Decimal("1E+50000"), OverflowError),
    ],
)
def test_exact_decimal_conversion_rejects_invalid_amounts(amount, error):
    with pytest.raises(error):
        Money.from_decimal("USD", amount)


@pytest.mark.parametrize(
    ("frequency", "rate"),
    [
        (Frequency.WEEKLY, 52),
        (Frequency.BIWEEKLY, 26),
        (Frequency.MONTHLY, 12),
        (Frequency.QUARTERLY, 4),
        (Frequency.SEMIANNUAL, 2),
        (Frequency.ANNUAL, 1),
    ],
)
def test_normalize_uses_the_contract_rate_for_each_frequency(frequency, rate):
    equivalents = normalize(Money("EUR", 1206), frequency)

    assert equivalents.annual == Money("EUR", 1206 * rate)
    assert equivalents.exact_annual_cents == 1206 * rate
    assert equivalents.exact_monthly_cents == Fraction(201 * rate, 2)
    assert equivalents.monthly == Money("EUR", (201 * rate + 1) // 2)


def test_currency_totals_round_once_after_summing_exact_equivalents():
    row = normalize(Money("USD", 5), Frequency.ANNUAL)

    assert row.monthly == Money("USD", 0)
    assert round_half_up(row.exact_monthly_cents + row.exact_monthly_cents) == 1

    monthly = normalize(Money("USD", 1200), Frequency.MONTHLY)
    annual = normalize(Money("USD", 6000), Frequency.ANNUAL)

    assert monthly.annual + annual.annual == Money("USD", 20400)
    assert (
        round_half_up(monthly.exact_monthly_cents + annual.exact_monthly_cents) == 1700
    )


@pytest.mark.parametrize(
    ("exact", "rounded"),
    [
        (Fraction(4, 12), 0),
        (Fraction(6, 12), 1),
        (Fraction(-6, 12), -1),
        (Fraction(-5, 12), 0),
        (Fraction(-18, 12), -2),
        (MAX_SAFE_JSON_INTEGER, MAX_SAFE_JSON_INTEGER),
    ],
)
def test_round_half_up_handles_signed_values_without_float_conversion(exact, rounded):
    assert round_half_up(exact) == rounded


def test_round_half_up_rejects_inexact_types_and_rounded_overflow():
    with pytest.raises(TypeError):
        round_half_up(0.5)
    with pytest.raises(TypeError):
        round_half_up(True)
    with pytest.raises(OverflowError):
        round_half_up(Fraction(2 * MAX_SAFE_JSON_INTEGER + 1, 2))


@pytest.mark.parametrize("cents", [0, -10])
def test_normalize_requires_positive_expected_amount(cents):
    with pytest.raises(ValueError, match="expected amount must be positive"):
        normalize(Money("USD", cents), Frequency.ANNUAL)


def test_normalize_checks_frequency_and_annualized_overflow():
    with pytest.raises(ValueError, match="valid Frequency"):
        normalize(Money("USD", 100), "daily")
    with pytest.raises(OverflowError):
        normalize(Money("USD", MAX_SAFE_JSON_INTEGER), Frequency.MONTHLY)
    assert normalize(
        Money("USD", MAX_SAFE_JSON_INTEGER), Frequency.ANNUAL
    ).exact_monthly_cents == Fraction(MAX_SAFE_JSON_INTEGER, 12)
