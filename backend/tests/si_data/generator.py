"""Standard-library fixture generation from independent synthetic billing plans."""

from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from random import Random
from typing import Literal

from .model import (
    ANNUAL_COUNTS,
    FREQUENCIES,
    LOCAL_ZONE,
    Case,
    Cutoff,
    CutoffTruth,
    Event,
    Evidence,
    Frequency,
    Kind,
    SourceHealth,
    Split,
    StreamTruth,
    Window,
    WindowNet,
    event_order,
)
from .templates import (
    COMMON_CATEGORIES,
    NEGATIVE_SCENARIOS,
    POSITIVE_SCENARIOS,
    TEMPLATES,
    Template,
    enrollment,
    posting_day,
    slot_day,
)

TRACKS_PER_CLASS = 132
_SUPPORTED_CURRENCIES = {"USD", "CAD", "EUR"}
_ONE_DAY = timedelta(days=1)


def _at_local(day: date, hour: int = 12) -> datetime:
    return datetime.combine(day, time(hour), LOCAL_ZONE).astimezone(UTC)


def _opaque(rng: Random) -> str:
    return f"{rng.getrandbits(128):032x}"


@dataclass(frozen=True, slots=True)
class _Source:
    connection_id: str
    institution_id: str
    card_id: str


@dataclass(slots=True)
class _Ledger:
    rng: Random
    template: Template
    events: list[Event] = field(default_factory=list)
    providers: dict[str, str] = field(default_factory=dict)

    def source(self, earliest: date) -> _Source:
        source = _Source(*(_opaque(self.rng) for _ in range(3)))
        self.health(source, "ready", earliest - timedelta(days=7), None, None)
        return source

    def health(
        self,
        source: _Source,
        state: Literal["ready", "failed", "disconnected"],
        observed: date,
        since: date | None,
        through: date | None,
        *,
        hour: int = 12,
    ) -> None:
        instant = _at_local(observed, hour)
        health = SourceHealth(
            source.connection_id,
            (source.card_id,),
            state,
            _at_local(through) if through is not None else None,
            since,
            through,
        )
        self.events.append(
            Event(
                instant,
                len(self.events),
                "health",
                source.connection_id,
                source.connection_id,
                health=health,
            )
        )

    def add(
        self,
        source: _Source,
        row: Evidence,
        action: Literal["add", "replace"] = "add",
        *,
        pending: bool = False,
        replaces: str | None = None,
    ) -> Evidence:
        if row.id not in self.providers:
            self.providers[row.id] = _opaque(self.rng)
        self.events.append(
            Event(
                row.observed_at,
                len(self.events),
                action,
                row.id,
                source.connection_id,
                row,
                pending,
                replaces,
                provider_id=self.providers[row.id],
            )
        )
        return row

    def remove(self, source: _Source, row: Evidence, when: datetime) -> None:
        self.events.append(
            Event(
                when,
                len(self.events),
                "remove",
                row.id,
                source.connection_id,
                provider_id=self.providers[row.id],
            )
        )

    def row(
        self,
        source: _Source,
        posted: date,
        amount: int,
        currency: str | None,
        provenance: str,
        merchant_id: str,
        merchant: str,
        category: str,
        delay: int,
    ) -> Evidence:
        descriptor = self.rng.choice(self.template.descriptors).format(
            name=merchant,
            serial=self.rng.randrange(10000),
        )
        return Evidence(
            _opaque(self.rng),
            source.card_id,
            source.institution_id,
            posted,
            amount,
            currency,
            provenance,
            merchant_id,
            merchant,
            descriptor,
            category,
            None,
            _at_local(posted + timedelta(days=delay)),
        )


@dataclass(frozen=True, slots=True)
class _Slot:
    """One economic purchase slot, with oracle-authored successive representations."""

    source: _Source
    versions: tuple[Evidence, ...]
    removed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class _Credit:
    target: _Slot
    row: Evidence
    voids_purchase: bool


@dataclass(frozen=True, slots=True)
class _Plan:
    id: str
    merchant_family: str
    kind: Kind
    frequency: Frequency | None
    start: date
    end: date | None
    slots: tuple[_Slot, ...]
    credits: tuple[_Credit, ...] = ()
    duplicate_of: str | None = None


def _record_purchase(
    ledger: _Ledger,
    source: _Source,
    row: Evidence,
    intervention: str,
) -> _Slot:
    posted = row.posted_date
    assert posted is not None
    if intervention == "pending_replacement":
        pending = replace(
            row,
            id=_opaque(ledger.rng),
            posted_date=None,
            amount_cents=row.amount_cents + 25,
            observed_at=_at_local(posted - timedelta(days=2)),
        )
        ledger.add(source, pending, pending=True)
        row = replace(row, predecessor_id=pending.id)
        ledger.add(source, row, "replace", replaces=pending.id)
        return _Slot(source, (row,))

    ledger.add(source, row)
    corrected_at = _at_local(posted + timedelta(days=ledger.template.correction_delay))
    if intervention == "modifications":
        correction = replace(
            row, observed_at=corrected_at, amount_cents=row.amount_cents + 137
        )
        ledger.add(source, correction, "replace")
        return _Slot(source, (row, correction))
    if intervention == "unrelated_provider_ids":
        ledger.remove(source, row, corrected_at)
        replacement = replace(row, id=_opaque(ledger.rng), observed_at=corrected_at)
        ledger.add(source, replacement)
        return _Slot(source, (row, replacement))
    if intervention == "removals":
        ledger.remove(source, row, corrected_at)
        return _Slot(source, (row,), corrected_at)
    return _Slot(source, (row,))


def _calendar(
    template: Template,
    scenario: str,
    anchor: date,
    frequency: Frequency,
    slots: range,
    rng: Random,
) -> tuple[date, ...]:
    return tuple(
        posting_day(template, scenario, slot_day(anchor, frequency, index), index, rng)
        for index in slots
    )


def _build_plan(
    ledger: _Ledger,
    sources: tuple[_Source, ...],
    *,
    kind: Kind,
    frequency: Frequency,
    scenario: str,
    dates: tuple[date, ...],
    anchor: date,
    merchant: str,
    merchant_id: str,
    category: str,
    price: int,
    currency: str,
    primary_index: int,
    recovery_day: date | None = None,
) -> _Plan:
    template, rng = ledger.template, ledger.rng
    recurring = kind == "subscription"
    recorded: list[_Slot] = []
    end = None
    increase = price // 4 + rng.randint(*template.fee_delta)
    uncertain_currency = (
        rng.choice(
            (
                ("legacy_unknown", "USD"),
                ("missing", None),
                ("unsupported", "JPY"),
            )
        )
        if scenario == "currency_uncertainty"
        else None
    )
    for index, day in enumerate(dates):
        if scenario == "missing_history" and index < 2:
            continue
        if scenario == "pauses" and index == template.pause_slot:
            continue
        if scenario in {
            "nonrenewing",
            "possible_cancellation",
            "censored",
            "disconnected_sources",
        } and (index > primary_index):
            if scenario in {"nonrenewing", "possible_cancellation"}:
                end = dates[primary_index]
            break

        source = (
            sources[-1]
            if (scenario == "card_migration" and index >= template.card_change_slot)
            else sources[0]
        )
        amount = price + (rng.choice((-125, 0, 125, 275)) if kind == "habitual" else 0)
        if index >= template.price_change_slot and scenario == "amount_increases":
            amount += increase
        if index >= template.price_change_slot and scenario == "amount_decreases":
            amount = price * 3 // 4
        if index < template.price_change_slot and scenario == "introductory_pricing":
            amount = max(1, price // template.intro_divisor)
        provenance, money_currency = uncertain_currency or ("explicit", currency)
        name = merchant
        if scenario == "changed_merchants" and index >= 3:
            name = f"{merchant} {template.rename}"
        delay = rng.choice((0, 1, 1, 2))
        if recovery_day is not None and index > primary_index:
            delay = max(delay, (recovery_day - day).days)
        row = ledger.row(
            source,
            day,
            amount,
            money_currency,
            provenance,
            merchant_id,
            name,
            category,
            delay,
        )
        if kind == "installment" and index % 2 == template.category_offset:
            row = replace(
                row, descriptor=f"{row.descriptor} {index + 1} OF {len(dates)}"
            )
        intervention = scenario if index == template.modification_slot else ""
        recorded.append(_record_purchase(ledger, source, row, intervention))

        if kind == "habitual" or (
            kind == "unclassified" and index % 2 == template.category_offset
        ):
            extra_day = day + timedelta(days=template.side_track_offset)
            extra = ledger.row(
                source,
                extra_day,
                rng.randint(200, price + 600),
                currency,
                "explicit",
                merchant_id,
                merchant,
                category,
                1,
            )
            recorded.append(_Slot(source, (ledger.add(source, extra),)))

    credits: tuple[_Credit, ...] = ()
    if scenario in {"refunds", "reversals", "chargebacks"}:
        target = recorded[template.modification_slot]
        purchase = target.versions[0]
        assert purchase.posted_date is not None
        credit_amount = (
            purchase.amount_cents
            if scenario == "reversals"
            else purchase.amount_cents // 3
        )
        days = template.credit_days[
            ("refunds", "reversals", "chargebacks").index(scenario)
        ]
        credit = ledger.row(
            target.source,
            purchase.posted_date + timedelta(days=days),
            -credit_amount,
            currency,
            "explicit",
            merchant_id,
            merchant,
            category,
            1,
        )
        credit = replace(
            credit, descriptor=f"{credit.descriptor} {scenario[:-1].upper()}"
        )
        credits = (
            _Credit(target, ledger.add(target.source, credit), scenario == "reversals"),
        )
    return _Plan(
        _opaque(rng),
        merchant,
        kind,
        frequency if recurring or kind in {"installment", "bill"} else None,
        anchor,
        end or (dates[-1] if kind == "installment" else None),
        tuple(recorded),
        credits,
    )


def _duplicate(ledger: _Ledger, plan: _Plan, source: _Source) -> _Plan:
    slots = []
    for slot in plan.slots:
        row = slot.versions[0]
        duplicate = replace(
            row,
            id=_opaque(ledger.rng),
            card_id=source.card_id,
            institution_id=source.institution_id,
        )
        slots.append(_Slot(source, (ledger.add(source, duplicate),)))
    return replace(
        plan, id=_opaque(ledger.rng), slots=tuple(slots), duplicate_of=plan.id
    )


def _windows(as_of: date) -> tuple[Window, ...]:
    month_start = as_of.replace(day=1)
    prior_start = (month_start - _ONE_DAY).replace(day=1)
    common_days = min(as_of.day, (month_start - prior_start).days)
    return (
        Window("current", month_start, as_of + _ONE_DAY),
        Window("comparison", prior_start, prior_start + timedelta(days=common_days)),
        Window("previous_month", prior_start, month_start),
        Window(
            "first_half", month_start, month_start + timedelta(days=min(14, as_of.day))
        ),
    )


def _visible(slot: _Slot, cutoff: Cutoff, inactive: frozenset[str]) -> Evidence | None:
    """Oracle selection from one plan slot. No grouping or cadence inference."""
    if slot.source.connection_id in inactive or (
        slot.removed_at is not None and slot.removed_at <= cutoff.knowledge_at
    ):
        return None
    for row in reversed(slot.versions):
        if row.observed_at <= cutoff.knowledge_at:
            return (
                row
                if row.posted_date is not None and row.posted_date <= cutoff.as_of
                else None
            )
    return None


def _currency(row: Evidence) -> str | None:
    if (
        row.currency_source in {"explicit", "owner_confirmed"}
        and row.currency in _SUPPORTED_CURRENCIES
    ):
        return row.currency
    return None


def _truth(
    plan: _Plan,
    cutoff: Cutoff,
    windows: tuple[Window, ...],
    inactive: frozenset[str],
) -> StreamTruth:
    available = {slot: _visible(slot, cutoff, inactive) for slot in plan.slots}
    credited = tuple(
        credit
        for credit in plan.credits
        if available[credit.target] is not None
        and credit.row.observed_at <= cutoff.knowledge_at
        and credit.row.posted_date is not None
        and credit.row.posted_date <= cutoff.as_of
    )
    voided = {credit.target for credit in credited if credit.voids_purchase}
    supporting = tuple(
        sorted(
            (
                row
                for slot, row in available.items()
                if row is not None and slot not in voided
            ),
            key=lambda row: (row.posted_date, row.id),
        )
    )
    latest = supporting[-1] if supporting else None
    currency = _currency(latest) if latest is not None else None
    recurring = plan.kind == "subscription"
    expected = latest.amount_cents if recurring and currency is not None else None
    valid_slots = (
        sum(_currency(row) == currency for row in supporting) if currency else 0
    )
    annual = None
    if (
        expected is not None
        and plan.frequency is not None
        and plan.duplicate_of is None
        and (plan.end is None or cutoff.as_of <= plan.end)
    ):
        annual = expected * ANNUAL_COUNTS[plan.frequency]

    money_rows = tuple(row for row in available.values() if row is not None) + tuple(
        credit.row for credit in credited
    )
    totals = ()
    if plan.duplicate_of is None and plan.kind not in {"transfer", "card_payment"}:
        currencies = sorted(
            {code for row in money_rows if (code := _currency(row)) is not None}
        )
        totals = tuple(
            WindowNet(
                window.name,
                code,
                sum(
                    row.amount_cents
                    for row in money_rows
                    if _currency(row) == code
                    and window.start <= row.posted_date < window.end_exclusive
                ),
            )
            for window in windows
            for code in currencies
        )

    future = sorted(
        slot.versions[-1].posted_date
        for slot in plan.slots
        if slot.removed_at is None
        and slot.source.connection_id not in inactive
        and slot.versions[-1].posted_date is not None
        and slot.versions[-1].posted_date > cutoff.as_of
    )
    renewal_status: Literal["observable", "nonrenewing", "censored", "not_applicable"]
    if not recurring:
        renewal_status = "not_applicable"
    elif future:
        renewal_status = "observable"
    else:
        renewal_status = "nonrenewing" if plan.end is not None else "censored"
    return StreamTruth(
        plan.id,
        plan.merchant_family,
        plan.kind,
        plan.frequency,
        plan.start,
        plan.end,
        tuple(row.id for row in supporting),
        len(supporting),
        recurring and valid_slots >= 3,
        currency,
        expected,
        (annual + 6) // 12 if annual is not None else None,
        annual,
        renewal_status,
        future[0] if recurring and future else None,
        totals,
        plan.duplicate_of or plan.id,
    )


def _cutoff_truth(
    plans: tuple[_Plan, ...],
    cutoff: Cutoff,
    disconnected: dict[str, datetime],
) -> CutoffTruth:
    windows = _windows(cutoff.as_of)
    inactive = frozenset(
        source for source, when in disconnected.items() if when <= cutoff.knowledge_at
    )
    streams = tuple(_truth(plan, cutoff, windows, inactive) for plan in plans)
    seen = {stream.stream_id for stream in streams if stream.evidence_ids}
    pairs = tuple(
        sorted(
            tuple(sorted((plan.id, plan.duplicate_of)))
            for plan in plans
            if plan.duplicate_of in seen and plan.id in seen
        )
    )
    return CutoffTruth(cutoff, windows, streams, pairs)


def _make_case(
    template: Template,
    rng: Random,
    frequency: Frequency,
    scenario: str,
    kind: Kind,
    category: str,
) -> Case:
    ledger = _Ledger(rng, template)
    case_id, owner_id, merchant_id = (_opaque(rng) for _ in range(3))
    merchant = rng.choice(template.merchants)
    currency = rng.choice(("USD", "USD", "CAD", "EUR"))
    price = rng.randint(425, 16500)
    anchor = enrollment(template, scenario, rng)
    if scenario == "overlapping_reporting_periods":
        anchor = anchor.replace(day=rng.randint(5, 10))
    if scenario == "refunds" and frequency == "monthly":
        anchor = anchor.replace(month=rng.choice((1, 3, 5, 7, 8, 10, 12)), day=31)
    count = rng.randint(7, 9)
    primary_index = 1 if scenario == "two_charge_annual" else rng.choice((4, 5))
    if scenario == "possible_cancellation":
        primary_index = 4
    if scenario == "overlapping_reporting_periods":
        target = slot_day(anchor, frequency, primary_index)
        if target.day > 12:
            anchor += timedelta(days=9 - target.day)
    dates = _calendar(template, scenario, anchor, frequency, range(count), rng)
    if scenario == "missing_history":
        primary_index = 4
    if scenario in {"modifications", "unrelated_provider_ids", "removals"}:
        primary_index = template.modification_slot
    if scenario == "pending_replacement":
        primary_index = template.modification_slot + 1

    first_source = ledger.source(min(dates) - timedelta(days=14))
    second_source = (
        ledger.source(min(dates) - timedelta(days=14))
        if scenario
        in {
            "duplicates",
            "partial_bank_failures",
            "card_migration",
            "same_merchant_two_cards",
        }
        else None
    )
    sources = (
        (first_source,) if second_source is None else (first_source, second_source)
    )
    late_day = dates[-1] + timedelta(days=16)
    plan = _build_plan(
        ledger,
        sources,
        kind=kind,
        frequency=frequency,
        scenario=scenario,
        dates=dates,
        anchor=anchor,
        merchant=merchant,
        merchant_id=merchant_id,
        category=category,
        price=price,
        currency=currency,
        primary_index=primary_index,
        recovery_day=late_day if scenario == "partial_bank_failures" else None,
    )
    plans = (plan,)
    if scenario == "duplicates":
        assert second_source is not None
        plans += (_duplicate(ledger, plan, second_source),)
    elif scenario in {
        "simultaneous_plans",
        "same_merchant_two_cards",
        "partial_bank_failures",
    }:
        second_anchor = anchor + timedelta(days=template.side_track_offset)
        second_dates = _calendar(
            template, "normal", second_anchor, frequency, range(count), rng
        )
        second_merchant = merchant
        second_merchant_id = merchant_id
        if scenario == "partial_bank_failures":
            second_merchant = rng.choice(
                tuple(name for name in template.merchants if name != merchant)
            )
            second_merchant_id = _opaque(rng)
        plans += (
            _build_plan(
                ledger,
                (sources[-1],),
                kind="subscription",
                frequency=frequency,
                scenario="normal",
                dates=second_dates,
                anchor=second_anchor,
                merchant=second_merchant,
                merchant_id=second_merchant_id,
                category=category,
                price=price + rng.randint(150, 1900),
                currency=currency,
                primary_index=primary_index,
            ),
        )

    primary_day = dates[primary_index] + timedelta(days=2)
    primary_knowledge = _at_local(primary_day, 21)
    if scenario == "possible_cancellation":
        primary_day = dates[primary_index + 2] + timedelta(days=8)
        primary_knowledge = _at_local(primary_day, 21)
    if scenario == "overlapping_reporting_periods":
        primary_day = dates[primary_index].replace(day=14)
        primary_knowledge = _at_local(primary_day + _ONE_DAY, 8)

    primary = Cutoff(primary_knowledge, primary_day)
    early_day = dates[1] + timedelta(days=2)
    cutoffs = {
        primary,
        Cutoff(_at_local(early_day, 21), early_day),
        Cutoff(_at_local(late_day, 21), late_day),
    }
    for credit in plan.credits:
        credit_day = credit.row.posted_date
        assert credit_day is not None
        cutoffs.add(Cutoff(credit.row.observed_at, credit_day))
    if scenario in {"modifications", "unrelated_provider_ids", "removals"}:
        revised_at = dates[primary_index] + timedelta(days=template.correction_delay)
        cutoffs.add(Cutoff(_at_local(revised_at, 21), primary_day))
    if scenario == "pending_replacement":
        action_date = dates[template.modification_slot]
        before_posting = action_date - _ONE_DAY
        cutoffs.add(Cutoff(_at_local(before_posting, 21), before_posting))
    if scenario == "overlapping_reporting_periods":
        month_end = primary_day.replace(
            day=monthrange(primary_day.year, primary_day.month)[1]
        )
        cutoffs.add(Cutoff(_at_local(month_end + _ONE_DAY, 8), month_end))
        cutoffs.add(Cutoff(_at_local(month_end + _ONE_DAY, 21), month_end + _ONE_DAY))

    disconnected = {}
    for source in sources:
        coverage_start = dates[2] if scenario == "missing_history" else min(dates)
        if coverage_start <= early_day:
            ledger.health(
                source, "ready", early_day, coverage_start, early_day, hour=18
            )
        state = "ready"
        if source == first_source:
            if scenario == "partial_bank_failures":
                state = "failed"
            elif scenario == "disconnected_sources":
                state = "disconnected"
                disconnected[source.connection_id] = _at_local(primary_day, 18)
        ledger.health(source, state, primary_day, coverage_start, primary_day, hour=18)
        if state != "disconnected":
            ledger.health(source, "ready", late_day, coverage_start, late_day, hour=18)

    tags = {"normal" if scenario == "normal" else scenario}
    if kind != "subscription":
        tags.add("hard_negative")
    if scenario == "possible_cancellation":
        tags.add("nonrenewing")
    if scenario == "same_merchant_two_cards":
        tags.add("simultaneous_plans")
    return Case(
        case_id,
        tuple(sorted(tags)),
        owner_id,
        tuple(sorted(source.connection_id for source in sources)),
        frequency,
        plan.id,
        primary,
        tuple(sorted(ledger.events, key=event_order)),
        tuple(
            _cutoff_truth(plans, cutoff, disconnected)
            for cutoff in sorted(
                cutoffs,
                key=lambda item: (item.knowledge_at, item.as_of),
            )
        ),
    )


def generate(split: Split, seed: int) -> tuple[Case, ...]:
    """Generate one split. Only the manifest's seed identifies frozen v1 data."""
    if split not in TEMPLATES:
        raise ValueError(f"Unknown fixture split: {split!r}")
    template = TEMPLATES[split]
    # The split namespace makes even equal caller-supplied seeds independent.
    rng = Random(f"{template.family}:{seed}")
    cases = []
    for cadence_index, frequency in enumerate(FREQUENCIES):
        for index in range(TRACKS_PER_CLASS):
            positive_rng = Random(rng.getrandbits(128))
            negative_rng = Random(rng.getrandbits(128))
            if frequency == "annual" and index < 12:
                scenario = "two_charge_annual"
            elif index < 44:
                scenario = "normal"
            else:
                scenario = POSITIVE_SCENARIOS[
                    (index - 44 + cadence_index * 9) % len(POSITIVE_SCENARIOS)
                ]
            category = positive_rng.choice(COMMON_CATEGORIES)
            cases.append(
                _make_case(
                    template,
                    positive_rng,
                    frequency,
                    scenario,
                    "subscription",
                    category,
                )
            )
            negative, kind, category = NEGATIVE_SCENARIOS[
                index % len(NEGATIVE_SCENARIOS)
            ]
            cases.append(
                _make_case(template, negative_rng, frequency, negative, kind, category)
            )
    return tuple(sorted(cases, key=lambda case: case.id))
