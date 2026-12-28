"""Split-specific merchant, calendar, and perturbation recipes."""

from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta
from random import Random

from .model import Frequency, Kind, Split


POSITIVE_SCENARIOS = (
    "variable_dates",
    "weekends",
    "holidays",
    "month_ends",
    "leap_years",
    "amount_increases",
    "amount_decreases",
    "introductory_pricing",
    "pauses",
    "possible_cancellation",
    "changed_merchants",
    "duplicates",
    "simultaneous_plans",
    "card_migration",
    "refunds",
    "reversals",
    "chargebacks",
    "pending_replacement",
    "missing_history",
    "modifications",
    "removals",
    "currency_uncertainty",
    "partial_bank_failures",
    "overlapping_reporting_periods",
    "unrelated_provider_ids",
    "same_merchant_two_cards",
    "nonrenewing",
    "censored",
    "disconnected_sources",
)
NEGATIVE_SCENARIOS: tuple[tuple[str, Kind, str], ...] = (
    ("restaurants", "habitual", "FOOD_AND_DRINK_RESTAURANT"),
    ("groceries", "habitual", "GENERAL_MERCHANDISE_GROCERY"),
    ("bills", "bill", "RENT_AND_UTILITIES"),
    ("installments", "installment", "LOAN_PAYMENTS"),
    ("transfers", "transfer", "TRANSFER_OUT"),
    ("payments", "card_payment", "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT"),
    ("irregular", "unclassified", "ENTERTAINMENT"),
)
COMMON_CATEGORIES = ("ENTERTAINMENT", "GENERAL_SERVICES", "GENERAL_MERCHANDISE")


@dataclass(frozen=True, slots=True)
class Template:
    family: str
    merchants: tuple[str, ...]
    descriptors: tuple[str, ...]
    years: tuple[int, ...]
    leap_year: int
    holidays: tuple[tuple[int, int], ...]
    drift: tuple[int, ...]
    workday_shift: int
    modification_slot: int
    pause_slot: int
    price_change_slot: int
    card_change_slot: int
    intro_divisor: int
    fee_delta: tuple[int, int]
    correction_delay: int
    side_track_offset: int
    category_offset: int
    rename: str
    credit_days: tuple[int, ...]


TEMPLATES: dict[Split, Template] = {
    "development": Template(
        family="orchard",
        merchants=(
            "Alder Beacon",
            "Bracken Quilt",
            "Clover Loft",
            "Dogwood Finch",
            "Elm Switch",
            "Fern Current",
            "Ginkgo Hearth",
            "Hazel Folio",
            "Ivy Atlas",
            "Juniper Lantern",
            "Linden Spoke",
            "Maple Prism",
        ),
        descriptors=(
            "{name} POS {serial:04d}",
            "PINE PAY*{name} / {serial:04d}",
            "{name}",
        ),
        years=(2018, 2019, 2020),
        leap_year=2020,
        holidays=((1, 1), (7, 4), (12, 25)),
        drift=(-1, 0, 0, 1, 2),
        workday_shift=1,
        modification_slot=3,
        pause_slot=2,
        price_change_slot=2,
        card_change_slot=3,
        intro_divisor=2,
        fee_delta=(375, 1100),
        correction_delay=8,
        side_track_offset=3,
        category_offset=0,
        rename="Studio",
        credit_days=(1, 2, 5),
    ),
    "heldout": Template(
        family="harbor",
        merchants=(
            "Amber Sloop",
            "Basalt Wake",
            "Coral Drift",
            "Dune Channel",
            "Estuary Rim",
            "Flint Mooring",
            "Garnet Shoal",
            "Heron Inlet",
            "Indigo Sand",
            "Lagoon Vault",
            "Mica Jetty",
            "Opal Grotto",
        ),
        descriptors=(
            "{serial:04d} {name}",
            "DRIFT BILLING/{name}#{serial:04d}",
            "WEB {name}",
        ),
        years=(2030, 2031, 2032),
        leap_year=2032,
        holidays=((2, 14), (7, 1), (11, 11)),
        drift=(-2, -1, 0, 1, 1),
        workday_shift=-1,
        modification_slot=2,
        pause_slot=1,
        price_change_slot=3,
        card_change_slot=2,
        intro_divisor=3,
        fee_delta=(550, 1800),
        correction_delay=11,
        side_track_offset=-4,
        category_offset=1,
        rename="Works",
        credit_days=(3, 4, 6),
    ),
}

_WEEK_DAYS: dict[Frequency, int] = {"weekly": 7, "biweekly": 14}
_MONTH_STEPS: dict[Frequency, int] = {
    "monthly": 1,
    "quarterly": 3,
    "semiannual": 6,
    "annual": 12,
}


def slot_day(anchor: date, frequency: Frequency, slot: int) -> date:
    """Construct the plan calendar from its original enrollment date."""
    if frequency in _WEEK_DAYS:
        return anchor + timedelta(days=slot * _WEEK_DAYS[frequency])
    year_delta, month_index = divmod(
        anchor.month - 1 + _MONTH_STEPS[frequency] * slot, 12
    )
    year, month = anchor.year + year_delta, month_index + 1
    return date(year, month, min(anchor.day, monthrange(year, month)[1]))


def enrollment(template: Template, scenario: str, rng: Random) -> date:
    year, month = rng.choice(template.years), rng.randint(1, 12)
    if scenario == "leap_years":
        return date(template.leap_year, 2, 29)
    if scenario == "month_ends":
        return date(year, month, monthrange(year, month)[1])
    if scenario == "holidays":
        return date(year, *rng.choice(template.holidays))
    anchor = date(year, month, rng.randint(1, 28))
    if scenario == "weekends":
        return anchor + timedelta(days=(5 - anchor.weekday()) % 7)
    return anchor


def posting_day(
    template: Template,
    scenario: str,
    nominal: date,
    slot: int,
    rng: Random,
) -> date:
    if scenario in {"leap_years", "month_ends", "overlapping_reporting_periods"}:
        return nominal
    if scenario == "weekends":
        if nominal.weekday() >= 5:
            day = 0 if template.workday_shift > 0 else 4
            return nominal + timedelta(days=(day - nominal.weekday() + 3) % 7 - 3)
        return nominal
    if scenario == "holidays":
        if (nominal.month, nominal.day) in template.holidays:
            return nominal + timedelta(days=template.workday_shift)
        return nominal
    if (
        scenario == "refunds"
        and nominal.day == monthrange(nominal.year, nominal.month)[1]
    ):
        return nominal
    if scenario == "variable_dates":
        pattern = (-2, 2, -1, 1) if template.workday_shift > 0 else (2, -1, 1, -2)
        return nominal + timedelta(days=pattern[slot % len(pattern)])
    return nominal + timedelta(days=rng.choice(template.drift))
