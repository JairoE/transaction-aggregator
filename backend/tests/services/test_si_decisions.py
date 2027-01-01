"""Manual disposition cannot silently change money or classification."""

from dataclasses import replace
from datetime import date

import pytest

from app.reporting.domain import (
    Confidence,
    Frequency,
    Lifecycle,
    Money,
    Reason,
    StreamKind,
)
from app.subscriptions.decisions import DecisionCommand, DecisionSettings, next_settings
from app.subscriptions.detection import Prediction
from app.subscriptions.reconcile import Link, resolve


DAY = date(2026, 3, 10)


def prediction(kind=StreamKind.SUBSCRIPTION, *, expected=Money("USD", 1200)):
    return Prediction(
        "key",
        ("a", "b", "c"),
        kind,
        Frequency.MONTHLY,
        date(2026, 1, 5),
        Confidence.PROBABLE,
        expected,
        date(2026, 4, 5),
        (),
        (),
        "1",
        "1",
    )


def command(action, *, decision_version=0, **options):
    return DecisionCommand("stream", 1, decision_version, 1, action, DAY, **options)


def test_confirmation_requires_projectable_evidence_and_never_promotes_payment():
    original = DecisionSettings("stream")
    confirmed = next_settings(original, command("confirm"), prediction())
    assert confirmed.confirmed
    assert confirmed.confirmed_anchor == date(2026, 1, 5)
    with pytest.raises(ValueError, match="cadence"):
        next_settings(original, command("confirm"), prediction(expected=None))
    with pytest.raises(ValueError, match="non-spend"):
        next_settings(original, command("confirm"), prediction(StreamKind.CARD_PAYMENT))


def test_rename_and_amount_override_do_not_confirm_or_change_posted_evidence():
    original = DecisionSettings("stream")
    renamed = next_settings(
        original,
        command("edit", name="  Personal name  ", expected=Money("USD", 1800)),
        prediction(),
    )
    assert renamed.name == "Personal name"
    assert renamed.expected == Money("USD", 1800)
    assert not renamed.confirmed
    assert renamed.version == 1
    with pytest.raises(ValueError, match="currency"):
        next_settings(
            original, command("edit", expected=Money("CAD", 1800)), prediction()
        )


def test_confirmation_rejects_override_saved_without_evidence_in_other_currency():
    current = next_settings(
        DecisionSettings("stream"),
        command("edit", expected=Money("EUR", 1800)),
        None,
    )
    with pytest.raises(ValueError, match="currency"):
        next_settings(
            current,
            command("confirm", decision_version=current.version),
            prediction(),
        )
    matching = next_settings(
        DecisionSettings("stream"),
        command("edit", expected=Money("USD", 1800)),
        None,
    )
    accepted = next_settings(
        matching,
        command("confirm", decision_version=matching.version),
        prediction(),
    )
    assert accepted.confirmed
    assert accepted.confirmed_currency == "USD"


def test_confirmation_cannot_borrow_manual_amount_without_detected_currency():
    unknown_amount = prediction(StreamKind.BILL, expected=None)
    edited = next_settings(
        DecisionSettings("stream"),
        command("edit", expected=Money("USD", 1800)),
        None,
    )
    with pytest.raises(ValueError, match="currency"):
        next_settings(
            edited,
            command("confirm", decision_version=edited.version),
            unknown_amount,
        )


def test_cadence_edit_requires_fresh_confirmation_without_losing_classification():
    p = prediction(StreamKind.BILL)
    confirmed = next_settings(DecisionSettings("stream"), command("confirm"), p)
    renamed = next_settings(
        confirmed,
        command("edit", decision_version=confirmed.version, name="My bill"),
        p,
    )
    unchanged = next_settings(
        renamed,
        command("edit", decision_version=renamed.version, frequency=Frequency.MONTHLY),
        p,
    )
    assert renamed.confirmed and not renamed.cadence_confirmation_pending
    assert unchanged.confirmed and not unchanged.cadence_confirmation_pending

    changed = next_settings(
        unchanged,
        command("edit", decision_version=unchanged.version, frequency=Frequency.WEEKLY),
        p,
    )
    assert changed.confirmed and changed.cadence_confirmation_pending
    still_pending = next_settings(
        changed,
        command("edit", decision_version=changed.version, name="Updated bill"),
        p,
    )
    assert still_pending.confirmed and still_pending.cadence_confirmation_pending
    reconfirmed = next_settings(
        still_pending,
        command("confirm", decision_version=still_pending.version),
        p,
    )
    assert reconfirmed.confirmed and not reconfirmed.cadence_confirmation_pending


def test_unconfirmed_cadence_edit_waits_for_its_own_confirmation():
    p = prediction()
    original = DecisionSettings("stream")
    renamed = next_settings(original, command("edit", name="My service"), p)
    same_cadence = next_settings(
        renamed,
        command("edit", decision_version=renamed.version, frequency=Frequency.MONTHLY),
        p,
    )
    assert not renamed.cadence_confirmation_pending
    assert not same_cadence.cadence_confirmation_pending

    edited = next_settings(
        same_cadence,
        command(
            "edit", decision_version=same_cadence.version, frequency=Frequency.WEEKLY
        ),
        p,
    )
    assert not edited.confirmed
    assert edited.cadence_confirmation_pending
    amount = next_settings(
        edited,
        command("edit", decision_version=edited.version, expected=Money("USD", 1300)),
        p,
    )
    assert amount.cadence_confirmation_pending
    confirmed = next_settings(
        amount,
        command("confirm", decision_version=amount.version),
        p,
    )
    assert confirmed.confirmed and not confirmed.cadence_confirmation_pending


def test_dismiss_restore_and_cancel_preserve_previous_corrections():
    original = DecisionSettings(
        "stream", name="Manual", expected=Money("USD", 1800), confirmed=True
    )
    dismissed = next_settings(original, command("dismiss"), prediction())
    assert dismissed.dismissed and dismissed.name == "Manual"
    restored = next_settings(
        dismissed, command("restore", decision_version=dismissed.version), prediction()
    )
    assert not restored.dismissed and restored.confirmed
    canceled = next_settings(
        restored, command("cancel", decision_version=restored.version), prediction()
    )
    assert canceled.canceled_on == DAY and canceled.expected == Money("USD", 1800)
    assert (
        next_settings(
            canceled,
            command("restore", decision_version=canceled.version),
            prediction(),
        ).canceled_on
        is None
    )


def test_owner_decision_fence_cannot_precede_stream_version():
    current = DecisionSettings("stream", version=4)
    with pytest.raises(ValueError, match="stale decision version"):
        next_settings(current, command("dismiss", decision_version=3), prediction())
    changed = next_settings(
        current, command("dismiss", decision_version=6), prediction()
    )
    assert changed.version == 7 and changed.dismissed


def test_command_rejects_unknown_action_and_negative_owner_fence():
    with pytest.raises(ValueError, match="unknown decision action"):
        command("activate")
    with pytest.raises(ValueError, match="invalid decision fence"):
        command("dismiss", decision_version=-1)


def test_edit_rejects_zero_estimate_and_empty_display_name():
    current = DecisionSettings("stream")
    with pytest.raises(ValueError, match="expected amount must be positive"):
        next_settings(current, command("edit", expected=Money("USD", 0)), prediction())
    with pytest.raises(ValueError, match="invalid display name"):
        next_settings(current, command("edit", name="   "), prediction())


def test_historical_resolution_preserves_evidence_and_excludes_conflicts():
    p = prediction()
    link = Link("stream", p.key, p.evidence_ids, date(2026, 3, 5), DAY)
    assert not resolve((p,), (), (link,), DAY)[0].included
    confirmed = next_settings(DecisionSettings("stream"), command("confirm"), p)
    accepted = resolve((p,), (confirmed,), (link,), DAY)[0]
    assert accepted.included and accepted.historically_recognized
    assert accepted.expected == Money("USD", 1200)
    canceled = DecisionSettings("stream", 2, DAY, confirmed=True, canceled_on=DAY)
    closed = resolve((p,), (confirmed, canceled), (link,), DAY)[0]
    assert closed.lifecycle is Lifecycle.CANCELED
    assert not closed.included and closed.historically_recognized
    assert closed.evidence_ids == p.evidence_ids
    future = DecisionSettings("stream", 3, date(2026, 4, 1), dismissed=True)
    assert resolve((p,), (confirmed, future), (link,), DAY)[0].included
    disputed = replace(p, reasons=(Reason("possible_duplicate"),))
    assert not resolve((disputed,), (confirmed,), (link,), DAY)[0].included
    payment = prediction(StreamKind.CARD_PAYMENT)
    assert not resolve((payment,), (confirmed,), (link,), DAY)[0].included
    changed = DecisionSettings(
        "stream",
        2,
        DAY,
        frequency=Frequency.SEMIANNUAL,
        expected=Money("USD", 1800),
        confirmed=True,
        confirmed_frequency=Frequency.SEMIANNUAL,
        confirmed_currency="USD",
        confirmed_anchor=date(2026, 1, 5),
    )
    revised = resolve((p,), (changed,), (link,), DAY)[0]
    assert revised.included and revised.next_date == date(2026, 7, 5)
    assert revised.expected == Money("USD", 1800)
