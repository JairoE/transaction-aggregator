"""Pure resolution keeps historical recognition separate from forecasts."""

import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import delete, func, select

from app.models import BankConnection, CardAccount, Owner, Transaction

from app.reporting.domain import (
    Confidence,
    Evidence,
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
from app.subscriptions.models import (
    Assignment,
    Decision,
    EvidenceVersion,
    Membership,
    Source,
    State,
    Stream,
)
from app.subscriptions.reconcile import (
    Conflict,
    Link,
    StreamVersion,
    _one_currency_review_pins,
    _reason_json,
    apply_decision,
    reconcile,
    resolve,
)
from app.subscriptions.store import load_evidence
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


DAY = date(2026, 3, 10)
OBSERVED = datetime(2026, 3, 11, tzinfo=UTC)


@pytest.fixture(autouse=True)
def clear_external_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)


@pytest.fixture
async def sample(db_session):
    db_session.add(Owner(id="a", email="a@example.org", password_hash="fake"))
    db_session.add(Owner(id="b", email="b@example.org", password_hash="fake"))
    db_session.add(
        BankConnection(
            id="bank-a",
            owner_id="a",
            bank_slug="example",
            institution_id="institution",
            institution_name="Example",
            plaid_environment="sandbox",
            last_successful_sync_at=datetime(2026, 6, 11, tzinfo=UTC),
        )
    )
    db_session.add(
        CardAccount(
            id="card-a",
            connection_id="bank-a",
            plaid_account_id="account-a",
            name="Sample card",
        )
    )
    db_session.add(State(owner_id="a", generation=1))
    db_session.add(State(owner_id="b", generation=1))
    await db_session.flush()
    return db_session


async def add_charge(
    session,
    source_id,
    day,
    amount=1200,
    *,
    start=1,
    card_id="card-a",
    currency_source="explicit",
    currency="USD",
    merchant="Studio",
    merchant_id="entity-studio",
):
    session.add(
        Transaction(
            id="tx-" + source_id,
            plaid_transaction_id="provider-" + source_id,
            card_account_id=card_id,
            name=merchant,
            posted_date=day,
            amount_cents=amount,
            currency_code="USD",
        )
    )
    await session.flush()
    session.add(
        Source(
            owner_id="a",
            id=source_id,
            connection_id="bank-a",
            card_id=card_id,
            provider_id="provider-" + source_id,
        )
    )
    await session.flush()
    session.add(
        EvidenceVersion(
            owner_id="a",
            id="version-" + source_id,
            source_id=source_id,
            connection_id="bank-a",
            card_id=card_id,
            institution_id="institution",
            posted_date=day,
            amount_cents=amount,
            currency=currency,
            currency_source=currency_source,
            merchant_id=merchant_id,
            merchant=merchant,
            descriptor=merchant,
            observed_at=OBSERVED,
            valid_from=start,
        )
    )
    await session.flush()


def db_prediction(ids=("s1", "s2", "s3"), *, price=1200, key="track"):
    return Prediction(
        key,
        ids,
        StreamKind.SUBSCRIPTION,
        Frequency.MONTHLY,
        date(2026, 1, 5),
        Confidence.HIGH,
        Money("USD", price),
        date(2026, 4, 5),
        (),
        (),
        "1",
        "1",
    )


async def seed_track(session):
    for month in (1, 2, 3):
        await add_charge(session, f"s{month}", date(2026, month, 5))
    return db_prediction()


async def detected(session, generation, as_of=DAY, *, config_version="1"):
    rows = await load_evidence(session, "a", generation)
    evidence = tuple(
        Evidence(
            row.id,
            row.card_id,
            row.institution_id,
            row.posted_date,
            row.amount_cents,
            row.currency,
            row.currency_source,
            row.merchant_id,
            row.merchant,
            row.descriptor,
            row.category,
            row.predecessor_id,
            row.observed_at,
        )
        for row in rows
    )
    return detect(
        group(evidence, as_of), as_of, DetectionConfig(version=config_version)
    )


async def test_null_legacy_orphan_keeps_review_stream_until_exact_version_approval(
    sample, database
):
    for month in (1, 2, 3):
        await add_charge(
            sample,
            f"legacy-{month}",
            date(2026, month, 5),
            currency=None,
            currency_source="legacy_unknown",
        )
    card = await sample.get(CardAccount, "card-a")
    card.is_active = False  # An active bank retains a retired card's history.
    await sample.flush()

    (unreviewed,) = await detected(sample, 1)
    assert unreviewed.evidence_ids == (
        "legacy-1",
        "legacy-2",
        "legacy-3",
    )
    assert unreviewed.frequency is Frequency.MONTHLY
    assert unreviewed.expected is None and unreviewed.next_date is None
    (created,) = await reconcile(sample, "a", 1, DAY, (unreviewed,))
    assert await sample.scalar(select(func.count()).select_from(Membership)) == 3
    assert (await sample.get(Stream, ("a", created.id))).expected_cents is None
    assert (
        await sample.scalar(
            select(func.count()).select_from(Stream).where(Stream.owner_id == "b")
        )
        == 0
    )
    await sample.commit()

    async with database.session() as session:
        (edited,) = await apply_decision(
            session,
            "a",
            DecisionCommand(
                created.id,
                created.version,
                0,
                1,
                "edit",
                DAY,
                name="My Studio",
                expected=Money("USD", 1800),
            ),
        )
        await session.commit()
    async with database.session() as session:
        (still_uncertain,) = await detected(session, 1)
        assert still_uncertain.expected is None
        (current,) = await reconcile(session, "a", 1, DAY, (still_uncertain,))
        stream = await session.get(Stream, ("a", created.id))
        assert current.id == created.id and stream.expected_cents is None
        assert stream.next_date is None
        await session.commit()

    versions = tuple(f"version-legacy-{month}" for month in (1, 2, 3))
    async with database.session() as session:
        (reviewed,) = await apply_decision(
            session,
            "a",
            DecisionCommand(
                created.id,
                current.version,
                edited.decision_version,
                1,
                "confirm_currency",
                DAY,
                evidence_version_ids=versions,
                currency="USD",
            ),
        )
        assert reviewed.id == created.id and reviewed.decision_version == 2
        assert (await session.get(Stream, ("a", created.id))).next_date is None
        await session.commit()

    async with database.session() as session:
        before = await load_evidence(session, "a", 1, decision_version=1)
        approved = await load_evidence(session, "a", 1, decision_version=2)
        assert {row.currency_source for row in before} == {"legacy_unknown"}
        assert {row.currency for row in before} == {None}
        assert {row.version_id for row in approved} == set(versions)
        assert {row.currency_source for row in approved} == {"owner_confirmed"}
        (supported,) = await detected(session, 1)
        assert supported.key == unreviewed.key
        assert supported.evidence_ids == unreviewed.evidence_ids
        assert supported.expected == Money("USD", 1200)
        (same,) = await reconcile(session, "a", 1, DAY, (supported,))
        stream = await session.get(Stream, ("a", created.id))
        assert same.id == created.id
        assert stream.expected_cents == 1800  # Owner edit now has currency proof.
        assert stream.expected_currency == "USD"
        assert stream.next_date == date(2026, 4, 5)
        assert await session.scalar(select(func.count()).select_from(Stream)) == 1
        assert await session.scalar(select(func.count()).select_from(Membership)) == 3
        assert await session.scalar(select(func.count()).select_from(Decision)) == 2
        await session.commit()

    async with database.session() as session:
        old = await session.get(EvidenceVersion, ("a", versions[0]))
        old.valid_to = 2
        await session.flush()
        session.add(
            EvidenceVersion(
                owner_id="a",
                id="corrected-legacy-1",
                source_id="legacy-1",
                connection_id="bank-a",
                card_id="card-a",
                institution_id="institution",
                posted_date=date(2026, 1, 5),
                amount_cents=1200,
                currency=None,
                currency_source="legacy_unknown",
                merchant_id="entity-studio",
                merchant="Studio",
                descriptor="Studio",
                observed_at=OBSERVED + timedelta(hours=1),
                valid_from=2,
            )
        )
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        assert state is not None
        state.generation = 2
        await session.commit()
    async with database.session() as session:
        changed = await load_evidence(session, "a", 2, decision_version=2)
        first = next(row for row in changed if row.source_id == "legacy-1")
        assert first.version_id == "corrected-legacy-1"
        assert first.currency is None and first.currency_source == "legacy_unknown"
        assert {
            row.currency_source for row in changed if row.source_id != "legacy-1"
        } == {"owner_confirmed"}
        affected = [
            item
            for item in await detected(session, 2)
            if "legacy-1" in item.evidence_ids
        ]
        assert affected and all(item.expected is None for item in affected)
        bank = await session.get(BankConnection, "bank-a")
        bank.lifecycle_status = "removed"
        await session.flush()
        assert await load_evidence(session, "a", 2, decision_version=2) == []


@pytest.mark.parametrize(
    ("legacy_currency", "persisted_algorithm"),
    [(None, None), ("USD", "2")],
)
async def test_unrelated_new_merchant_preserves_partial_review_identity(
    sample, database, legacy_currency, persisted_algorithm
):
    for month in (1, 2, 3):
        await add_charge(
            sample,
            f"review-{month}",
            date(2026, month, 5),
            currency=legacy_currency,
            currency_source="legacy_unknown",
        )
    (original_prediction,) = await detected(sample, 1)
    if persisted_algorithm is not None:
        original_prediction = replace(
            original_prediction, algorithm_version=persisted_algorithm
        )
    (created,) = await reconcile(sample, "a", 1, DAY, (original_prediction,))
    await sample.commit()

    async with database.session() as session:
        await apply_decision(
            session,
            "a",
            DecisionCommand(
                created.id,
                created.version,
                0,
                1,
                "confirm_currency",
                DAY,
                evidence_version_ids=("version-review-1",),
                currency="USD",
            ),
        )
        await session.commit()

    async with database.session() as session:
        await add_charge(
            session,
            "other-new",
            date(2026, 3, 7),
            merchant="Other",
            merchant_id="entity-other",
            start=2,
        )
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        assert state is not None
        state.generation = 2
        await session.commit()

    async with database.session() as session:
        candidates = await detected(session, 2)
        assert len(candidates) == 3
        await reconcile(session, "a", 2, DAY, candidates)
        members = (
            await session.scalars(
                select(Membership).where(
                    Membership.owner_id == "a", Membership.valid_to.is_(None)
                )
            )
        ).all()
        assert {row.source_id for row in members if row.stream_id == created.id} == {
            "review-1",
            "review-2",
            "review-3",
        }
        assert (
            len({row.stream_id for row in members if row.source_id == "other-new"}) == 1
        )
        assert all(
            row.stream_id != created.id
            for row in members
            if row.source_id == "other-new"
        )
        review = await session.get(Stream, ("a", created.id))
        assert review is not None and review.expected_cents is None
        assert review.next_date is None
        await session.commit()

    async with database.session() as session:
        review = await session.get(Stream, ("a", created.id))
        assert review is not None
        await apply_decision(
            session,
            "a",
            DecisionCommand(
                created.id,
                review.version,
                1,
                2,
                "confirm_currency",
                DAY,
                evidence_version_ids=("version-review-2", "version-review-3"),
                currency="USD",
            ),
        )
        await session.commit()

    async with database.session() as session:
        await reconcile(session, "a", 2, DAY, await detected(session, 2))
        review = await session.get(Stream, ("a", created.id))
        assert review is not None and review.expected_cents == 1200
        assert review.next_date == date(2026, 4, 5)
        assert await session.scalar(select(func.count()).select_from(Membership)) == 4
        assert await session.scalar(select(func.count()).select_from(Decision)) == 2


@pytest.mark.parametrize("legacy_currency", [None, "USD"])
@pytest.mark.parametrize("config_version", ["1", "custom"])
async def test_partial_legacy_approval_keeps_exact_review_membership(
    sample, database, legacy_currency, config_version
):
    for month in (1, 2, 3):
        await add_charge(
            sample,
            f"partial-{month}",
            date(2026, month, 5),
            currency=legacy_currency,
            currency_source="legacy_unknown",
        )
    (review,) = await detected(sample, 1, config_version=config_version)
    assert review.expected is None and review.next_date is None
    (original,) = await reconcile(sample, "a", 1, DAY, (review,))
    await sample.commit()

    async with database.session() as session:
        await apply_decision(
            session,
            "a",
            DecisionCommand(
                original.id,
                original.version,
                0,
                1,
                "confirm_currency",
                DAY,
                evidence_version_ids=("version-partial-1",),
                currency="USD",
            ),
        )
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        assert state is not None
        assert (
            state.generation,
            state.processed_generation,
            state.decision_version,
        ) == (1, 1, 1)
        with pytest.raises(Conflict):
            await apply_decision(
                session,
                "a",
                DecisionCommand(
                    original.id,
                    original.version,
                    0,
                    1,
                    "confirm_currency",
                    DAY,
                    evidence_version_ids=("version-partial-2",),
                    currency="USD",
                ),
            )
        await session.commit()

    async with database.session() as session:
        parts = await detected(session, 1, config_version=config_version)
        assert len(parts) == 2
        assert all(part.expected is None and part.next_date is None for part in parts)
        forged = (
            replace(parts[0], expected=Money("USD", 1200), next_date=date(2026, 4, 5)),
            parts[1],
        )
        with pytest.raises(Conflict, match="membership changed within one generation"):
            await reconcile(session, "a", 1, DAY, forged)
        await session.rollback()
        (reviewed,) = await reconcile(session, "a", 1, DAY, parts)
        assert await reconcile(session, "a", 1, DAY, parts) == (reviewed,)
        assert reviewed.id == original.id
        current = (
            await session.scalars(
                select(Membership).where(
                    Membership.owner_id == "a", Membership.valid_to.is_(None)
                )
            )
        ).all()
        assert {row.source_id for row in current} == {
            "partial-1",
            "partial-2",
            "partial-3",
        }
        assert {row.stream_id for row in current} == {original.id}
        streams = (
            await session.scalars(select(Stream).where(Stream.owner_id == "a"))
        ).all()
        assert all(
            row.expected_cents is None and row.next_date is None for row in streams
        )
        assert len(streams) == 1
        await session.commit()

    async with database.session() as session:
        await apply_decision(
            session,
            "a",
            DecisionCommand(
                original.id,
                reviewed.version,
                1,
                1,
                "confirm_currency",
                DAY,
                evidence_version_ids=("version-partial-2", "version-partial-3"),
                currency="USD",
            ),
        )
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        assert state is not None
        assert (
            state.generation,
            state.processed_generation,
            state.decision_version,
        ) == (1, 1, 2)
        await session.commit()

    async with database.session() as session:
        (supported,) = await detected(session, 1, config_version=config_version)
        assert supported.evidence_ids == ("partial-1", "partial-2", "partial-3")
        assert supported.expected == Money("USD", 1200)
        (accepted,) = await reconcile(session, "a", 1, DAY, (supported,))
        assert await reconcile(session, "a", 1, DAY, (supported,)) == (accepted,)
        current = (
            await session.scalars(
                select(Membership).where(
                    Membership.owner_id == "a", Membership.valid_to.is_(None)
                )
            )
        ).all()
        assert len(current) == 3
        assert {row.stream_id for row in current} == {original.id}
        streams = (
            await session.scalars(select(Stream).where(Stream.owner_id == "a"))
        ).all()
        assert sum(row.expected_cents or 0 for row in streams) == 1200
        assert sum(row.next_date is not None for row in streams) == 1
        assert len(streams) == 1
        assert await session.scalar(select(func.count()).select_from(Membership)) == 3
        assert await session.scalar(select(func.count()).select_from(Decision)) == 2


async def test_accepted_v2_fallback_review_survives_partial_upgrade(sample, database):
    for month in (1, 2, 3):
        await add_charge(
            sample,
            f"upgrade-{month}",
            date(2026, month, 5),
            currency="USD",
            currency_source="legacy_unknown",
        )
    (old_prediction,) = await detected(sample, 1)
    assert old_prediction.expected is None
    (original,) = await reconcile(
        sample, "a", 1, DAY, (replace(old_prediction, algorithm_version="2"),)
    )
    await sample.commit()

    async with database.session() as session:
        await apply_decision(
            session,
            "a",
            DecisionCommand(
                original.id,
                original.version,
                0,
                1,
                "confirm_currency",
                DAY,
                evidence_version_ids=("version-upgrade-1",),
                currency="USD",
            ),
        )
        await session.commit()

    async with database.session() as session:
        parts = await detected(session, 1)
        assert len(parts) == 2 and all(part.expected is None for part in parts)
        (reviewed,) = await reconcile(session, "a", 1, DAY, parts)
        assert reviewed.id == original.id
        assert await reconcile(session, "a", 1, DAY, parts) == (reviewed,)
        memberships = (
            await session.scalars(
                select(Membership).where(
                    Membership.owner_id == "a", Membership.valid_to.is_(None)
                )
            )
        ).all()
        assert len(memberships) == 3
        assert {member.stream_id for member in memberships} == {original.id}
        stream = await session.get(Stream, ("a", original.id))
        assert stream is not None and stream.expected_cents is None
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        assert state is not None and state.algorithm_version == "3"
        await session.commit()

    async with database.session() as session:
        await apply_decision(
            session,
            "a",
            DecisionCommand(
                original.id,
                reviewed.version,
                1,
                1,
                "confirm_currency",
                DAY,
                evidence_version_ids=("version-upgrade-2", "version-upgrade-3"),
                currency="USD",
            ),
        )
        await session.commit()

    async with database.session() as session:
        (supported,) = await detected(session, 1)
        assert supported.expected == Money("USD", 1200)
        (projected,) = await reconcile(session, "a", 1, DAY, (supported,))
        assert projected.id == original.id
        stream = await session.get(Stream, ("a", original.id))
        assert stream is not None and stream.expected_cents == 1200
        assert stream.next_date == date(2026, 4, 5)
        assert await session.scalar(select(func.count()).select_from(Membership)) == 3


@pytest.mark.parametrize(
    ("persisted_version", "legacy_currency"),
    [("2", None), ("unrecognized", "USD")],
)
async def test_unproven_legacy_algorithm_cannot_recover_review_identity(
    sample, database, persisted_version, legacy_currency
):
    for month in (1, 2, 3):
        await add_charge(
            sample,
            f"unproven-{month}",
            date(2026, month, 5),
            currency=legacy_currency,
            currency_source="legacy_unknown",
        )
    (prediction,) = await detected(sample, 1)
    (original,) = await reconcile(
        sample, "a", 1, DAY, (replace(prediction, algorithm_version=persisted_version),)
    )
    await sample.commit()

    async with database.session() as session:
        await apply_decision(
            session,
            "a",
            DecisionCommand(
                original.id,
                original.version,
                0,
                1,
                "confirm_currency",
                DAY,
                evidence_version_ids=("version-unproven-1",),
                currency="USD",
            ),
        )
        await session.commit()

    async with database.session() as session:
        parts = await detected(session, 1)
        with pytest.raises(Conflict, match="membership changed within one generation"):
            await reconcile(session, "a", 1, DAY, parts)
        await session.rollback()
    async with database.session() as session:
        stream = await session.get(Stream, ("a", original.id))
        assert stream is not None and stream.expected_cents is None
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        assert state is not None and state.algorithm_version == persisted_version
        assert state.decision_version == 1
        assert await session.scalar(select(func.count()).select_from(Membership)) == 3


async def test_partial_review_preserves_a_preexisting_manual_pin(sample, database):
    for month in (1, 2, 3):
        await add_charge(
            sample,
            f"manual-{month}",
            date(2026, month, 5),
            currency=None,
            currency_source="legacy_unknown",
        )
    (unreviewed,) = await detected(sample, 1)
    (created,) = await reconcile(sample, "a", 1, DAY, (unreviewed,))
    await sample.commit()

    async with database.session() as session:
        (edited,) = await apply_decision(
            session,
            "a",
            DecisionCommand(
                created.id, created.version, 0, 1, "edit", DAY, name="My plan"
            ),
        )
        session.add(
            Assignment(
                owner_id="a",
                source_id="manual-1",
                stream_id=created.id,
                decision_version=1,
                action="pin",
            )
        )
        await session.flush()
        await apply_decision(
            session,
            "a",
            DecisionCommand(
                created.id,
                edited.version,
                1,
                1,
                "confirm_currency",
                DAY,
                evidence_version_ids=("version-manual-1",),
                currency="USD",
            ),
        )
        await session.commit()

    async with database.session() as session:
        parts = await detected(session, 1)
        assert len(parts) == 2
        with pytest.raises(Conflict, match="membership changed within one generation"):
            await reconcile(session, "a", 1, DAY, parts)
        await session.rollback()
    async with database.session() as session:
        assignment = await session.scalar(
            select(Assignment).where(Assignment.owner_id == "a")
        )
        assert assignment is not None and assignment.action == "pin"
        assert assignment.stream_id == created.id
        stream = await session.get(Stream, ("a", created.id))
        assert stream is not None and stream.expected_cents is None
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        assert state is not None
        assert (state.generation, state.decision_version) == (1, 2)


async def test_unrelated_owner_edit_does_not_block_partial_currency_review(
    sample, database
):
    for month in (1, 2, 3):
        await add_charge(
            sample,
            f"partial-{month}",
            date(2026, month, 5),
            currency=None,
            currency_source="legacy_unknown",
        )
        await add_charge(
            sample,
            f"other-{month}",
            date(2026, month, 8),
            merchant="Other",
            merchant_id="entity-other",
        )
    predictions = await detected(sample, 1)
    assert len(predictions) == 2
    await reconcile(sample, "a", 1, DAY, predictions)
    original_member = await sample.scalar(
        select(Membership).where(Membership.source_id == "partial-1")
    )
    other_member = await sample.scalar(
        select(Membership).where(Membership.source_id == "other-1")
    )
    assert original_member is not None and other_member is not None
    original_id = original_member.stream_id
    other_id = other_member.stream_id
    assert original_id != other_id
    original = await sample.get(Stream, ("a", original_id))
    other = await sample.get(Stream, ("a", other_id))
    assert original is not None and other is not None
    await sample.commit()

    async with database.session() as session:
        await apply_decision(
            session,
            "a",
            DecisionCommand(
                original_id,
                original.version,
                0,
                1,
                "confirm_currency",
                DAY,
                evidence_version_ids=("version-partial-1",),
                currency="USD",
            ),
        )
        await apply_decision(
            session,
            "a",
            DecisionCommand(
                other_id, other.version, 1, 1, "edit", DAY, name="Other plan"
            ),
        )
        await session.commit()

    async with database.session() as session:
        pieces = await detected(session, 1)
        assert len(pieces) == 3
        await reconcile(session, "a", 1, DAY, pieces)
        members = (
            await session.scalars(
                select(Membership).where(
                    Membership.owner_id == "a", Membership.valid_to.is_(None)
                )
            )
        ).all()
        assert {
            row.stream_id for row in members if row.source_id.startswith("partial-")
        } == {original_id}
        assert {
            row.stream_id for row in members if row.source_id.startswith("other-")
        } == {other_id}
        reviewed = await session.get(Stream, ("a", original_id))
        unrelated = await session.get(Stream, ("a", other_id))
        assert reviewed is not None and reviewed.expected_cents is None
        assert unrelated is not None and unrelated.expected_cents == 1200
        await session.commit()

    async with database.session() as session:
        await apply_decision(
            session,
            "a",
            DecisionCommand(
                original_id,
                reviewed.version,
                2,
                1,
                "confirm_currency",
                DAY,
                evidence_version_ids=("version-partial-2", "version-partial-3"),
                currency="USD",
            ),
        )
        await reconcile(session, "a", 1, DAY, await detected(session, 1))
        restored = await session.get(Stream, ("a", original_id))
        assert restored is not None and restored.expected_cents == 1200
        assert await session.scalar(select(func.count()).select_from(Membership)) == 6
        await session.commit()


@pytest.mark.parametrize("legacy_currency", [None, "USD"])
@pytest.mark.parametrize(
    "change",
    ["correction", "new_source", "duplicate_slot", "credit", "competing_choice"],
)
async def test_partial_currency_review_does_not_follow_changed_bank_facts(
    sample, database, legacy_currency, change
):
    for month in (1, 2, 3):
        await add_charge(
            sample,
            f"partial-{month}",
            date(2026, month, 5),
            currency=legacy_currency,
            currency_source="legacy_unknown",
        )
    (unreviewed,) = await detected(sample, 1)
    (created,) = await reconcile(sample, "a", 1, DAY, (unreviewed,))
    await sample.commit()

    async with database.session() as session:
        await apply_decision(
            session,
            "a",
            DecisionCommand(
                created.id,
                created.version,
                0,
                1,
                "confirm_currency",
                DAY,
                evidence_version_ids=("version-partial-1",),
                currency="USD",
            ),
        )
        (current,) = await reconcile(session, "a", 1, DAY, await detected(session, 1))
        assert current.id == created.id
        await session.commit()

    async with database.session() as session:
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        assert state is not None
        state.generation = 2
        if change in {"correction", "competing_choice"}:
            original = await session.get(EvidenceVersion, ("a", "version-partial-1"))
            assert original is not None
            original.valid_to = 2
            await session.flush()
            session.add(
                EvidenceVersion(
                    owner_id="a",
                    id="corrected-partial-1",
                    source_id="partial-1",
                    connection_id="bank-a",
                    card_id="card-a",
                    institution_id="institution",
                    posted_date=date(2026, 1, 5),
                    amount_cents=1200,
                    currency=legacy_currency,
                    currency_source="legacy_unknown",
                    merchant_id="entity-other",
                    merchant="Other",
                    descriptor="Other",
                    observed_at=OBSERVED + timedelta(hours=1),
                    valid_from=2,
                )
            )
            changed_source = "partial-1"
        else:
            await add_charge(
                session,
                "partial-4",
                date(2026, 4, 5) if change == "new_source" else date(2026, 2, 5),
                amount=-1200 if change == "credit" else 1200,
                start=2,
                currency=legacy_currency,
                currency_source="legacy_unknown",
            )
            changed_source = "partial-4"
        await session.flush()
        visible = await load_evidence(session, "a", 2, decision_version=1)
        changed = next(row for row in visible if row.source_id == changed_source)
        assert changed.currency_source == "legacy_unknown"
        assert changed.currency == legacy_currency
        as_of = DAY if change != "new_source" else date(2026, 4, 10)
        predictions = await detected(session, 2, as_of)
        review_streams = (
            await session.scalars(select(Stream).where(Stream.owner_id == "a"))
        ).all()
        review_memberships = (
            await session.scalars(select(Membership).where(Membership.owner_id == "a"))
        ).all()
        review_decisions = (
            await session.scalars(select(Decision).where(Decision.owner_id == "a"))
        ).all()
        current_rows = {
            row.source_id: row
            for row in await load_evidence(session, "a", 2, decision_version=1)
            if row.posted_date <= as_of
        }
        assert (
            await _one_currency_review_pins(
                session,
                "a",
                state,
                review_streams,
                review_memberships,
                review_decisions,
                created.id,
                {1},
                current_rows,
                predictions,
                {},
                set(),
                as_of,
            )
            == {}
        )
        await reconcile(session, "a", 2, as_of, predictions)
        streams = (
            await session.scalars(select(Stream).where(Stream.owner_id == "a"))
        ).all()
        assert all(
            row.expected_cents is None and row.next_date is None for row in streams
        )
        other = await session.scalar(select(State).where(State.owner_id == "b"))
        assert other is not None and other.decision_version == 0
        await session.commit()
    if change in {"new_source", "duplicate_slot", "credit"}:
        return

    if change == "competing_choice":
        async with database.session() as session:
            corrected_member = await session.scalar(
                select(Membership).where(
                    Membership.owner_id == "a",
                    Membership.source_id == "partial-1",
                    Membership.valid_to.is_(None),
                )
            )
            assert corrected_member is not None
            competing = await session.get(Stream, ("a", corrected_member.stream_id))
            assert competing is not None and competing.id != created.id
            await apply_decision(
                session,
                "a",
                DecisionCommand(
                    competing.id,
                    competing.version,
                    1,
                    2,
                    "edit",
                    DAY,
                    name="Separate charge",
                ),
            )
            await session.commit()

    # A bank correction has a new immutable version. Returning to the old
    # merchant does not revive approval for that version; review it again.
    async with database.session() as session:
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        assert state is not None
        state.generation = 3
        corrected = await session.get(EvidenceVersion, ("a", "corrected-partial-1"))
        assert corrected is not None
        corrected.valid_to = 3
        await session.flush()
        session.add(
            EvidenceVersion(
                owner_id="a",
                id="restored-partial-1",
                source_id="partial-1",
                connection_id="bank-a",
                card_id="card-a",
                institution_id="institution",
                posted_date=date(2026, 1, 5),
                amount_cents=1200,
                currency=legacy_currency,
                currency_source="legacy_unknown",
                merchant_id="entity-studio",
                merchant="Studio",
                descriptor="Studio",
                observed_at=OBSERVED + timedelta(hours=2),
                valid_from=3,
            )
        )
        await session.flush()
        as_of = DAY
        (review_only,) = await detected(session, 3, as_of)
        assert review_only.expected is None
        await reconcile(session, "a", 3, as_of, (review_only,))
        members = (
            await session.scalars(
                select(Membership).where(
                    Membership.owner_id == "a", Membership.valid_to.is_(None)
                )
            )
        ).all()
        if change == "competing_choice":
            assert {row.stream_id for row in members} != {created.id}
            streams = (
                await session.scalars(select(Stream).where(Stream.owner_id == "a"))
            ).all()
            assert all(
                row.expected_cents is None and row.next_date is None for row in streams
            )
            await session.rollback()
            return
        assert {row.stream_id for row in members} == {created.id}
        original_stream = await session.get(Stream, ("a", created.id))
        assert original_stream is not None
        assert original_stream.expected_cents is None
        await session.commit()

    async with database.session() as session:
        await apply_decision(
            session,
            "a",
            DecisionCommand(
                created.id,
                original_stream.version,
                1,
                3,
                "confirm_currency",
                DAY,
                evidence_version_ids=(
                    "restored-partial-1",
                    "version-partial-2",
                    "version-partial-3",
                ),
                currency="USD",
            ),
        )
        (supported,) = await detected(session, 3, DAY)
        assert supported.expected == Money("USD", 1200)
        await reconcile(session, "a", 3, DAY, (supported,))
        restored = await session.get(Stream, ("a", created.id))
        assert restored is not None
        assert restored.expected_cents == 1200
        assert restored.next_date is not None
        await session.commit()


async def test_repeated_reconciliation_keeps_one_identity_and_no_new_decisions(sample):
    p = await seed_track(sample)
    (first,) = await reconcile(sample, "a", 1, DAY, (p,))
    assert first.status == "active" and first.version == 1
    assert await sample.scalar(select(func.count()).select_from(Membership)) == 3
    (again,) = await reconcile(sample, "a", 1, DAY, (p,))
    assert again == first
    assert await sample.scalar(select(func.count()).select_from(Stream)) == 1
    assert await sample.scalar(select(func.count()).select_from(Decision)) == 0
    with pytest.raises(ValueError, match="unavailable owner evidence"):
        await reconcile(sample, "b", 1, DAY, (p,))


async def test_same_currency_owner_amount_edit_survives_identical_reconciliation(
    sample,
):
    candidate = await seed_track(sample)
    (first,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    sample.add(
        Decision(
            owner_id="a",
            version=1,
            stream_id=first.id,
            action="edit",
            effective_date=DAY,
            expected_cents=2000,
            expected_currency="USD",
        )
    )
    state = await sample.scalar(select(State).where(State.owner_id == "a"))
    state.decision_version = 1
    await sample.flush()

    (edited,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    stream = await sample.get(Stream, ("a", first.id))
    assert edited.id == first.id and edited.status == "active"
    assert stream.expected_cents == 2000
    assert stream.expected_currency == "USD"
    assert stream.next_date == date(2026, 4, 5)
    edited_version = edited.version

    (again,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    await sample.refresh(stream)
    assert again == edited and again.version == edited_version
    assert stream.expected_cents == 2000
    assert stream.next_date == date(2026, 4, 5)
    assert "identity_conflict" not in {item["code"] for item in stream.reasons}
    assert await sample.scalar(select(func.count()).select_from(Stream)) == 1


async def test_owner_amount_edit_does_not_mask_corrected_source_price_conflict(sample):
    original = await seed_track(sample)
    (first,) = await reconcile(sample, "a", 1, DAY, (original,))
    sample.add(
        Decision(
            owner_id="a",
            version=1,
            stream_id=first.id,
            action="edit",
            effective_date=DAY,
            expected_cents=2000,
            expected_currency="USD",
        )
    )
    state = await sample.scalar(select(State).where(State.owner_id == "a"))
    state.decision_version = 1
    await sample.flush()
    await reconcile(sample, "a", 1, DAY, (original,))
    stream = await sample.get(Stream, ("a", first.id))
    assert stream.expected_cents == 2000

    old = await sample.scalar(
        select(EvidenceVersion).where(EvidenceVersion.source_id == "s3")
    )
    old.valid_to = 2
    transaction = await sample.scalar(
        select(Transaction).where(Transaction.plaid_transaction_id == "provider-s3")
    )
    transaction.amount_cents = 2100
    state.generation = 2
    await sample.flush()
    sample.add(
        EvidenceVersion(
            owner_id="a",
            id="corrected-price-s3",
            source_id="s3",
            connection_id="bank-a",
            card_id="card-a",
            institution_id="institution",
            posted_date=date(2026, 3, 5),
            amount_cents=2100,
            currency="USD",
            currency_source="explicit",
            merchant_id="entity-studio",
            merchant="Studio",
            descriptor="Studio",
            observed_at=OBSERVED,
            valid_from=2,
        )
    )
    await sample.flush()
    corrected = replace(original, expected=Money("USD", 2100))
    (after,) = await reconcile(sample, "a", 2, DAY, (corrected,))
    assert after.id == first.id
    assert "identity_conflict" in {row["code"] for row in stream.reasons}
    assert stream.next_date is None and stream.expected_cents is None


async def test_older_as_of_cannot_rewind_later_projection(sample):
    candidate = await seed_track(sample)
    (first,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    assert first.status == "active"
    later = date(2026, 4, 10)
    (advanced,) = await reconcile(sample, "a", 1, later, (candidate,))
    assert advanced.status == "late"
    stream = await sample.get(Stream, ("a", first.id))
    assert stream.next_date is None
    state = await sample.scalar(select(State).where(State.owner_id == "a"))
    assert state.processed_date == later

    with pytest.raises(Conflict, match="processed date"):
        await reconcile(sample, "a", 1, DAY, (candidate,))
    await sample.refresh(stream)
    assert stream.version == advanced.version and stream.status == "late"
    assert stream.next_date is None and state.processed_date == later

    state.generation = 2
    await sample.flush()
    with pytest.raises(Conflict, match="processed date"):
        await reconcile(sample, "a", 2, DAY, (candidate,))
    assert state.processed_date == later
    other = await sample.scalar(select(State).where(State.owner_id == "b"))
    assert other.processed_date is None


async def test_cached_owner_stream_and_membership_reload_after_other_session_commits(
    sample, database
):
    candidate = await seed_track(sample)
    (first,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    cached_state = await sample.scalar(select(State).where(State.owner_id == "a"))
    cached_stream = await sample.get(Stream, ("a", first.id))
    await sample.scalar(
        select(Membership).where(
            Membership.owner_id == "a", Membership.source_id == "s1"
        )
    )
    await sample.commit()

    async with database.session() as writer:
        state = await writer.get(State, ("a", cached_state.id))
        stream = await writer.get(Stream, ("a", first.id))
        membership = await writer.scalar(
            select(Membership).where(
                Membership.owner_id == "a", Membership.source_id == "s1"
            )
        )
        state.generation = 2
        stream.version = 9
        stream.next_date = None
        membership.valid_to = 2
        await writer.commit()

    assert cached_state.generation == 1
    assert cached_stream.version == first.version
    with pytest.raises(Conflict, match="evidence generation"):
        await reconcile(sample, "a", 1, DAY, (candidate,))
    (after,) = await reconcile(sample, "a", 2, DAY, (candidate,))
    assert after.id == first.id and after.version == 10
    assert cached_state.generation == 2 and cached_state.processed_generation == 2
    assert cached_stream.next_date == date(2026, 4, 5)
    assert await sample.scalar(select(func.count()).select_from(Membership)) == 4
    open_sources = (
        await sample.scalars(
            select(Membership.source_id).where(
                Membership.owner_id == "a", Membership.valid_to.is_(None)
            )
        )
    ).all()
    assert sorted(open_sources) == ["s1", "s2", "s3"]


async def test_cached_processed_date_cannot_rewind_after_other_session_commit(
    sample, database
):
    candidate = await seed_track(sample)
    (first,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    cached_state = await sample.scalar(select(State).where(State.owner_id == "a"))
    await sample.commit()

    later = date(2026, 4, 10)
    async with database.session() as writer:
        state = await writer.get(State, ("a", cached_state.id))
        stream = await writer.get(Stream, ("a", first.id))
        state.processed_date = later
        stream.status = "late"
        stream.next_date = None
        stream.version = 7
        await writer.commit()

    assert cached_state.processed_date == DAY
    with pytest.raises(Conflict, match="processed date"):
        await reconcile(sample, "a", 1, DAY, (candidate,))
    assert cached_state.processed_date == later
    async with database.session() as reader:
        stream = await reader.get(Stream, ("a", first.id))
        assert stream.version == 7 and stream.status == "late"
        assert stream.next_date is None


async def test_cached_bank_health_cannot_restore_forecast_after_other_session_error(
    sample, database
):
    candidate = await seed_track(sample)
    (first,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    bank = await sample.get(BankConnection, "bank-a")
    await sample.commit()

    async with database.session() as writer:
        changed = await writer.get(BankConnection, "bank-a")
        changed.last_error_code = "ITEM_LOGIN_REQUIRED"
        await writer.commit()

    assert bank.last_error_code is None
    (after,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    assert after.id == first.id and after.status == "unsupported"
    assert bank.last_error_code == "ITEM_LOGIN_REQUIRED"
    stream = await sample.get(Stream, ("a", first.id))
    assert stream.next_date is None


async def test_source_correction_preserves_identity_and_price_history(sample):
    original = await seed_track(sample)
    (first,) = await reconcile(sample, "a", 1, DAY, (original,))
    old = await sample.scalar(
        select(EvidenceVersion).where(EvidenceVersion.source_id == "s3")
    )
    old.valid_to = 2
    transaction = await sample.scalar(
        select(Transaction).where(Transaction.plaid_transaction_id == "provider-s3")
    )
    transaction.amount_cents = 1600
    state = await sample.scalar(select(State).where(State.owner_id == "a"))
    state.generation = 2
    await sample.flush()
    sample.add(
        EvidenceVersion(
            owner_id="a",
            id="corrected-s3",
            source_id="s3",
            connection_id="bank-a",
            card_id="card-a",
            institution_id="institution",
            posted_date=date(2026, 3, 5),
            amount_cents=1600,
            currency="USD",
            currency_source="explicit",
            merchant_id="entity-studio",
            merchant="Studio",
            descriptor="Studio",
            observed_at=OBSERVED,
            valid_from=2,
        )
    )
    await sample.flush()
    corrected = replace(
        db_prediction(price=1600, key="renamed-hint"),
        reasons=(
            Reason("price_change", (("date", date(2026, 3, 5)), ("delta_cents", 400))),
        ),
    )
    (second,) = await reconcile(sample, "a", 2, DAY, (corrected,))
    assert second.id == first.id
    assert second.version > first.version
    assert await sample.scalar(select(func.count()).select_from(Membership)) == 3
    assert (
        next(
            row for row in await load_evidence(sample, "a", 1) if row.source_id == "s3"
        ).amount_cents
        == 1200
    )
    assert (
        next(
            row for row in await load_evidence(sample, "a", 2) if row.source_id == "s3"
        ).amount_cents
        == 1600
    )
    stream = await sample.get(Stream, ("a", second.id))
    assert {reason["code"] for reason in stream.reasons} == {
        "price_change",
        "identity_conflict",
        "currency_unverified",
    }
    assert stream.reasons[0] == {
        "code": "price_change",
        "facts": {"date": "2026-03-05", "delta_cents": 400},
    }
    assert stream.expected_cents is None and stream.next_date is None


def test_persisted_reasons_reject_unstructured_provider_text():
    safe = _reason_json(
        (
            Reason("observations", (("count", 3),)),
            Reason("price_change", (("date", DAY), ("delta_cents", -50))),
        )
    )
    assert safe[1]["facts"] == {"date": "2026-03-10", "delta_cents": -50}
    with pytest.raises(ValueError, match="unrecognized"):
        _reason_json((Reason("provider_message", (("text", "secret"),)),))
    with pytest.raises(ValueError, match="unexpected"):
        _reason_json((Reason("observations", (("descriptor", "secret"),)),))


def test_persisted_resolution_reasons_validate_currency_and_civil_dates():
    reasons = _reason_json(
        (
            Reason(
                "currency_conflict",
                (("detected_currency", "USD"), ("override_currency", "EUR")),
            ),
            Reason("currency_unverified"),
            Reason(
                "anchor_conflict",
                (("confirmed_anchor", DAY), ("detected_anchor", None)),
            ),
        )
    )
    assert reasons == [
        {
            "code": "currency_conflict",
            "facts": {"detected_currency": "USD", "override_currency": "EUR"},
        },
        {"code": "currency_unverified", "facts": {}},
        {
            "code": "anchor_conflict",
            "facts": {"confirmed_anchor": "2026-03-10", "detected_anchor": None},
        },
    ]
    with pytest.raises(ValueError, match="currency"):
        _reason_json(
            (Reason("currency_conflict", (("detected_currency", "Bank secret"),)),)
        )
    with pytest.raises(ValueError, match="anchor"):
        _reason_json(
            (
                Reason(
                    "anchor_conflict",
                    (("confirmed_anchor", "provider text"), ("detected_anchor", DAY)),
                ),
            )
        )


def test_identity_restoration_marker_rejects_unstructured_or_partial_facts():
    facts = (
        ("baseline_generation", 1),
        ("baseline_algorithm_version", "2"),
        ("baseline_config_version", "1"),
    )
    assert _reason_json((Reason("identity_conflict", facts),)) == [
        {
            "code": "identity_conflict",
            "facts": {
                "baseline_generation": 1,
                "baseline_algorithm_version": "2",
                "baseline_config_version": "1",
            },
        }
    ]
    with pytest.raises(ValueError, match="unexpected"):
        _reason_json((Reason("identity_conflict", (("baseline_generation", 1),)),))
    with pytest.raises(ValueError, match="identity baseline"):
        _reason_json(
            (
                Reason(
                    "identity_conflict",
                    facts[:-1] + (("baseline_config_version", "bank secret"),),
                ),
            )
        )
    with pytest.raises(ValueError, match="identity baseline"):
        _reason_json(
            (Reason("identity_conflict", (("baseline_generation", True),) + facts[1:]),)
        )


async def test_reconcile_uses_supplied_session_and_leaves_sentinel_untouched(
    sample, tmp_path, monkeypatch
):
    sentinel = tmp_path / "sentinel.db"
    with sqlite3.connect(sentinel) as connection:
        connection.execute("CREATE TABLE marker (value INTEGER NOT NULL)")
        connection.execute("INSERT INTO marker VALUES (77)")
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{sentinel}")
    p = await seed_track(sample)
    await reconcile(sample, "a", 1, DAY, (p,))
    with sqlite3.connect(sentinel) as connection:
        assert connection.execute("SELECT value FROM marker").fetchone() == (77,)
        assert connection.execute(
            "SELECT count(*) FROM sqlite_master WHERE name = 'si_streams'"
        ).fetchone() == (0,)


async def test_real_grouping_and_detection_reconcile_without_raw_descriptors(sample):
    await seed_track(sample)
    predictions = await detected(sample, 1)
    (item,) = await reconcile(sample, "a", 1, DAY, predictions)
    assert item.status == "active"
    stream = await sample.get(Stream, ("a", item.id))
    assert stream.expected_cents == 1200
    assert "Studio" not in repr(stream.reasons)


async def test_ambiguous_split_never_inherits_old_decision_or_churns_ids(sample):
    original = await seed_track(sample)
    (old,) = await reconcile(sample, "a", 1, DAY, (original,))
    sample.add(
        Decision(
            owner_id="a",
            version=1,
            stream_id=old.id,
            action="confirm",
            effective_date=DAY,
            confirmed=True,
        )
    )
    state = await sample.scalar(select(State).where(State.owner_id == "a"))
    state.generation = 2
    state.decision_version = 1
    await sample.flush()
    split = (
        db_prediction(("s1", "s2"), key="left"),
        db_prediction(("s3",), key="right"),
    )
    first = await reconcile(sample, "a", 2, DAY, split)
    assert len(first) == 3
    assert next(row for row in first if row.id == old.id).status == "unsupported"
    assert len({row.id for row in first if row.id != old.id}) == 2
    assert await sample.scalar(select(func.count()).select_from(Decision)) == 1
    assert await reconcile(sample, "a", 2, DAY, split) == first


async def test_unique_new_card_continues_same_identity_after_old_sources_close(sample):
    await seed_track(sample)
    (original,) = await detected(sample, 1)
    (first,) = await reconcile(sample, "a", 1, DAY, (original,))
    sample.add(
        CardAccount(
            id="card-b",
            connection_id="bank-a",
            plaid_account_id="account-b",
            name="Replacement card",
        )
    )
    await sample.flush()
    for row in (await sample.scalars(select(EvidenceVersion))).all():
        row.valid_to = 2
    old_card = await sample.get(CardAccount, "card-a")
    old_card.is_active = False
    state = await sample.scalar(select(State).where(State.owner_id == "a"))
    state.generation = 2
    await sample.flush()
    for month in (4, 5, 6):
        await add_charge(
            sample,
            f"n{month}",
            date(2026, month, 5),
            start=2,
            card_id="card-b",
        )
    as_of = date(2026, 6, 10)
    assert {row.source_id for row in await load_evidence(sample, "a", 1)} == {
        "s1",
        "s2",
        "s3",
    }
    (newcomer,) = await detected(sample, 2, as_of)
    assert original.key != newcomer.key
    (continued,) = await reconcile(sample, "a", 2, as_of, (newcomer,))
    assert continued.id == first.id
    assert await sample.scalar(select(func.count()).select_from(Stream)) == 1
    assert await sample.scalar(select(func.count()).select_from(Membership)) == 6


@pytest.mark.parametrize(
    ("health", "covered", "status"),
    (
        (datetime(2026, 12, 11, tzinfo=UTC), date(2026, 12, 10), "possibly_canceled"),
        (datetime(2026, 4, 1, tzinfo=UTC), date(2026, 3, 31), "unsupported"),
        (None, None, "unsupported"),
    ),
)
async def test_missed_months_never_roll_past_due_charge_into_future_forecast(
    sample, health, covered, status
):
    p = await seed_track(sample)
    p = replace(p, next_date=date(2027, 1, 5))
    bank = await sample.get(BankConnection, "bank-a")
    bank.last_successful_sync_at = health
    await sample.flush()
    as_of = date(2026, 12, 10)
    (projected,) = await reconcile(sample, "a", 1, as_of, (p,))
    assert projected.status == status
    stream = await sample.get(Stream, ("a", projected.id))
    assert stream.next_date is None
    resolved = resolve(
        (p,),
        (),
        (Link(projected.id, p.key, p.evidence_ids, date(2026, 3, 5), covered),),
        as_of,
    )[0]
    assert resolved.lifecycle.value == status
    assert resolved.historically_recognized
    assert not resolved.included and resolved.next_date is None


async def test_purged_sources_clear_projection_but_keep_manual_decision(sample):
    p = await seed_track(sample)
    (first,) = await reconcile(sample, "a", 1, DAY, (p,))
    sample.add(
        Decision(
            owner_id="a",
            version=1,
            stream_id=first.id,
            action="cancel",
            effective_date=DAY,
            canceled_on=DAY,
        )
    )
    state = await sample.scalar(select(State).where(State.owner_id == "a"))
    state.generation = 2
    state.decision_version = 1
    await sample.flush()
    await sample.execute(delete(Source).where(Source.owner_id == "a"))
    await sample.flush()
    (retained,) = await reconcile(sample, "a", 2, date(2026, 4, 10), ())
    assert retained.id == first.id and retained.status == "canceled"
    stream = await sample.get(Stream, ("a", first.id))
    assert stream.prediction_key is None and stream.reasons is None
    assert stream.expected_cents is None and stream.next_date is None
    assert await sample.scalar(select(func.count()).select_from(Decision)) == 1


async def test_stale_generation_and_other_owner_cannot_claim_sources(sample):
    candidate = await seed_track(sample)
    with pytest.raises(Conflict, match="generation"):
        await reconcile(sample, "a", 0, DAY, (candidate,))
    with pytest.raises(ValueError, match="unavailable owner evidence"):
        await reconcile(sample, "b", 1, DAY, (candidate,))
    assert await sample.scalar(select(func.count()).select_from(Stream)) == 0
    (created,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    assert created.status == "active"
    other = await sample.scalar(select(State).where(State.owner_id == "b"))
    assert other.processed_generation == 0


@pytest.mark.parametrize("corrected_count", (1, 3))
async def test_prior_generation_merchant_identity_survives_current_correction(
    sample, corrected_count
):
    candidate = await seed_track(sample)
    (first,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    old_rows = (await sample.scalars(select(EvidenceVersion))).all()
    corrected_rows = [
        row for row in old_rows if corrected_count == 3 or row.source_id == "s3"
    ]
    for old in corrected_rows:
        old.valid_to = 2
    state = await sample.scalar(select(State).where(State.owner_id == "a"))
    state.generation = 2
    await sample.flush()
    for old in corrected_rows:
        sample.add(
            EvidenceVersion(
                owner_id="a",
                id=f"different-merchant-{old.source_id}",
                source_id=old.source_id,
                connection_id="bank-a",
                card_id="card-a",
                institution_id="institution",
                posted_date=old.posted_date,
                amount_cents=1200,
                currency="USD",
                currency_source="explicit",
                merchant_id="entity-other",
                merchant="Other",
                descriptor="Other",
                observed_at=OBSERVED,
                valid_from=2,
            )
        )
    await sample.flush()
    corrected = replace(candidate, key="different-merchant")
    (after,) = await reconcile(sample, "a", 2, DAY, (corrected,))
    assert after.id == first.id
    stream = await sample.get(Stream, ("a", first.id))
    assert "identity_conflict" in {item["code"] for item in stream.reasons}
    assert stream.next_date is None and stream.expected_cents is None
    assert await reconcile(sample, "a", 2, DAY, (corrected,)) == (after,)


async def _replace_track_versions(
    sample,
    generation: int,
    merchant: str,
    *,
    currency: str = "USD",
    descriptor: str | None = None,
    amount: int = 1200,
) -> None:
    previous = (
        await sample.scalars(
            select(EvidenceVersion)
            .where(EvidenceVersion.owner_id == "a", EvidenceVersion.valid_to.is_(None))
            .order_by(EvidenceVersion.source_id)
        )
    ).all()
    for row in previous:
        row.valid_to = generation
        cache = await sample.get(Transaction, f"tx-{row.source_id}")
        cache.amount_cents = amount
        cache.currency_code = currency
    await sample.flush()
    for row in previous:
        sample.add(
            EvidenceVersion(
                owner_id="a",
                id=f"version-{generation}-{row.source_id}",
                source_id=row.source_id,
                connection_id=row.connection_id,
                card_id=row.card_id,
                institution_id=row.institution_id,
                posted_date=row.posted_date,
                amount_cents=amount,
                currency=currency,
                currency_source="explicit",
                merchant_id=f"entity-{merchant.lower()}",
                merchant=merchant,
                descriptor=descriptor or merchant,
                category=row.category,
                predecessor_id=row.predecessor_id,
                observed_at=OBSERVED,
                valid_from=generation,
            )
        )
    state = await sample.scalar(select(State).where(State.owner_id == "a"))
    state.generation = generation
    await sample.flush()


async def test_exact_restoration_recovers_conflicted_stream_once(sample):
    await seed_track(sample)
    (original,) = await detected(sample, 1)
    (first,) = await reconcile(sample, "a", 1, DAY, (original,))
    stream = await sample.get(Stream, ("a", first.id))
    assert stream.next_date == date(2026, 4, 5)

    await _replace_track_versions(sample, 2, "Other")
    (contradictory,) = await detected(sample, 2)
    (withheld,) = await reconcile(sample, "a", 2, DAY, (contradictory,))
    assert withheld.id == first.id
    assert stream.next_date is None and stream.expected_cents is None
    assert "identity_conflict" in {reason["code"] for reason in stream.reasons}
    marker = next(
        reason["facts"]
        for reason in stream.reasons
        if reason["code"] == "identity_conflict"
    )
    assert marker == {
        "baseline_generation": 1,
        "baseline_algorithm_version": original.algorithm_version,
        "baseline_config_version": original.config_version,
    }
    assert await reconcile(sample, "a", 2, DAY, (contradictory,)) == (withheld,)

    await _replace_track_versions(sample, 3, "Studio")
    (restored_prediction,) = await detected(sample, 3)
    assert restored_prediction.expected == Money("USD", 1200)
    (restored,) = await reconcile(sample, "a", 3, DAY, (restored_prediction,))
    assert restored.id == first.id and restored.status == "active"
    assert stream.next_date == date(2026, 4, 5)
    assert stream.expected_cents == 1200 and stream.expected_currency == "USD"
    assert "identity_conflict" not in {reason["code"] for reason in stream.reasons}
    assert await reconcile(sample, "a", 3, DAY, (restored_prediction,)) == (restored,)
    assert await sample.scalar(select(func.count()).select_from(Decision)) == 0


@pytest.mark.parametrize(
    ("currency", "descriptor", "amount"),
    (
        ("CAD", "Studio", 1200),
        ("USD", "Studio Premium", 1200),
        ("USD", "Studio", 1300),
    ),
)
async def test_restoration_requires_every_original_versioned_fact(
    sample, currency, descriptor, amount
):
    await seed_track(sample)
    (original,) = await detected(sample, 1)
    (first,) = await reconcile(sample, "a", 1, DAY, (original,))
    stream = await sample.get(Stream, ("a", first.id))

    await _replace_track_versions(sample, 2, "Other")
    (contradictory,) = await detected(sample, 2)
    await reconcile(sample, "a", 2, DAY, (contradictory,))
    assert stream.next_date is None

    await _replace_track_versions(
        sample, 3, "Studio", currency=currency, descriptor=descriptor, amount=amount
    )
    (not_exact,) = await detected(sample, 3)
    (withheld,) = await reconcile(sample, "a", 3, DAY, (not_exact,))
    assert withheld.id == first.id
    assert stream.next_date is None and stream.expected_cents is None
    assert "identity_conflict" in {reason["code"] for reason in stream.reasons}
    assert await reconcile(sample, "a", 3, DAY, (not_exact,)) == (withheld,)

    await _replace_track_versions(sample, 4, "Studio")
    (exact,) = await detected(sample, 4)
    (restored,) = await reconcile(sample, "a", 4, DAY, (exact,))
    assert restored.id == first.id
    assert stream.next_date == date(2026, 4, 5)
    assert stream.expected_cents == 1200 and stream.expected_currency == "USD"
    assert await reconcile(sample, "a", 4, DAY, (exact,)) == (restored,)


async def test_restoration_does_not_follow_changed_detector_config_on_rerun(sample):
    await seed_track(sample)
    (original,) = await detected(sample, 1)
    (first,) = await reconcile(sample, "a", 1, DAY, (original,))
    stream = await sample.get(Stream, ("a", first.id))

    await _replace_track_versions(sample, 2, "Other")
    (contradictory,) = await detected(sample, 2)
    await reconcile(sample, "a", 2, DAY, (contradictory,))
    assert stream.next_date is None

    await _replace_track_versions(sample, 3, "Studio")
    (restored_prediction,) = await detected(sample, 3)
    changed_config = replace(restored_prediction, config_version="next-rules")
    (withheld,) = await reconcile(sample, "a", 3, DAY, (changed_config,))
    assert withheld.id == first.id
    assert stream.next_date is None and stream.expected_cents is None
    assert await reconcile(sample, "a", 3, DAY, (changed_config,)) == (withheld,)
    assert stream.next_date is None and stream.expected_cents is None


async def test_unmarked_legacy_identity_conflict_has_no_rollback_proof(sample):
    await seed_track(sample)
    (candidate,) = await detected(sample, 1)
    (first,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    stream = await sample.get(Stream, ("a", first.id))
    stream.reasons = [{"code": "identity_conflict", "facts": {}}]
    await sample.flush()

    (withheld,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    assert withheld.id == first.id
    assert stream.next_date is None and stream.expected_cents is None
    assert (
        next(
            reason["facts"]
            for reason in stream.reasons
            if reason["code"] == "identity_conflict"
        )
        == {}
    )
    assert await reconcile(sample, "a", 1, DAY, (candidate,)) == (withheld,)


async def test_disconnected_bank_evidence_cannot_keep_a_forecast(sample):
    candidate = await seed_track(sample)
    (first,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    bank = await sample.get(BankConnection, "bank-a")
    bank.lifecycle_status = "disconnected"
    state = await sample.scalar(select(State).where(State.owner_id == "a"))
    state.generation = 2
    await sample.flush()
    assert await load_evidence(sample, "a", 1) == []
    (after,) = await reconcile(sample, "a", 2, DAY, ())
    assert after.id == first.id and after.status == "unsupported"
    stream = await sample.get(Stream, ("a", first.id))
    assert stream.next_date is None


async def test_closed_source_reappears_without_stream_id_churn(sample):
    candidate = await seed_track(sample)
    (first,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    for row in (await sample.scalars(select(EvidenceVersion))).all():
        row.valid_to = 2
    state = await sample.scalar(select(State).where(State.owner_id == "a"))
    state.generation = 2
    await sample.flush()
    (lost,) = await reconcile(sample, "a", 2, DAY, ())
    assert lost.id == first.id and lost.status == "unsupported"
    for month in (1, 2, 3):
        sample.add(
            EvidenceVersion(
                owner_id="a",
                id=f"returned-s{month}",
                source_id=f"s{month}",
                connection_id="bank-a",
                card_id="card-a",
                institution_id="institution",
                posted_date=date(2026, month, 5),
                amount_cents=1200,
                currency="USD",
                currency_source="explicit",
                merchant_id="entity-studio",
                merchant="Studio",
                descriptor="Studio",
                observed_at=OBSERVED,
                valid_from=3,
            )
        )
    state.generation = 3
    await sample.flush()
    (returned,) = await reconcile(sample, "a", 3, DAY, (candidate,))
    assert returned.id == first.id and returned.status == "active"
    assert await sample.scalar(select(func.count()).select_from(Membership)) == 6
    assert await reconcile(sample, "a", 3, DAY, (candidate,)) == (returned,)


async def test_legacy_confirmed_row_does_not_authorize_forward_money(sample):
    candidate = await seed_track(sample)
    (first,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    stream = await sample.get(Stream, ("a", first.id))
    assert stream.next_date == date(2026, 4, 5)
    sample.add(
        Decision(
            owner_id="a",
            version=1,
            stream_id=first.id,
            action="confirm",
            effective_date=DAY,
            confirmed=True,
        )
    )
    state = await sample.scalar(select(State).where(State.owner_id == "a"))
    state.decision_version = 1
    await sample.flush()
    (after,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    assert after.id == first.id
    assert stream.next_date is None
    assert stream.expected_cents is None
    assert await sample.scalar(select(func.count()).select_from(Decision)) == 1


async def test_migrated_public_decision_round_trip_restores_only_verified_forecast(
    sample, database
):
    await seed_track(sample)
    (candidate,) = await detected(sample, 1)
    (initial,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    assert initial.status == "active"
    await sample.commit()

    async with database.session() as session:
        (chosen,) = await apply_decision(
            session,
            "a",
            DecisionCommand(initial.id, initial.version, 0, 1, "confirm", DAY),
        )
        assert type(chosen) is StreamVersion
        assert chosen.decision_version == 1 and chosen.version == initial.version + 1
        stream = await session.get(Stream, ("a", initial.id))
        assert stream.next_date is None and stream.expected_cents is None
        await session.commit()

    async with database.session() as session:
        (confirmed,) = await reconcile(session, "a", 1, DAY, (candidate,))
        stream = await session.get(Stream, ("a", initial.id))
        assert confirmed.id == initial.id and stream.next_date == date(2026, 4, 5)
        assert stream.expected_cents == 1200 and stream.expected_currency == "USD"
        saved = await session.scalar(select(Decision).where(Decision.owner_id == "a"))
        assert saved.confirmed_frequency == "monthly"
        assert saved.confirmed_currency == "USD"
        assert saved.confirmed_anchor == date(2026, 1, 5)
        assert not saved.cadence_confirmation_pending
        (edited,) = await apply_decision(
            session,
            "a",
            DecisionCommand(
                initial.id,
                confirmed.version,
                1,
                1,
                "edit",
                DAY,
                expected=Money("USD", 2000),
            ),
        )
        assert edited.decision_version == 2
        assert stream.next_date is None and stream.expected_cents is None
        await session.commit()

    async with database.session() as session:
        (overridden,) = await reconcile(session, "a", 1, DAY, (candidate,))
        stream = await session.get(Stream, ("a", initial.id))
        assert stream.next_date == date(2026, 4, 5)
        assert stream.expected_cents == 2000 and stream.expected_currency == "USD"
        assert await reconcile(session, "a", 1, DAY, (candidate,)) == (overridden,)
        assert await session.scalar(select(func.count()).select_from(Decision)) == 2
        other = await session.scalar(select(State).where(State.owner_id == "b"))
        assert other.decision_version == 0


async def test_migrated_two_stream_choices_keep_one_owner_decision_clock(
    sample, database
):
    await seed_track(sample)
    for month in (1, 2, 3):
        await add_charge(
            sample,
            f"other-{month}",
            date(2026, month, 7),
            amount=1800,
            merchant="Other merchant",
            merchant_id="entity-other",
        )
    candidates = await detected(sample, 1)
    assert len(candidates) == 2
    versions = await reconcile(sample, "a", 1, DAY, candidates)
    assert len(versions) == 2 and {item.status for item in versions} == {"active"}
    await sample.commit()

    first, second = versions
    for stream_id, expected_owner_version in (
        (first.id, 1),
        (second.id, 2),
        (first.id, 3),
    ):
        async with database.session() as session:
            row = await session.get(Stream, ("a", stream_id))
            (written,) = await apply_decision(
                session,
                "a",
                DecisionCommand(
                    stream_id,
                    row.version,
                    expected_owner_version - 1,
                    1,
                    "edit",
                    DAY,
                    name=f"Choice {expected_owner_version}",
                ),
            )
            assert written.decision_version == expected_owner_version
            await session.commit()

    async with database.session() as session:
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        stream = await session.get(Stream, ("a", second.id))
        assert state.decision_version == 3
        with pytest.raises(Conflict):
            await apply_decision(
                session,
                "a",
                DecisionCommand(second.id, stream.version, 2, 1, "edit", DAY),
            )
        await session.commit()

    async with database.session() as session:
        rows = (
            await session.scalars(
                select(Decision)
                .where(Decision.owner_id == "a")
                .order_by(Decision.version)
            )
        ).all()
        assert [(row.version, row.stream_id) for row in rows] == [
            (1, first.id),
            (2, second.id),
            (3, first.id),
        ]
        assert (await session.get(Stream, ("a", second.id))).version == stream.version
        other = await session.scalar(select(State).where(State.owner_id == "b"))
        assert other.decision_version == 0


@pytest.mark.parametrize(("currency", "posting_day"), [("CAD", 5), ("USD", 10)])
async def test_migrated_corrected_sources_cannot_inherit_prior_confirmation(
    sample, database, currency, posting_day
):
    await seed_track(sample)
    (original,) = await detected(sample, 1)
    (current,) = await reconcile(sample, "a", 1, DAY, (original,))
    await sample.commit()
    async with database.session() as session:
        await apply_decision(
            session,
            "a",
            DecisionCommand(current.id, current.version, 0, 1, "confirm", DAY),
        )
        await session.commit()
    async with database.session() as session:
        (current,) = await reconcile(session, "a", 1, DAY, (original,))
        stream = await session.get(Stream, ("a", current.id))
        assert stream.next_date is not None
        await session.commit()
    stream_id = current.id

    async with database.session() as session:
        for month in (1, 2, 3):
            source_id = f"s{month}"
            old = await session.get(EvidenceVersion, ("a", f"version-{source_id}"))
            old.valid_to = 2
            transaction = await session.get(Transaction, f"tx-{source_id}")
            transaction.posted_date = date(2026, month, posting_day)
            transaction.currency_code = currency
        await session.flush()
        for month in (1, 2, 3):
            source_id = f"s{month}"
            session.add(
                EvidenceVersion(
                    owner_id="a",
                    id=f"corrected-{source_id}",
                    source_id=source_id,
                    connection_id="bank-a",
                    card_id="card-a",
                    institution_id="institution",
                    posted_date=date(2026, month, posting_day),
                    amount_cents=1200,
                    currency=currency,
                    currency_source="explicit",
                    merchant_id="entity-studio",
                    merchant="Studio",
                    descriptor="Studio",
                    observed_at=OBSERVED,
                    valid_from=2,
                )
            )
        state = await session.scalar(select(State).where(State.owner_id == "a"))
        state.generation = 2
        await session.commit()

    async with database.session() as session:
        (corrected,) = await detected(session, 2)
        assert corrected.evidence_ids == original.evidence_ids
        (current,) = await reconcile(session, "a", 2, DAY, (corrected,))
        stream = await session.get(Stream, ("a", current.id))
        assert current.id == stream_id
        assert stream.next_date is None
        assert await session.scalar(select(func.count()).select_from(Decision)) == 1
        choice = await session.scalar(select(Decision).where(Decision.owner_id == "a"))
        assert choice.confirmed_currency == "USD"
        assert choice.confirmed_anchor == date(2026, 1, 5)


async def test_migrated_public_decision_cadence_and_dispositions(sample, database):
    await seed_track(sample)
    (candidate,) = await detected(sample, 1)
    (current,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    await sample.commit()

    async with database.session() as session:
        (current,) = await apply_decision(
            session,
            "a",
            DecisionCommand(current.id, current.version, 0, 1, "confirm", DAY),
        )
        await session.commit()
    async with database.session() as session:
        (current,) = await reconcile(session, "a", 1, DAY, (candidate,))
        (current,) = await apply_decision(
            session,
            "a",
            DecisionCommand(
                current.id,
                current.version,
                1,
                1,
                "edit",
                DAY,
                frequency=Frequency.WEEKLY,
            ),
        )
        await session.commit()

    async with database.session() as session:
        (current,) = await reconcile(session, "a", 1, DAY, (candidate,))
        stream = await session.get(Stream, ("a", current.id))
        assert stream.next_date is None
        latest = await session.scalar(
            select(Decision)
            .where(Decision.owner_id == "a")
            .order_by(Decision.version.desc())
        )
        assert latest.cadence_confirmation_pending
        assert latest.confirmed_frequency == "monthly"
        (current,) = await apply_decision(
            session,
            "a",
            DecisionCommand(current.id, current.version, 2, 1, "confirm", DAY),
        )
        await session.commit()

    async with database.session() as session:
        (current,) = await reconcile(session, "a", 1, DAY, (candidate,))
        stream = await session.get(Stream, ("a", current.id))
        assert stream.next_date is not None and stream.expected_cents == 1200
        for action in ("dismiss", "restore", "cancel"):
            (written,) = await apply_decision(
                session,
                "a",
                DecisionCommand(
                    current.id,
                    current.version,
                    current.decision_version,
                    1,
                    action,
                    DAY,
                ),
            )
            assert written.version == current.version + 1
            assert stream.next_date is None
            (current,) = await reconcile(session, "a", 1, DAY, (candidate,))
            if action == "dismiss":
                assert stream.next_date is None
            elif action == "restore":
                assert stream.next_date is not None
            else:
                assert stream.status == "canceled" and stream.next_date is None
        with pytest.raises(Conflict):
            await apply_decision(
                session,
                "a",
                DecisionCommand(current.id, current.version - 1, 6, 1, "edit", DAY),
            )
        await session.commit()

    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(Decision)) == 6
        other = await session.scalar(select(State).where(State.owner_id == "b"))
        assert other.decision_version == 0


async def test_future_decision_does_not_hide_prior_effective_disposition(sample):
    candidate = await seed_track(sample)
    (first,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    sample.add_all(
        [
            Decision(
                owner_id="a",
                version=1,
                stream_id=first.id,
                action="dismiss",
                effective_date=DAY,
                dismissed=True,
            ),
            Decision(
                owner_id="a",
                version=2,
                stream_id=first.id,
                action="restore",
                effective_date=date(2026, 4, 1),
            ),
        ]
    )
    state = await sample.scalar(select(State).where(State.owner_id == "a"))
    state.decision_version = 2
    await sample.flush()
    (projected,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    assert projected.id == first.id
    stream = await sample.get(Stream, ("a", first.id))
    assert stream.next_date is None


async def test_active_overdue_detector_slot_is_never_saved_as_future(sample):
    candidate = await seed_track(sample)
    bank = await sample.get(BankConnection, "bank-a")
    bank.last_successful_sync_at = datetime(2026, 4, 7, tzinfo=UTC)
    as_of = date(2026, 4, 6)
    overdue = replace(candidate, next_date=date(2026, 4, 5))
    (projected,) = await reconcile(sample, "a", 1, as_of, (overdue,))
    assert projected.status == "active"
    stream = await sample.get(Stream, ("a", projected.id))
    assert stream.next_date is None


async def test_cross_currency_override_and_duplicate_projection_are_withheld(sample):
    candidate = await seed_track(sample)
    (first,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    duplicate = replace(candidate, duplicate_keys=("other-track",))
    (withheld,) = await reconcile(sample, "a", 1, DAY, (duplicate,))
    stream = await sample.get(Stream, ("a", first.id))
    assert withheld.id == first.id and stream.next_date is None
    sample.add(
        Decision(
            owner_id="a",
            version=1,
            stream_id=first.id,
            action="edit",
            effective_date=DAY,
            expected_cents=1500,
            expected_currency="EUR",
        )
    )
    state = await sample.scalar(select(State).where(State.owner_id == "a"))
    state.decision_version = 1
    await sample.flush()
    (conflicted,) = await reconcile(sample, "a", 1, DAY, (candidate,))
    stream = await sample.get(Stream, ("a", first.id))
    assert conflicted.id == first.id
    assert stream.expected_cents is None and stream.next_date is None
    assert "currency_conflict" in {item["code"] for item in stream.reasons}
