from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import fields, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from . import FREQUENCIES, SEEDS, VERSION, Case, Cutoff, generate, replay
from .model import content_bytes, content_digest, event_order
from .templates import TEMPLATES, slot_day


@pytest.fixture(scope="module")
def datasets() -> dict[str, tuple[Case, ...]]:
    return {split: generate(split, seed) for split, seed in SEEDS.items()}


def _primary(case: Case):
    return next(truth for truth in case.truth if truth.cutoff == case.primary_cutoff)


def _stream(case: Case, truth=None):
    return next(
        stream
        for stream in (truth or _primary(case)).streams
        if stream.stream_id == case.primary_stream_id
    )


def _tag(cases, tag):
    return tuple(case for case in cases if tag in case.scenarios)


def _rows(case: Case, truth=None):
    truth = truth or _primary(case)
    ids = set(_stream(case, truth).evidence_ids)
    return tuple(
        sorted(
            (row for row in replay(case, truth.cutoff).evidence if row.id in ids),
            key=lambda row: row.posted_date,
        )
    )


def test_frozen_manifest(datasets):
    manifest = json.loads(Path(__file__).with_name("manifest.json").read_text())
    assert manifest["version"] == VERSION
    assert manifest["truth_policy"]
    for split, cases in datasets.items():
        frozen = manifest["splits"][split]
        assert frozen["seed"] == SEEDS[split]
        assert frozen["perturbation_family"] == TEMPLATES[split].family
        assert frozen["case_ids"] == [case.id for case in cases]
        assert frozen["scenario_counts"] == Counter(
            tag for case in cases for tag in case.scenarios
        )
        assert frozen["case_count"] == len(cases)
        assert frozen["event_count"] == sum(len(case.events) for case in cases)
        assert frozen["cutoff_count"] == sum(len(case.truth) for case in cases)
        assert frozen["truth_track_count"] == sum(
            len(_primary(case).streams) for case in cases
        )
        assert frozen["related_case_counts"] == Counter(
            tag
            for case in cases
            if len(_primary(case).streams) > 1
            for tag in case.scenarios
        )
        assert frozen["primary_duplicate_pairs"] == sum(
            len(_primary(case).duplicate_pairs) for case in cases
        )
        assert frozen["content_sha256"] == content_digest(cases)
        assert frozen["evidence_sha256"] == content_digest(
            case.events for case in cases
        )
        assert frozen["truth_sha256"] == content_digest(case.truth for case in cases)
        for frequency in FREQUENCIES:
            tracks = [
                _stream(case) for case in cases if case.primary_frequency == frequency
            ]
            assert frozen["primary_tracks"][frequency] == {
                "subscription": sum(track.kind == "subscription" for track in tracks),
                "eligible_subscription": sum(track.eligible for track in tracks),
                "negative": sum(track.kind != "subscription" for track in tracks),
            }


def test_reproducible_and_seeded(datasets):
    for split, cases in datasets.items():
        assert generate(split, SEEDS[split]) == cases
        assert generate(split, SEEDS[split] + 1) != cases
    with pytest.raises(ValueError, match="Unknown fixture split"):
        generate("other", 1103)


def _partition(cases):
    rows = [
        event.evidence
        for case in cases
        for event in case.events
        if event.evidence is not None
    ]
    tracks = [track for case in cases for track in _primary(case).streams]
    return (
        {case.id for case in cases},
        {case.owner_id for case in cases},
        {source_id for case in cases for source_id in case.source_ids},
        {track.stream_id for track in tracks},
        {track.merchant_family for track in tracks},
        {row.card_id for row in rows},
        {row.institution_id for row in rows},
        {row.merchant_id for row in rows},
        {row.merchant for row in rows},
        {row.descriptor for row in rows},
        {row.posted_date for row in rows if row.posted_date is not None},
    )


def test_partitions_stay_disjoint_even_with_equal_seeds(datasets):
    for development, heldout in (
        (datasets["development"], datasets["heldout"]),
        (datasets["development"], generate("heldout", SEEDS["development"])),
    ):
        for dev_values, heldout_values in zip(
            _partition(development), _partition(heldout), strict=True
        ):
            assert (
                dev_values and heldout_values and dev_values.isdisjoint(heldout_values)
            )
    dev, held = TEMPLATES.values()
    assert dev.family != held.family
    assert set(dev.descriptors).isdisjoint(held.descriptors)
    assert set(dev.holidays).isdisjoint(held.holidays)
    assert (
        dev.workday_shift,
        dev.modification_slot,
        dev.pause_slot,
        dev.price_change_slot,
        dev.card_change_slot,
        dev.correction_delay,
        dev.credit_days,
    ) != (
        held.workday_shift,
        held.modification_slot,
        held.pause_slot,
        held.price_change_slot,
        held.card_change_slot,
        held.correction_delay,
        held.credit_days,
    )


@pytest.mark.parametrize("split", tuple(SEEDS))
def test_case_and_track_coverage(datasets, split):
    cases = datasets[split]
    assert cases == tuple(sorted(cases, key=lambda case: case.id))
    assert (
        len({case.id for case in cases})
        == len({case.owner_id for case in cases})
        == len(cases)
    )
    assert all(
        re.fullmatch("[0-9a-f]{32}", identifier)
        for case in cases
        for identifier in (
            case.id,
            case.owner_id,
            case.primary_stream_id,
            *case.source_ids,
        )
    )
    counts = Counter(tag for case in cases for tag in case.scenarios)
    required = {
        "normal",
        "hard_negative",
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
        "restaurants",
        "groceries",
        "bills",
        "installments",
        "transfers",
        "payments",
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
        "two_charge_annual",
        "disconnected_sources",
    }
    assert required <= counts.keys()
    assert min(counts[tag] for tag in required) >= 10
    for frequency in FREQUENCIES:
        same_cadence = [case for case in cases if case.primary_frequency == frequency]
        for is_positive in (True, False):
            independent = [
                case
                for case in same_cadence
                if (_stream(case).kind == "subscription") == is_positive
            ]
            assert len(independent) >= 100
            rows = [row for case in independent for row in _rows(case)]
            assert len({row.posted_date for row in rows}) > 100
            assert len({row.amount_cents for row in rows}) > 100
        assert len(_tag(same_cadence, "normal")) >= 30
        assert len(_tag(same_cadence, "hard_negative")) >= 100

    # Text and amount distributions overlap across classes. Candidate categories
    # such as actual utility or card payment codes remain observable evidence.
    regular = _tag(cases, "normal")
    irregular = _tag(cases, "irregular")
    assert {_stream(case).merchant_family for case in regular} == {
        _stream(case).merchant_family for case in irregular
    }
    assert {row.category for case in regular for row in _rows(case)} & {
        row.category for case in irregular for row in _rows(case)
    }


@pytest.mark.parametrize("split", tuple(SEEDS))
def test_replay_has_only_known_versions_and_business_dates(datasets, split):
    for case in datasets[split]:
        assert case.events == tuple(sorted(case.events, key=event_order))
        assert {event.sequence for event in case.events} == set(range(len(case.events)))
        for event in case.events:
            assert event.observed_at.tzinfo is UTC
            assert event.connection_id in case.source_ids
            if event.action == "health":
                assert (
                    event.health is not None
                    and event.evidence is None
                    and event.pending is None
                )
                assert event.provider_id is None
            elif event.action == "remove":
                assert (
                    event.health is None
                    and event.evidence is None
                    and event.pending is None
                )
                assert event.provider_id is not None
            else:
                assert event.evidence is not None and event.health is None
                assert (
                    event.evidence.id == event.source_id
                    and event.provider_id is not None
                )
                assert event.evidence.observed_at == event.observed_at
                assert isinstance(event.pending, bool)
        for truth in case.truth:
            cutoff = truth.cutoff
            assert cutoff.knowledge_at.tzinfo is UTC
            view = replay(case, cutoff)
            visible = {row.id: row for row in view.evidence}
            assert len(visible) == len(view.evidence)
            assert all(row.posted_date <= cutoff.as_of for row in view.evidence)
            assert all(row.observed_at <= cutoff.knowledge_at for row in view.evidence)
            assert all(
                source.last_sync_at is None
                or source.last_sync_at <= cutoff.knowledge_at
                for source in view.sources
            )
            assert all(
                source.covered_through is None or source.covered_through <= cutoff.as_of
                for source in view.sources
            )
            for track in truth.streams:
                assert set(track.evidence_ids) <= visible.keys()
                assert track.observed_slots == len(track.evidence_ids)
                if track.eligible:
                    assert track.kind == "subscription"
                    assert track.observed_slots >= 3
                    assert track.currency in {"CAD", "EUR", "USD"}
                if track.next_posted_renewal is not None:
                    assert track.renewal_status == "observable"
                    assert track.next_posted_renewal > cutoff.as_of
                    assert any(
                        event.evidence
                        and event.evidence.posted_date == track.next_posted_renewal
                        for event in case.events
                    )


def test_mutating_future_events_preserves_prior_detector_bytes(datasets):
    for cases in datasets.values():
        with_future = 0
        for case in cases[::27]:
            cutoff = case.primary_cutoff
            before = replay(case, cutoff)
            future = tuple(
                event
                for event in case.events
                if event.observed_at > cutoff.knowledge_at
            )
            with_future += bool(future)
            earlier = tuple(
                event
                for event in case.events
                if event.observed_at <= cutoff.knowledge_at
            )
            changed = tuple(
                replace(
                    event,
                    evidence=replace(event.evidence, amount_cents=937)
                    if event.evidence
                    else None,
                    health=replace(event.health, state="disconnected")
                    if event.health
                    else None,
                )
                for event in future
            )
            after = replay(
                replace(case, events=earlier + changed, truth=(), scenarios=()), cutoff
            )
            assert content_bytes(after) == content_bytes(before)
            assert content_bytes(
                replay(replace(case, events=earlier), cutoff)
            ) == content_bytes(before)
        assert with_future >= 40

    case = _tag(datasets["development"], "normal")[0]
    event = next(event for event in case.events if event.evidence is not None)
    cutoff = case.primary_cutoff
    future_post = replace(
        event,
        source_id="future-row",
        sequence=len(case.events),
        evidence=replace(
            event.evidence,
            id="future-row",
            posted_date=cutoff.as_of + timedelta(days=1),
        ),
    )
    changed_events = tuple(sorted(case.events + (future_post,), key=event_order))
    assert content_bytes(
        replay(replace(case, events=changed_events), cutoff)
    ) == content_bytes(replay(case, cutoff))
    assert {field.name for field in fields(replay(case, cutoff))} == {
        "evidence",
        "sources",
    }
    assert {field.name for field in fields(event.evidence)} == {
        "id",
        "card_id",
        "institution_id",
        "posted_date",
        "amount_cents",
        "currency",
        "currency_source",
        "merchant_id",
        "merchant",
        "descriptor",
        "category",
        "predecessor_id",
        "observed_at",
    }
    with pytest.raises(ValueError, match="local knowledge date"):
        Cutoff(datetime(2026, 3, 8, 3, tzinfo=UTC), date(2026, 3, 8))
    with pytest.raises(ValueError, match="must be UTC"):
        Cutoff(datetime(2026, 3, 8, 3), date(2026, 3, 8))


@pytest.mark.parametrize("split", tuple(SEEDS))
def test_modifications_removals_and_replacements(datasets, split):
    cases = datasets[split]
    for intervention in ("modifications", "removals", "unrelated_provider_ids"):
        for case in _tag(cases, intervention):
            before = _primary(case)
            after = next(
                truth
                for truth in case.truth
                if truth.cutoff.as_of == before.cutoff.as_of
                and truth.cutoff != before.cutoff
            )
            assert after.cutoff.knowledge_at > before.cutoff.knowledge_at
            old = {row.id: row for row in replay(case, before.cutoff).evidence}
            new = {row.id: row for row in replay(case, after.cutoff).evidence}
            if intervention == "modifications":
                changed = next(
                    event for event in case.events if event.action == "replace"
                )
                assert new.keys() == old.keys()
                original = next(
                    event
                    for event in case.events
                    if event.source_id == changed.source_id
                )
                assert changed.provider_id == original.provider_id
                assert (
                    new[changed.source_id].amount_cents
                    - old[changed.source_id].amount_cents
                    == 137
                )
                assert (
                    _stream(case, after).evidence_ids
                    == _stream(case, before).evidence_ids
                )
            else:
                removed = next(
                    event for event in case.events if event.action == "remove"
                )
                assert removed.source_id in old and removed.source_id not in new
                assert removed.source_id not in _stream(case, after).evidence_ids
                if intervention == "removals":
                    assert len(new) == len(old) - 1
                    assert (
                        _stream(case, after).observed_slots
                        == _stream(case, before).observed_slots - 1
                    )
                else:
                    (replacement_id,) = new.keys() - old.keys()
                    replacement = next(
                        event
                        for event in case.events
                        if event.source_id == replacement_id
                    )
                    assert replacement.provider_id != removed.provider_id
                    assert new[replacement_id].predecessor_id is None
                    assert (
                        new[replacement_id].amount_cents
                        == old[removed.source_id].amount_cents
                    )
                    assert replacement_id in _stream(case, after).evidence_ids
                    assert (
                        _stream(case, after).observed_slots
                        == _stream(case, before).observed_slots
                    )
    for case in _tag(cases, "pending_replacement"):
        pending = next(event for event in case.events if event.pending)
        posted = next(event for event in case.events if event.action == "replace")
        between = next(
            truth
            for truth in case.truth
            if pending.observed_at <= truth.cutoff.knowledge_at < posted.observed_at
        )
        assert {pending.source_id, posted.source_id}.isdisjoint(
            row.id for row in replay(case, between.cutoff).evidence
        )
        assert posted.evidence.predecessor_id == pending.source_id
        assert posted.source_id in _stream(case).evidence_ids
        assert pending.source_id not in _stream(case).evidence_ids


@pytest.mark.parametrize("split", tuple(SEEDS))
def test_calendar_and_lifecycle_scenarios(datasets, split):
    cases = datasets[split]
    template = TEMPLATES[split]
    assert slot_day(date(2024, 1, 31), "monthly", 1) == date(2024, 2, 29)
    assert slot_day(date(2024, 1, 31), "monthly", 2) == date(2024, 3, 31)
    assert slot_day(date(2024, 2, 29), "annual", 4) == date(2028, 2, 29)
    for case in _tag(cases, "weekends"):
        assert _stream(case).start.weekday() == 5
        assert all(row.posted_date.weekday() < 5 for row in _rows(case))
    for case in _tag(cases, "holidays"):
        first = _stream(case).start
        assert (first.month, first.day) in template.holidays
        assert _rows(case)[0].posted_date == first + timedelta(
            days=template.workday_shift
        )
    for case in _tag(cases, "month_ends"):
        first = _stream(case).start
        assert (first + timedelta(days=1)).day == 1
    for case in _tag(cases, "leap_years"):
        assert _rows(case)[0].posted_date == date(template.leap_year, 2, 29)
    for case in _tag(cases, "pauses"):
        missing_day = slot_day(
            _stream(case).start, case.primary_frequency, template.pause_slot
        )
        assert all(abs((row.posted_date - missing_day).days) > 2 for row in _rows(case))
        assert _stream(case).eligible
    for case in _tag(cases, "censored"):
        stream = _stream(case)
        assert (
            stream.renewal_status == "censored" and stream.next_posted_renewal is None
        )
        assert stream.end is None
    for case in _tag(cases, "possible_cancellation"):
        stream = _stream(case)
        assert stream.eligible and stream.renewal_status == "nonrenewing"
        assert stream.end < case.primary_cutoff.as_of
        assert stream.annual_cents is None and stream.next_posted_renewal is None
    for case in _tag(cases, "missing_history"):
        stream = _stream(case)
        assert _rows(case)[0].posted_date > stream.start
        assert (
            replay(case, case.primary_cutoff).sources[0].coverage_start > stream.start
        )
    for case in _tag(cases, "two_charge_annual"):
        stream = _stream(case)
        assert case.primary_frequency == "annual"
        assert stream.observed_slots == 2 and not stream.eligible
        assert stream.renewal_status == "observable"


@pytest.mark.parametrize("split", tuple(SEEDS))
def test_prices_actuals_and_overlapping_windows(datasets, split):
    cases = datasets[split]
    for case in _tag(cases, "amount_increases") + _tag(cases, "introductory_pricing"):
        rows = _rows(case)
        assert rows[0].amount_cents < rows[-1].amount_cents == rows[-2].amount_cents
    for case in _tag(cases, "amount_decreases"):
        rows = _rows(case)
        assert rows[0].amount_cents > rows[-1].amount_cents == rows[-2].amount_cents
    annual_count = dict(zip(FREQUENCIES, (52, 26, 12, 4, 2, 1), strict=True))
    for case in _tag(cases, "normal"):
        stream = _stream(case)
        amount = _rows(case)[-1].amount_cents
        assert stream.expected_price_cents == amount
        assert stream.annual_cents == amount * annual_count[case.primary_frequency]
        assert stream.monthly_cents == (stream.annual_cents + 6) // 12

    for case in (
        _tag(cases, "refunds") + _tag(cases, "reversals") + _tag(cases, "chargebacks")
    ):
        credit = next(
            event.evidence
            for event in case.events
            if event.evidence and event.evidence.amount_cents < 0
        )
        purchase = next(
            row
            for row in replay(case, case.truth[-1].cutoff).evidence
            if row.amount_cents > 0
            and row.posted_date
            == credit.posted_date
            - timedelta(
                days=TEMPLATES[split].credit_days[
                    next(
                        i
                        for i, tag in enumerate(("refunds", "reversals", "chargebacks"))
                        if tag in case.scenarios
                    )
                ]
            )
        )
        if "refunds" in case.scenarios and case.primary_frequency == "monthly":
            assert credit.posted_date.month != purchase.posted_date.month
            refund_cutoff = next(
                truth
                for truth in case.truth
                if truth.cutoff.as_of == credit.posted_date
            )
            amounts = {
                row.window: row.cents for row in _stream(case, refund_cutoff).posted_net
            }
            assert amounts["current"] == credit.amount_cents
            assert amounts["previous_month"] == purchase.amount_cents
        for truth in case.truth:
            visible = replay(case, truth.cutoff).evidence
            stream = _stream(case, truth)
            assert credit.id not in stream.evidence_ids
            if "reversals" in case.scenarios and credit in visible:
                assert purchase.id not in stream.evidence_ids
                assert purchase.amount_cents == -credit.amount_cents
            for net in stream.posted_net:
                window = next(
                    window for window in truth.windows if window.name == net.window
                )
                assert net.cents == sum(
                    row.amount_cents
                    for row in visible
                    if row.currency == net.currency
                    and window.start <= row.posted_date < window.end_exclusive
                )
    for case in _tag(cases, "overlapping_reporting_periods"):
        primary = _primary(case)
        assert primary.cutoff.as_of.day == 14
        stream = _stream(case)
        money = {row.window: row.cents for row in stream.posted_net}
        assert money["current"] == money["first_half"] > 0
        next_month = next(
            truth
            for truth in case.truth
            if truth.cutoff.as_of.day == 1 and truth.cutoff.as_of > primary.cutoff.as_of
        )
        full_month = next(
            row.cents
            for row in _stream(case, next_month).posted_net
            if row.window == "previous_month"
        )
        assert full_month >= money["first_half"]


@pytest.mark.parametrize("split", tuple(SEEDS))
def test_grouped_stream_scenarios_and_source_health(datasets, split):
    cases = datasets[split]
    for case in _tag(cases, "duplicates"):
        truth = _primary(case)
        assert len(truth.duplicate_pairs) == 1
        a, b = truth.streams
        assert a.merchant_family == b.merchant_family
        assert set(truth.duplicate_pairs[0]) == {a.stream_id, b.stream_id}
        assert a.canonical_stream_id == b.canonical_stream_id == case.primary_stream_id
        assert a.expected_price_cents == b.expected_price_cents
        assert b.annual_cents is None and not b.posted_net
    for case in _tag(cases, "simultaneous_plans"):
        truth = _primary(case)
        a, b = truth.streams
        assert a.merchant_family == b.merchant_family
        assert a.evidence_ids and b.evidence_ids
        assert a.stream_id != b.stream_id
        assert a.expected_price_cents != b.expected_price_cents
        assert not truth.duplicate_pairs
    for case in _tag(cases, "same_merchant_two_cards") + _tag(cases, "card_migration"):
        assert (
            len({row.card_id for row in replay(case, case.primary_cutoff).evidence})
            == 2
        )
    for case in _tag(cases, "changed_merchants"):
        assert len({row.merchant for row in _rows(case)}) == 2
        assert len({row.merchant_id for row in _rows(case)}) == 1
    for case in _tag(cases, "partial_bank_failures"):
        current = replay(case, case.primary_cutoff)
        assert {source.state for source in current.sources} == {"ready", "failed"}
        assert {row.card_id for row in current.evidence} == {
            card for source in current.sources for card in source.card_ids
        }
        assert len(_primary(case).streams) == 2 and _stream(case).eligible
        assert {
            source.state for source in replay(case, case.truth[-1].cutoff).sources
        } == {"ready"}
    for case in _tag(cases, "disconnected_sources"):
        assert not replay(case, case.primary_cutoff).evidence
        assert not _stream(case).eligible
    for case in _tag(cases, "currency_uncertainty"):
        stream = _stream(case)
        assert stream.observed_slots >= 3 and not stream.eligible
        assert (
            stream.currency is None
            and stream.monthly_cents is None
            and not stream.posted_net
        )
