"""Pure resolution keeps historical recognition separate from forecasts."""

from dataclasses import replace
from datetime import date, timedelta

import pytest

from app.reporting.domain import (
    Confidence,
    Frequency,
    Lifecycle,
    Money,
    Reason,
    StreamKind,
)
from app.subscriptions.decisions import (
    DecisionCommand,
    DecisionSettings,
    next_settings,
)
from app.subscriptions.cadence import slot_at
from app.subscriptions.detection import DetectionConfig, Prediction, detect
from app.subscriptions.grouping import group
from app.subscriptions.reconcile import Link, resolve
from tests.services.test_si_cadence import posting


def prediction(
    *,
    key: str = "candidate",
    confidence: Confidence = Confidence.HIGH,
    kind: StreamKind = StreamKind.SUBSCRIPTION,
) -> Prediction:
    return Prediction(
        key,
        ("jan", "feb", "mar"),
        kind,
        Frequency.MONTHLY,
        date(2026, 1, 5),
        confidence,
        Money("USD", 1200),
        date(2026, 4, 5),
        (),
        (),
        "2",
        "1",
    )


def link(
    *,
    key: str | None = "candidate",
    last_posted: date = date(2026, 3, 5),
    covered_through: date = date(2026, 3, 10),
    source_ready: bool = True,
) -> Link:
    return Link(
        "stable",
        key,
        ("jan", "feb", "mar"),
        last_posted,
        covered_through,
        source_ready,
    )


def test_active_high_stream_has_distinct_history_and_future_projection():
    (resolved,) = resolve((prediction(),), (), (link(),), date(2026, 3, 10))
    assert resolved.stream_id == "stable"
    assert resolved.lifecycle is Lifecycle.ACTIVE
    assert resolved.historically_recognized
    assert resolved.included
    assert resolved.expected == Money("USD", 1200)
    assert resolved.next_date == date(2026, 4, 5)


def test_annual_group_detection_near_date_max_resolves_future_slot():
    as_of = date(9999, 12, 20)
    rows = tuple(posting(str(year), date(year, 12, 31)) for year in (9996, 9997, 9998))
    (detected,) = detect(group(rows, as_of), as_of, DetectionConfig())
    assert detected.confidence is Confidence.HIGH
    assert detected.frequency is Frequency.ANNUAL
    assert detected.expected == Money("USD", 1200)
    assert detected.next_date == date(9999, 12, 31)
    stream = Link(
        "stable", detected.key, detected.evidence_ids, date(9998, 12, 31), as_of
    )
    (resolved,) = resolve((detected,), (), (stream,), as_of)
    assert resolved.lifecycle is Lifecycle.ACTIVE
    assert resolved.historically_recognized
    assert resolved.included
    assert resolved.expected == Money("USD", 1200)
    assert resolved.next_date == date(9999, 12, 31)


def test_last_posting_near_date_max_does_not_overflow_alignment():
    annual = replace(
        prediction(),
        frequency=Frequency.ANNUAL,
        anchor=date(9997, 12, 30),
        next_date=None,
    )
    stream = Link(
        "stable", annual.key, annual.evidence_ids, date(9999, 12, 30), date.max
    )
    (resolved,) = resolve((annual,), (), (stream,), date.max)
    assert resolved.lifecycle is Lifecycle.ACTIVE
    assert resolved.historically_recognized
    assert not resolved.included and resolved.next_date is None


def test_foreign_currency_override_saved_before_evidence_cannot_project():
    as_of = date(2026, 3, 10)
    rows = tuple(
        posting(name, date(2026, month, 5))
        for month, name in enumerate(("jan", "feb", "mar"), start=1)
    )
    (detected,) = detect(group(rows, as_of), as_of, DetectionConfig())
    assert detected.confidence is Confidence.HIGH
    assert detected.expected == Money("USD", 1200)
    stream = Link(
        "stable", detected.key, detected.evidence_ids, date(2026, 3, 5), as_of
    )
    edited = next_settings(
        DecisionSettings("stable"),
        DecisionCommand(
            "stable", 0, 0, 1, "edit", date(2026, 3, 7), expected=Money("EUR", 1800)
        ),
        None,
    )
    hydrated = DecisionSettings(
        "stable",
        version=edited.version,
        effective_date=edited.effective_date,
        expected=edited.expected,
        confirmed=True,
        confirmed_frequency=Frequency.MONTHLY,
    )
    for choice in (edited, hydrated):
        (result,) = resolve((detected,), (choice,), (stream,), as_of)
        assert result.lifecycle is Lifecycle.ACTIVE
        assert result.historically_recognized
        assert not result.included and result.next_date is None
        assert result.expected is None
        assert result.decision is choice
        (conflict,) = tuple(
            reason for reason in result.reasons if reason.code == "currency_conflict"
        )
        facts = dict(conflict.facts)
        assert facts["detected_currency"] == "USD"
        assert facts["override_currency"] == "EUR"


def test_corrected_currency_needs_new_confirmation_even_without_override():
    as_of = date(2026, 3, 10)
    usd_rows = tuple(
        posting(name, date(2026, month, 5))
        for month, name in enumerate(("jan", "feb", "mar"), start=1)
    )
    cad_rows = tuple(replace(row, currency="CAD") for row in usd_rows)
    (usd,) = detect(group(usd_rows, as_of), as_of, DetectionConfig())
    (cad,) = detect(group(cad_rows, as_of), as_of, DetectionConfig())
    assert usd.expected == Money("USD", 1200)
    assert cad.expected == Money("CAD", 1200)
    assert usd.frequency is cad.frequency is Frequency.MONTHLY
    confirmed_usd = next_settings(
        DecisionSettings("stable"),
        DecisionCommand("stable", 0, 0, 1, "confirm", date(2026, 3, 6)),
        usd,
    )
    usd_override = next_settings(
        DecisionSettings("stable"),
        DecisionCommand(
            "stable", 0, 0, 1, "edit", date(2026, 3, 5), expected=Money("USD", 1800)
        ),
        usd,
    )
    confirmed_usd_override = next_settings(
        usd_override,
        DecisionCommand(
            "stable", 0, usd_override.version, 1, "confirm", date(2026, 3, 6)
        ),
        usd,
    )
    stream = Link("stable", cad.key, cad.evidence_ids, date(2026, 3, 5), as_of)
    edited_cad_amount = next_settings(
        confirmed_usd,
        DecisionCommand(
            "stable",
            0,
            confirmed_usd.version,
            1,
            "edit",
            date(2026, 3, 7),
            expected=Money("CAD", 1800),
        ),
        cad,
    )
    for choice in (confirmed_usd, confirmed_usd_override, edited_cad_amount):
        (result,) = resolve((cad,), (choice,), (stream,), as_of)
        assert result.lifecycle is Lifecycle.ACTIVE
        assert result.historically_recognized
        assert not result.included and result.next_date is None
        assert result.expected is None
        assert any(reason.code == "currency_conflict" for reason in result.reasons)

    confirmed_cad = next_settings(
        edited_cad_amount,
        DecisionCommand("stable", 0, edited_cad_amount.version, 1, "confirm", as_of),
        cad,
    )
    (restored,) = resolve((cad,), (confirmed_cad,), (stream,), as_of)
    assert confirmed_cad.confirmed_currency == "CAD"
    assert restored.historically_recognized and restored.included
    assert restored.expected == Money("CAD", 1800)
    assert restored.next_date == date(2026, 4, 5)


@pytest.mark.parametrize("override_currency", ("USD", "EUR"))
def test_missing_detected_currency_cannot_borrow_manual_amount_for_forecast(
    override_currency,
):
    as_of = date(2026, 3, 10)
    rows = (
        posting("jan", date(2026, 1, 5), category="Utilities"),
        posting("feb", date(2026, 2, 5), category="Utilities"),
        posting("mar", date(2026, 3, 5), category="Utilities"),
        posting("extra", date(2026, 3, 6), category="Utilities"),
    )
    (detected,) = detect(group(rows, as_of), as_of, DetectionConfig())
    assert detected.kind is StreamKind.BILL
    assert detected.confidence is Confidence.POSSIBLE
    assert detected.frequency is Frequency.MONTHLY
    assert detected.expected is None and detected.next_date is None
    assert any(reason.code == "unmatched_purchase" for reason in detected.reasons)
    assert not any(reason.code == "uncertain_currency" for reason in detected.reasons)
    stream = Link(
        "stable", detected.key, detected.evidence_ids, date(2026, 3, 6), as_of
    )
    edited = next_settings(
        DecisionSettings("stable"),
        DecisionCommand(
            "stable",
            0,
            0,
            1,
            "edit",
            date(2026, 3, 7),
            expected=Money(override_currency, 1800),
        ),
        None,
    )
    with pytest.raises(ValueError, match="currency"):
        next_settings(
            edited,
            DecisionCommand("stable", 0, edited.version, 1, "confirm", as_of),
            detected,
        )
    hydrated = DecisionSettings(
        "stable",
        version=edited.version,
        effective_date=edited.effective_date,
        expected=edited.expected,
        confirmed=True,
        confirmed_frequency=Frequency.MONTHLY,
        confirmed_currency=override_currency,
    )
    (result,) = resolve((detected,), (hydrated,), (stream,), as_of)
    assert result.lifecycle is Lifecycle.ACTIVE
    assert result.historically_recognized
    assert not result.included and result.next_date is None
    assert result.expected is None
    assert result.decision is hydrated
    assert Reason("currency_unverified") in result.reasons


def test_missing_detected_currency_blocks_old_confirmation_without_override():
    as_of = date(2026, 3, 10)
    uncertain = replace(prediction(kind=StreamKind.BILL), expected=None, next_date=None)
    old_confirmation = DecisionSettings(
        "stable",
        1,
        as_of,
        confirmed=True,
        confirmed_frequency=Frequency.MONTHLY,
        confirmed_currency="USD",
    )
    (resolved,) = resolve((uncertain,), (old_confirmation,), (link(),), as_of)
    assert resolved.historically_recognized
    assert not resolved.included and resolved.next_date is None
    assert resolved.expected is None
    assert Reason("currency_unverified") in resolved.reasons


@pytest.mark.parametrize(
    ("detected_amount", "override_amount", "confirmed", "should_include"),
    (
        (Money("USD", 1200), None, False, True),
        (Money("USD", 1200), Money("USD", 1800), False, True),
        (Money("USD", 1200), Money("EUR", 1800), False, False),
        (Money("USD", 1200), Money("USD", 1800), True, True),
        (None, None, False, False),
        (None, Money("USD", 1800), False, False),
        (None, Money("USD", 1800), True, False),
    ),
)
def test_forward_money_needs_detected_currency_and_future_date(
    detected_amount, override_amount, confirmed, should_include
):
    as_of = date(2026, 3, 10)
    detected = replace(prediction(), expected=detected_amount)
    choice = DecisionSettings(
        "stable",
        1,
        as_of,
        expected=override_amount,
        confirmed=confirmed,
        confirmed_frequency=Frequency.MONTHLY if confirmed else None,
        confirmed_currency="USD" if confirmed else None,
        confirmed_anchor=date(2026, 1, 5) if confirmed else None,
    )
    (result,) = resolve((detected,), (choice,), (link(),), as_of)
    assert result.included is should_include
    assert (result.next_date is not None) is should_include
    if not should_include and (
        detected_amount is None or override_amount == Money("EUR", 1800)
    ):
        assert result.expected is None


@pytest.mark.parametrize(
    ("as_of", "status"),
    (
        (date(2026, 4, 10), Lifecycle.LATE),
        (date(2026, 5, 10), Lifecycle.POSSIBLY_CANCELED),
    ),
)
def test_healthy_covered_misses_keep_history_but_end_forward_totals(as_of, status):
    (resolved,) = resolve((prediction(),), (), (link(covered_through=as_of),), as_of)
    assert resolved.lifecycle is status
    assert resolved.historically_recognized
    assert not resolved.included
    assert resolved.next_date is None


def test_incomplete_or_unready_source_never_projects_an_overdue_slot():
    as_of = date(2026, 5, 10)
    stale = resolve((prediction(),), (), (link(),), as_of)[0]
    unready = resolve(
        (prediction(),), (), (link(covered_through=as_of, source_ready=False),), as_of
    )[0]
    assert stale.lifecycle is Lifecycle.UNSUPPORTED
    assert unready.lifecycle is Lifecycle.UNSUPPORTED
    assert not stale.included and stale.next_date is None
    assert not unready.included and unready.next_date is None
    assert stale.historically_recognized
    assert unready.historically_recognized


def test_removed_evidence_cannot_be_recognized_from_a_stale_prediction():
    empty_link = replace(link(), evidence_ids=(), last_posted=None)
    (resolved,) = resolve((prediction(),), (), (empty_link,), date(2026, 3, 10))
    assert resolved.lifecycle is Lifecycle.UNSUPPORTED
    assert not resolved.historically_recognized
    assert not resolved.included


@pytest.mark.parametrize("field", ("anchor", "frequency"))
def test_missing_cadence_input_becomes_unsupported_and_cannot_project(field):
    invalid = replace(prediction(), **{field: None})
    (resolved,) = resolve((invalid,), (), (link(),), date(2026, 3, 10))
    assert resolved.lifecycle is Lifecycle.UNSUPPORTED
    assert not resolved.included and resolved.next_date is None


def test_unaligned_last_purchase_is_unsupported_and_cannot_project():
    (resolved,) = resolve(
        (prediction(),),
        (),
        (link(last_posted=date(2026, 3, 20), covered_through=date(2026, 3, 25)),),
        date(2026, 3, 25),
    )
    assert resolved.lifecycle is Lifecycle.UNSUPPORTED
    assert not resolved.included and resolved.next_date is None


def test_past_due_slot_is_never_rolled_forward_while_inside_jitter():
    (resolved,) = resolve(
        (prediction(),),
        (),
        (link(covered_through=date(2026, 4, 6)),),
        date(2026, 4, 6),
    )
    assert resolved.lifecycle is Lifecycle.ACTIVE
    assert resolved.historically_recognized
    assert not resolved.included
    assert resolved.next_date is None


@pytest.mark.parametrize("missing_date", (None, date(2026, 3, 5)))
def test_known_currency_without_future_detected_date_cannot_be_included(missing_date):
    as_of = date(2026, 3, 10)
    stale = replace(prediction(), next_date=missing_date)
    (resolved,) = resolve((stale,), (), (link(),), as_of)
    assert resolved.lifecycle is Lifecycle.ACTIVE
    assert resolved.historically_recognized
    assert not resolved.included and resolved.next_date is None


def test_confirmed_alternate_cadence_can_compute_verified_future_date():
    as_of = date(2026, 3, 10)
    detected = replace(prediction(), next_date=None)
    confirmed = DecisionSettings(
        "stable",
        1,
        as_of,
        frequency=Frequency.SEMIANNUAL,
        expected=Money("USD", 1800),
        confirmed=True,
        confirmed_frequency=Frequency.SEMIANNUAL,
        confirmed_currency="USD",
        confirmed_anchor=date(2026, 1, 5),
    )
    (resolved,) = resolve((detected,), (confirmed,), (link(),), as_of)
    assert resolved.lifecycle is Lifecycle.ACTIVE
    assert resolved.historically_recognized and resolved.included
    assert resolved.next_date == date(2026, 7, 5)


def test_confirmed_probable_bill_is_projectable_but_card_payment_is_not():
    probable_bill = prediction(confidence=Confidence.PROBABLE, kind=StreamKind.BILL)
    confirmed = next_settings(
        DecisionSettings("stable"),
        DecisionCommand("stable", 0, 0, 1, "confirm", date(2026, 3, 10)),
        probable_bill,
    )
    (accepted,) = resolve((probable_bill,), (confirmed,), (link(),), date(2026, 3, 10))
    assert accepted.included and accepted.historically_recognized
    card = prediction(kind=StreamKind.CARD_PAYMENT)
    (excluded,) = resolve((card,), (confirmed,), (link(),), date(2026, 3, 10))
    assert not excluded.included and not excluded.historically_recognized


@pytest.mark.parametrize(
    "reason_code",
    (
        "disputed_evidence",
        "possible_duplicate",
        "ambiguous_merchant",
        "concurrent_phases",
        "concurrent_amounts",
        "ambiguous_card_change",
        "identity_conflict",
        "manual_exclusion",
        "uncertain_currency",
    ),
)
def test_unresolved_conflict_cannot_be_confirmed_into_money(reason_code):
    conflicted = replace(prediction(), reasons=(Reason(reason_code),))
    confirmed = DecisionSettings("stable", 1, date(2026, 3, 10), confirmed=True)
    (resolved,) = resolve((conflicted,), (confirmed,), (link(),), date(2026, 3, 10))
    assert not resolved.included and not resolved.historically_recognized
    assert resolved.next_date is None


def test_duplicate_predictions_are_withheld_from_projection():
    duplicate = replace(prediction(), duplicate_keys=("other-plan",))
    (resolved,) = resolve((duplicate,), (), (link(),), date(2026, 3, 10))
    assert not resolved.included and resolved.next_date is None


def test_zero_expected_amount_cannot_enter_forward_or_historical_money():
    invalid = replace(prediction(), expected=Money("USD", 0))
    (resolved,) = resolve((invalid,), (), (link(),), date(2026, 3, 10))
    assert not resolved.included and not resolved.historically_recognized
    assert resolved.next_date is None


def test_cancellation_preserves_qualifying_history_and_future_choice_is_ignored():
    canceled = DecisionSettings(
        "stable", 2, date(2026, 3, 10), confirmed=True, canceled_on=date(2026, 3, 10)
    )
    future = DecisionSettings("stable", 3, date(2026, 4, 1), dismissed=True)
    (resolved,) = resolve(
        (prediction(),), (canceled, future), (link(),), date(2026, 3, 10)
    )
    assert resolved.lifecycle is Lifecycle.CANCELED
    assert resolved.historically_recognized
    assert not resolved.included and resolved.next_date is None
    assert resolved.decision is canceled


def test_dismiss_and_merge_exclude_history_and_future():
    dismissed = DecisionSettings("stable", 1, date(2026, 3, 10), dismissed=True)
    (gone,) = resolve((prediction(),), (dismissed,), (link(),), date(2026, 3, 10))
    (merged,) = resolve(
        (prediction(),),
        (),
        (replace(link(), survivor_id="survivor"),),
        date(2026, 3, 10),
    )
    assert gone.lifecycle is Lifecycle.DISMISSED
    assert merged.lifecycle is Lifecycle.MERGED
    assert not gone.historically_recognized and not merged.historically_recognized
    assert not gone.included and not merged.included


def test_one_prediction_cannot_fund_two_active_streams():
    with pytest.raises(ValueError, match="prediction assigned to multiple streams"):
        resolve(
            (prediction(),),
            (),
            (link(), replace(link(), stream_id="other")),
            date(2026, 3, 10),
        )
    with pytest.raises(ValueError, match="duplicate stream link"):
        resolve((prediction(),), (), (link(), link()), date(2026, 3, 10))


def test_output_order_and_latest_effective_choice_are_stable():
    left = prediction(key="left")
    right = prediction(key="right")
    links = (
        replace(link(key="right"), stream_id="z"),
        replace(link(key="left"), stream_id="a"),
    )
    older = DecisionSettings("a", 1, date(2026, 3, 1), name="Older")
    newer = DecisionSettings("a", 3, date(2026, 3, 10), name="Current")
    result = resolve((right, left), (newer, older), links, date(2026, 3, 10))
    assert [item.stream_id for item in result] == ["a", "z"]
    assert result[0].decision is newer


def test_manual_frequency_override_uses_original_anchor_for_next_slot():
    changed = DecisionSettings(
        "stable",
        1,
        date(2026, 3, 10),
        frequency=Frequency.SEMIANNUAL,
        expected=Money("USD", 1800),
        confirmed=True,
        confirmed_frequency=Frequency.SEMIANNUAL,
        confirmed_currency="USD",
        confirmed_anchor=date(2026, 1, 5),
    )
    (resolved,) = resolve((prediction(),), (changed,), (link(),), date(2026, 3, 10))
    assert resolved.included
    assert resolved.next_date == date(2026, 7, 5)
    assert resolved.expected == Money("USD", 1800)


@pytest.mark.parametrize(
    ("as_of", "expected_status", "included", "next_date"),
    (
        (date(2026, 4, 10), Lifecycle.ACTIVE, True, date(2026, 7, 5)),
        (date(2026, 7, 10), Lifecycle.LATE, False, None),
        (date(2027, 1, 10), Lifecycle.POSSIBLY_CANCELED, False, None),
    ),
)
def test_confirmed_cadence_override_uses_chosen_deadlines(
    as_of, expected_status, included, next_date
):
    changed = DecisionSettings(
        "stable",
        1,
        date(2026, 3, 10),
        frequency=Frequency.SEMIANNUAL,
        expected=Money("USD", 1800),
        confirmed=True,
        confirmed_frequency=Frequency.SEMIANNUAL,
        confirmed_currency="USD",
        confirmed_anchor=date(2026, 1, 5),
    )
    (resolved,) = resolve(
        (prediction(),), (changed,), (link(covered_through=as_of),), as_of
    )
    assert resolved.lifecycle is expected_status
    assert resolved.included is included
    assert resolved.next_date == next_date
    assert resolved.historically_recognized


def test_unconfirmed_cadence_edit_does_not_project_conflicting_weekly_slots():
    as_of = date(2026, 3, 25)
    rows = tuple(
        posting(month, date(2026, number, 5))
        for number, month in enumerate(("jan", "feb", "mar"), start=1)
    )
    (detected,) = detect(group(rows, as_of), as_of, DetectionConfig())
    assert detected.confidence is Confidence.HIGH
    assert detected.frequency is Frequency.MONTHLY

    command = DecisionCommand(
        "stable", 0, 0, 1, "edit", date(2026, 3, 10), frequency=Frequency.WEEKLY
    )
    choice = next_settings(DecisionSettings("stable"), command, detected)
    assert not choice.confirmed
    (resolved,) = resolve(
        (detected,),
        (choice,),
        (
            Link(
                "stable",
                detected.key,
                detected.evidence_ids,
                date(2026, 3, 5),
                as_of,
            ),
        ),
        as_of,
    )
    assert resolved.frequency is Frequency.WEEKLY
    assert resolved.lifecycle is Lifecycle.UNSUPPORTED
    assert resolved.historically_recognized
    assert not resolved.included
    assert resolved.next_date is None


def test_unconfirmed_cadence_edit_counts_covered_slots_on_chosen_frequency():
    as_of = date(2026, 3, 20)
    rows = (
        posting("jan", date(2026, 1, 5)),
        posting("feb", date(2026, 2, 5)),
        posting("mar", date(2026, 3, 2)),
    )
    (detected,) = detect(group(rows, as_of), as_of, DetectionConfig())
    assert detected.confidence is Confidence.HIGH
    assert detected.frequency is Frequency.MONTHLY
    choice = next_settings(
        DecisionSettings("stable"),
        DecisionCommand(
            "stable", 0, 0, 1, "edit", date(2026, 3, 3), frequency=Frequency.WEEKLY
        ),
        detected,
    )
    (resolved,) = resolve(
        (detected,),
        (choice,),
        (Link("stable", detected.key, detected.evidence_ids, date(2026, 3, 2), as_of),),
        as_of,
    )
    assert resolved.lifecycle is Lifecycle.POSSIBLY_CANCELED
    assert resolved.historically_recognized
    assert not resolved.included
    assert resolved.next_date is None


def test_unconfirmed_cadence_edit_cannot_use_coincidentally_aligned_last_charge():
    as_of = date(2026, 3, 10)
    rows = (
        posting("jan", date(2026, 1, 5)),
        posting("feb", date(2026, 2, 5)),
        posting("mar", date(2026, 3, 2)),
    )
    (detected,) = detect(group(rows, as_of), as_of, DetectionConfig())
    assert detected.confidence is Confidence.HIGH
    assert detected.frequency is Frequency.MONTHLY
    stream = Link(
        "stable", detected.key, detected.evidence_ids, date(2026, 3, 2), as_of
    )
    edited = next_settings(
        DecisionSettings("stable"),
        DecisionCommand(
            "stable", 0, 0, 1, "edit", date(2026, 3, 3), frequency=Frequency.WEEKLY
        ),
        detected,
    )
    (pending,) = resolve((detected,), (edited,), (stream,), as_of)
    assert not edited.confirmed and edited.cadence_confirmation_pending
    assert pending.lifecycle is Lifecycle.ACTIVE
    assert pending.historically_recognized
    assert not pending.included and pending.next_date is None

    confirmed = next_settings(
        edited,
        DecisionCommand("stable", 0, edited.version, 1, "confirm", as_of),
        detected,
    )
    (accepted,) = resolve((detected,), (confirmed,), (stream,), as_of)
    assert accepted.historically_recognized and accepted.included
    assert accepted.next_date == date(2026, 3, 16)


def test_direct_unconfirmed_cadence_override_cannot_project():
    choice = DecisionSettings("stable", 1, date(2026, 3, 3), frequency=Frequency.WEEKLY)
    (resolved,) = resolve(
        (prediction(),),
        (choice,),
        (link(last_posted=date(2026, 3, 2)),),
        date(2026, 3, 10),
    )
    assert resolved.lifecycle is Lifecycle.ACTIVE
    assert resolved.historically_recognized
    assert not resolved.included and resolved.next_date is None


def test_bare_confirmed_flag_retains_history_but_has_no_forecast_proof():
    choice = DecisionSettings("stable", 1, date(2026, 3, 10), confirmed=True)
    (resolved,) = resolve((prediction(),), (choice,), (link(),), date(2026, 3, 10))
    assert resolved.historically_recognized
    assert not resolved.included and resolved.next_date is None


def test_hydrated_confirmation_without_currency_proof_cannot_project():
    choice = DecisionSettings(
        "stable",
        1,
        date(2026, 3, 10),
        confirmed=True,
        confirmed_frequency=Frequency.MONTHLY,
    )
    (resolved,) = resolve((prediction(),), (choice,), (link(),), date(2026, 3, 10))
    assert resolved.historically_recognized
    assert not resolved.included and resolved.next_date is None
    assert resolved.expected is None
    assert (
        Reason(
            "currency_conflict",
            (("detected_currency", "USD"), ("confirmed_currency", None)),
        )
        in resolved.reasons
    )


def test_prior_confirmation_cannot_follow_conflicting_corrected_anchor():
    as_of = date(2026, 2, 20)
    before = (
        posting("a", date(2026, 1, 5), category="Utilities"),
        posting("b", date(2026, 2, 5), category="Utilities"),
    )
    after = (
        posting("a", date(2026, 1, 16), category="Utilities"),
        posting("b", date(2026, 2, 16), category="Utilities"),
    )
    (old,) = detect(group(before, as_of), as_of, DetectionConfig())
    (corrected,) = detect(group(after, as_of), as_of, DetectionConfig())
    assert old.key == corrected.key
    assert old.kind is corrected.kind is StreamKind.BILL
    assert old.confidence is corrected.confidence is Confidence.PROBABLE
    assert old.frequency is corrected.frequency is Frequency.MONTHLY
    assert old.expected == corrected.expected == Money("USD", 1200)
    assert old.anchor == date(2026, 1, 5)
    assert corrected.anchor == date(2026, 1, 16)

    confirmed = next_settings(
        DecisionSettings("stable"),
        DecisionCommand("stable", 0, 0, 1, "confirm", as_of),
        old,
    )
    stream = Link(
        "stable", corrected.key, corrected.evidence_ids, date(2026, 2, 16), as_of
    )
    (drifted,) = resolve((corrected,), (confirmed,), (stream,), as_of)
    assert drifted.lifecycle is Lifecycle.ACTIVE
    assert drifted.historically_recognized
    assert not drifted.included and drifted.next_date is None
    assert drifted.expected is None
    assert (
        Reason(
            "anchor_conflict",
            (
                ("confirmed_anchor", date(2026, 1, 5)),
                ("detected_anchor", date(2026, 1, 16)),
            ),
        )
        in drifted.reasons
    )

    fresh = next_settings(
        confirmed,
        DecisionCommand("stable", 0, confirmed.version, 1, "confirm", as_of),
        corrected,
    )
    (accepted,) = resolve((corrected,), (fresh,), (stream,), as_of)
    assert fresh.confirmed_anchor == corrected.anchor
    assert accepted.historically_recognized and accepted.included
    assert accepted.next_date == date(2026, 3, 16)


def test_direct_confirmation_without_anchor_proof_keeps_history_only():
    choice = DecisionSettings(
        "stable",
        1,
        date(2026, 3, 10),
        confirmed=True,
        confirmed_frequency=Frequency.MONTHLY,
        confirmed_currency="USD",
    )
    bill = prediction(confidence=Confidence.PROBABLE, kind=StreamKind.BILL)
    (resolved,) = resolve((bill,), (choice,), (link(),), date(2026, 3, 10))
    assert resolved.historically_recognized
    assert not resolved.included and resolved.next_date is None
    assert resolved.expected is None
    assert (
        Reason(
            "anchor_conflict",
            (("confirmed_anchor", None), ("detected_anchor", date(2026, 1, 5))),
        )
        in resolved.reasons
    )


@pytest.mark.parametrize("frequency", tuple(Frequency))
def test_confirmed_anchor_accepts_same_phase_after_first_source_moves(frequency):
    old_anchor = date(2026, 1, 5)
    new_anchor = slot_at(old_anchor, frequency, 1)
    old = replace(
        prediction(confidence=Confidence.PROBABLE, kind=StreamKind.BILL),
        frequency=frequency,
        anchor=old_anchor,
        next_date=new_anchor,
    )
    confirmed = next_settings(
        DecisionSettings("stable"),
        DecisionCommand("stable", 0, 0, 1, "confirm", date(2026, 1, 6)),
        old,
    )
    next_date = slot_at(new_anchor, frequency, 1)
    moved = replace(old, anchor=new_anchor, next_date=next_date)
    as_of = new_anchor + timedelta(days=1)
    stream = Link("stable", moved.key, moved.evidence_ids, new_anchor, as_of)
    (resolved,) = resolve((moved,), (confirmed,), (stream,), as_of)
    assert resolved.historically_recognized and resolved.included
    assert resolved.next_date == next_date


@pytest.mark.parametrize("frequency", tuple(Frequency))
def test_confirmed_anchor_accepts_small_in_slot_correction(frequency):
    old_anchor = date(2026, 1, 5)
    moved_anchor = date(2026, 1, 6)
    old = replace(
        prediction(confidence=Confidence.PROBABLE, kind=StreamKind.BILL),
        frequency=frequency,
        anchor=old_anchor,
        next_date=slot_at(old_anchor, frequency, 1),
    )
    confirmed = next_settings(
        DecisionSettings("stable"),
        DecisionCommand("stable", 0, 0, 1, "confirm", date(2026, 1, 5)),
        old,
    )
    moved = replace(
        old, anchor=moved_anchor, next_date=slot_at(moved_anchor, frequency, 1)
    )
    as_of = date(2026, 1, 7)
    stream = Link("stable", moved.key, moved.evidence_ids, moved_anchor, as_of)
    (resolved,) = resolve((moved,), (confirmed,), (stream,), as_of)
    assert resolved.historically_recognized and resolved.included
    assert resolved.next_date == moved.next_date


def test_confirmed_month_end_anchor_accepts_clamped_next_month():
    old = replace(
        prediction(confidence=Confidence.PROBABLE, kind=StreamKind.BILL),
        anchor=date(2026, 1, 31),
        next_date=date(2026, 2, 28),
    )
    confirmed = next_settings(
        DecisionSettings("stable"),
        DecisionCommand("stable", 0, 0, 1, "confirm", date(2026, 2, 1)),
        old,
    )
    moved = replace(old, anchor=date(2026, 2, 28), next_date=date(2026, 3, 28))
    as_of = date(2026, 3, 1)
    stream = Link("stable", moved.key, moved.evidence_ids, date(2026, 2, 28), as_of)
    (resolved,) = resolve((moved,), (confirmed,), (stream,), as_of)
    assert resolved.historically_recognized and resolved.included
    assert resolved.next_date == date(2026, 3, 28)


def test_confirmed_month_end_clamp_cannot_hide_corrected_future_phase():
    before = (
        posting("a", date(2026, 1, 31), category="Utilities"),
        posting("b", date(2026, 2, 28), category="Utilities"),
    )
    corrected_rows = (
        posting("a", date(2026, 2, 24), category="Utilities"),
        posting("b", date(2026, 3, 24), category="Utilities"),
    )
    (old,) = detect(
        group(before, date(2026, 3, 1)), date(2026, 3, 1), DetectionConfig()
    )
    (corrected,) = detect(
        group(corrected_rows, date(2026, 3, 25)),
        date(2026, 3, 25),
        DetectionConfig(),
    )
    assert old.key == corrected.key
    assert old.kind is corrected.kind is StreamKind.BILL
    assert old.confidence is corrected.confidence is Confidence.PROBABLE
    assert old.frequency is corrected.frequency is Frequency.MONTHLY
    assert old.expected == corrected.expected == Money("USD", 1200)
    assert old.anchor == date(2025, 12, 31)
    assert corrected.anchor == date(2026, 2, 24)
    assert old.next_date == date(2026, 3, 31)
    assert corrected.next_date == date(2026, 4, 24)

    confirmed = next_settings(
        DecisionSettings("stable"),
        DecisionCommand("stable", 0, 0, 1, "confirm", date(2026, 3, 1)),
        old,
    )
    stream = Link(
        "stable",
        corrected.key,
        corrected.evidence_ids,
        date(2026, 3, 24),
        date(2026, 3, 25),
    )
    (drifted,) = resolve((corrected,), (confirmed,), (stream,), date(2026, 3, 25))
    assert drifted.lifecycle is Lifecycle.ACTIVE
    assert drifted.historically_recognized
    assert not drifted.included and drifted.next_date is None
    assert drifted.expected is None
    assert any(reason.code == "anchor_conflict" for reason in drifted.reasons)

    fresh = next_settings(
        confirmed,
        DecisionCommand(
            "stable", 0, confirmed.version, 1, "confirm", date(2026, 3, 25)
        ),
        corrected,
    )
    (accepted,) = resolve((corrected,), (fresh,), (stream,), date(2026, 3, 25))
    assert accepted.historically_recognized and accepted.included
    assert accepted.next_date == date(2026, 4, 24)


@pytest.mark.parametrize(
    ("february_day", "included"),
    ((24, False), (25, False), (26, False), (27, True), (28, True)),
)
def test_confirmed_clamped_monthly_phase_checks_following_months(
    february_day, included
):
    old = replace(
        prediction(confidence=Confidence.PROBABLE, kind=StreamKind.BILL),
        anchor=date(2025, 12, 31),
        next_date=date(2026, 3, 31),
    )
    confirmed = next_settings(
        DecisionSettings("stable"),
        DecisionCommand("stable", 0, 0, 1, "confirm", date(2026, 3, 1)),
        old,
    )
    corrected_anchor = date(2026, 2, february_day)
    last_posted = date(2026, 3, february_day)
    corrected = replace(
        old,
        anchor=corrected_anchor,
        next_date=date(2026, 4, february_day),
    )
    stream = Link("stable", old.key, old.evidence_ids, last_posted, date(2026, 3, 29))
    (resolved,) = resolve((corrected,), (confirmed,), (stream,), date(2026, 3, 29))
    assert resolved.historically_recognized
    assert resolved.included is included
    assert resolved.next_date == (corrected.next_date if included else None)


def test_confirmed_leap_month_end_phase_survives_february_clamp():
    old = replace(
        prediction(confidence=Confidence.PROBABLE, kind=StreamKind.BILL),
        anchor=date(2024, 1, 31),
        next_date=date(2024, 2, 29),
    )
    confirmed = next_settings(
        DecisionSettings("stable"),
        DecisionCommand("stable", 0, 0, 1, "confirm", date(2024, 2, 1)),
        old,
    )
    moved = replace(old, anchor=date(2024, 2, 29), next_date=date(2024, 3, 29))
    stream = Link(
        "stable", old.key, old.evidence_ids, date(2024, 2, 29), date(2024, 3, 1)
    )
    (resolved,) = resolve((moved,), (confirmed,), (stream,), date(2024, 3, 1))
    assert resolved.historically_recognized and resolved.included
    assert resolved.next_date == date(2024, 3, 29)


def test_confirmed_phase_compares_only_representable_future_slots():
    bill = replace(
        prediction(confidence=Confidence.PROBABLE, kind=StreamKind.BILL),
        frequency=Frequency.ANNUAL,
        anchor=date(9998, 12, 5),
        next_date=date(9999, 12, 5),
    )
    confirmed = next_settings(
        DecisionSettings("stable"),
        DecisionCommand("stable", 0, 0, 1, "confirm", date(9998, 12, 5)),
        bill,
    )
    stream = Link(
        "stable", bill.key, bill.evidence_ids, date(9998, 12, 5), date(9998, 12, 6)
    )
    (resolved,) = resolve((bill,), (confirmed,), (stream,), date(9998, 12, 6))
    assert resolved.historically_recognized and resolved.included
    assert resolved.next_date == date(9999, 12, 5)


@pytest.mark.parametrize(
    ("corrected_anchor", "included"),
    (
        (date(2026, 1, 9), True),
        (date(2026, 1, 10), False),
    ),
)
def test_confirmed_monthly_phase_uses_four_day_drift(corrected_anchor, included):
    bill = prediction(confidence=Confidence.PROBABLE, kind=StreamKind.BILL)
    confirmed = next_settings(
        DecisionSettings("stable"),
        DecisionCommand("stable", 0, 0, 1, "confirm", date(2026, 1, 5)),
        bill,
    )
    corrected = replace(
        bill,
        anchor=corrected_anchor,
        next_date=slot_at(corrected_anchor, Frequency.MONTHLY, 1),
    )
    as_of = date(2026, 1, 11)
    stream = Link(
        "stable", corrected.key, corrected.evidence_ids, corrected_anchor, as_of
    )
    (resolved,) = resolve((corrected,), (confirmed,), (stream,), as_of)
    assert resolved.historically_recognized
    assert resolved.included is included
    assert resolved.next_date == (corrected.next_date if included else None)


def test_confirmed_phase_accepts_earlier_restored_first_source():
    bill = replace(
        prediction(confidence=Confidence.PROBABLE, kind=StreamKind.BILL),
        anchor=date(2026, 3, 5),
    )
    confirmed = next_settings(
        DecisionSettings("stable"),
        DecisionCommand("stable", 0, 0, 1, "confirm", date(2026, 3, 6)),
        bill,
    )
    restored = replace(bill, anchor=date(2026, 1, 5))
    (resolved,) = resolve((restored,), (confirmed,), (link(),), date(2026, 3, 10))
    assert resolved.historically_recognized and resolved.included
    assert resolved.next_date == date(2026, 4, 5)


def test_supported_price_correction_keeps_confirmed_anchor_authorization():
    as_of = date(2026, 2, 20)
    before = (
        posting("a", date(2026, 1, 5), category="Utilities"),
        posting("b", date(2026, 2, 5), category="Utilities"),
    )
    after = tuple(replace(row, amount_cents=1500) for row in before)
    (bill,) = detect(group(before, as_of), as_of, DetectionConfig())
    (newer_price,) = detect(group(after, as_of), as_of, DetectionConfig())
    assert bill.key == newer_price.key
    assert bill.confidence is newer_price.confidence is Confidence.PROBABLE
    assert bill.anchor == newer_price.anchor == date(2026, 1, 5)
    assert bill.expected == Money("USD", 1200)
    assert newer_price.expected == Money("USD", 1500)
    confirmed = next_settings(
        DecisionSettings("stable"),
        DecisionCommand("stable", 0, 0, 1, "confirm", as_of),
        bill,
    )
    stream = Link(
        "stable", newer_price.key, newer_price.evidence_ids, date(2026, 2, 5), as_of
    )
    (resolved,) = resolve((newer_price,), (confirmed,), (stream,), as_of)
    assert resolved.historically_recognized and resolved.included
    assert resolved.expected == Money("USD", 1500)
    assert resolved.next_date == date(2026, 3, 5)


def test_prior_confirmation_does_not_follow_corrected_prediction_to_new_cadence():
    before = (
        posting("a", date(2026, 1, 5)),
        posting("b", date(2026, 2, 5)),
    )
    after = (
        posting("a", date(2026, 3, 2)),
        posting("b", date(2026, 3, 9)),
    )
    (monthly,) = detect(
        group(before, date(2026, 2, 10)), date(2026, 2, 10), DetectionConfig()
    )
    (weekly,) = detect(
        group(after, date(2026, 3, 10)), date(2026, 3, 10), DetectionConfig()
    )
    assert monthly.key == weekly.key
    assert monthly.confidence is weekly.confidence is Confidence.PROBABLE
    assert monthly.frequency is Frequency.MONTHLY
    assert weekly.frequency is Frequency.WEEKLY

    confirmed_monthly = next_settings(
        DecisionSettings("stable"),
        DecisionCommand("stable", 0, 0, 1, "confirm", date(2026, 2, 10)),
        monthly,
    )
    stream = Link(
        "stable", weekly.key, weekly.evidence_ids, date(2026, 3, 9), date(2026, 3, 10)
    )
    (drifted,) = resolve((weekly,), (confirmed_monthly,), (stream,), date(2026, 3, 10))
    assert drifted.lifecycle is Lifecycle.ACTIVE
    assert drifted.historically_recognized
    assert not drifted.included and drifted.next_date is None

    confirmed_weekly = next_settings(
        confirmed_monthly,
        DecisionCommand(
            "stable", 0, confirmed_monthly.version, 1, "confirm", date(2026, 3, 10)
        ),
        weekly,
    )
    (restored,) = resolve((weekly,), (confirmed_weekly,), (stream,), date(2026, 3, 10))
    assert restored.historically_recognized and restored.included
    assert restored.next_date == date(2026, 3, 16)


def test_confirmed_monthly_then_weekly_edit_needs_fresh_confirmation():
    as_of = date(2026, 3, 10)
    rows = tuple(
        posting(month, date(2026, number, 5))
        for number, month in enumerate(("jan", "feb", "mar"), start=1)
    )
    (detected,) = detect(group(rows, as_of), as_of, DetectionConfig())
    assert detected.confidence is Confidence.HIGH
    assert detected.frequency is Frequency.MONTHLY
    stream = Link(
        "stable", detected.key, detected.evidence_ids, date(2026, 3, 5), as_of
    )

    confirmed_monthly = next_settings(
        DecisionSettings("stable"),
        DecisionCommand("stable", 0, 0, 1, "confirm", date(2026, 3, 8)),
        detected,
    )
    edited_weekly = next_settings(
        confirmed_monthly,
        DecisionCommand(
            "stable",
            0,
            confirmed_monthly.version,
            1,
            "edit",
            date(2026, 3, 9),
            frequency=Frequency.WEEKLY,
        ),
        detected,
    )
    (pending,) = resolve((detected,), (edited_weekly,), (stream,), as_of)
    assert edited_weekly.confirmed and edited_weekly.cadence_confirmation_pending
    assert pending.lifecycle is Lifecycle.UNSUPPORTED
    assert pending.historically_recognized
    assert not pending.included and pending.next_date is None

    confirmed_weekly = next_settings(
        edited_weekly,
        DecisionCommand("stable", 0, edited_weekly.version, 1, "confirm", as_of),
        detected,
    )
    (accepted,) = resolve((detected,), (confirmed_weekly,), (stream,), as_of)
    assert accepted.lifecycle is Lifecycle.ACTIVE
    assert accepted.historically_recognized and accepted.included
    assert accepted.next_date == date(2026, 3, 16)
    (missed,) = resolve(
        (detected,),
        (confirmed_weekly,),
        (replace(stream, covered_through=date(2026, 3, 25)),),
        date(2026, 3, 25),
    )
    assert missed.lifecycle is Lifecycle.POSSIBLY_CANCELED
    assert missed.historically_recognized
    assert not missed.included and missed.next_date is None


def test_probable_bill_cadence_edit_keeps_posted_history_without_forecast():
    as_of = date(2026, 3, 10)
    bill = prediction(confidence=Confidence.PROBABLE, kind=StreamKind.BILL)
    confirmed = next_settings(
        DecisionSettings("stable"),
        DecisionCommand("stable", 0, 0, 1, "confirm", date(2026, 3, 8)),
        bill,
    )
    edited = next_settings(
        confirmed,
        DecisionCommand(
            "stable",
            0,
            confirmed.version,
            1,
            "edit",
            date(2026, 3, 9),
            frequency=Frequency.WEEKLY,
        ),
        bill,
    )
    (pending,) = resolve((bill,), (edited,), (link(),), as_of)
    assert pending.historically_recognized
    assert not pending.included and pending.next_date is None
    (aligned_pending,) = resolve(
        (bill,), (edited,), (link(last_posted=date(2026, 3, 2)),), as_of
    )
    assert aligned_pending.lifecycle is Lifecycle.ACTIVE
    assert aligned_pending.historically_recognized
    assert not aligned_pending.included and aligned_pending.next_date is None
    confirmed_weekly = next_settings(
        edited,
        DecisionCommand("stable", 0, edited.version, 1, "confirm", as_of),
        bill,
    )
    (accepted,) = resolve((bill,), (confirmed_weekly,), (link(),), as_of)
    assert accepted.historically_recognized and accepted.included
    assert accepted.next_date == date(2026, 3, 16)
