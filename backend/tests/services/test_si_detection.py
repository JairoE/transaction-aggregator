"""Classification remains conservative around money, identity and ambiguous slots."""

from dataclasses import replace
from datetime import date, timedelta

import pytest

from app.reporting.domain import (
    Confidence,
    CurrencySource,
    Frequency,
    Reason,
    StreamKind,
)
from app.subscriptions.detection import DetectionConfig, detect
from app.subscriptions.grouping import Candidate, Grouping, group
from tests.services.test_si_cadence import posting


def predict(rows, as_of, *, disputes=()):
    source = group(rows, as_of)
    if disputes:
        source = replace(source, disputed_ids=tuple(sorted(disputes)))
    return detect(source, as_of, DetectionConfig())


def codes(result):
    return {reason.code for reason in result.reasons}


def test_month_end_subscription_uses_original_anchor_and_latest_amount():
    rows = [
        posting(str(i), date(2024, month, day), 1200)
        for i, month, day in ((1, 1, 31), (2, 2, 29), (3, 3, 31))
    ]
    (result,) = predict(rows, date(2024, 4, 3))
    assert result.kind is StreamKind.SUBSCRIPTION
    assert result.confidence is Confidence.HIGH
    assert result.frequency is Frequency.MONTHLY
    assert result.anchor.day == 31
    assert result.next_date == date(2024, 4, 30)
    assert result.expected.cents == 1200
    assert result.evidence_ids == ("1", "2", "3")
    assert result.algorithm_version and result.config_version


def test_two_annual_observations_are_probable_and_one_is_possible():
    pair = [posting("a", date(2024, 2, 29)), posting("b", date(2025, 2, 28))]
    (two,) = predict(pair, date(2025, 3, 1))
    assert two.frequency is Frequency.ANNUAL
    assert two.confidence is Confidence.PROBABLE
    (single,) = predict(pair[:1], date(2024, 3, 1))
    assert single.frequency is None and single.next_date is None
    assert single.confidence is Confidence.POSSIBLE


def test_regular_groceries_with_extra_visits_are_habitual():
    rows = [
        posting(str(i), date(2026, 1, 1) + timedelta(days=i * 7), category="Groceries")
        for i in range(4)
    ]
    rows.append(posting("extra", date(2026, 1, 10), category="Groceries"))
    (result,) = predict(rows, date(2026, 1, 30))
    assert result.kind is StreamKind.HABITUAL
    assert result.confidence is not Confidence.HIGH
    assert "unmatched_purchase" in codes(result)


@pytest.mark.parametrize(
    ("category", "expected"),
    [
        ("Bar", StreamKind.HABITUAL),
        ("Bars & Nightlife", StreamKind.HABITUAL),
        ("Barclays", StreamKind.UNCLASSIFIED),
    ],
)
def test_bar_category_is_word_bounded_habitual_signal(category, expected):
    rows = [
        posting(str(i), date(2026, 1, 1) + timedelta(days=i * 7), category=category)
        for i in range(4)
    ]
    rows.append(posting("extra", date(2026, 1, 10), category=category))

    (result,) = predict(rows, date(2026, 1, 30))
    assert result.kind is expected
    assert ("habitual_category" in codes(result)) is (expected is StreamKind.HABITUAL)


def test_known_bill_and_finite_installment_are_not_subscriptions():
    monthly = [date(2026, m, 5) for m in (1, 2, 3)]
    bills = [
        posting(str(i), day, category="Bills and Utilities")
        for i, day in enumerate(monthly)
    ]
    loans = [
        posting(str(i), day, category="Loan Payments") for i, day in enumerate(monthly)
    ]
    loans = [
        replace(row, descriptor=f"Installment {i + 1} of 6")
        for i, row in enumerate(loans)
    ]
    bill = predict(bills, date(2026, 3, 10))[0]
    assert bill.kind is StreamKind.BILL and "bill_category" in codes(bill)
    loan = predict(loans, date(2026, 3, 10))[0]
    assert loan.kind is StreamKind.INSTALLMENT and "finite_payment_count" in codes(loan)
    generic_loans = [replace(row, descriptor="Studio") for row in loans]
    generic = predict(generic_loans, date(2026, 3, 10))[0]
    assert generic.kind is StreamKind.INSTALLMENT and "loan_category" in codes(generic)


def test_slash_installment_count_is_not_promoted_to_subscription():
    rows = [
        replace(
            posting(str(month), date(2026, month, 5)),
            descriptor=f"Installment {month}/12",
        )
        for month in (1, 2, 3)
    ]
    (result,) = predict(rows, date(2026, 3, 10))
    assert result.kind is StreamKind.INSTALLMENT
    assert "finite_payment_count" in codes(result)
    assert result.expected is not None and result.expected.cents == 1200


def test_payment_and_transfer_candidates_do_not_project_spend():
    rows = [
        posting(str(i), date(2026, m, 5), category="Card Payment", amount=1200)
        for i, m in enumerate((1, 2, 3))
    ]
    (result,) = predict(rows, date(2026, 3, 10))
    assert result.kind is StreamKind.CARD_PAYMENT
    assert result.expected is None and result.next_date is None
    transfers = [replace(row, category="Transfer") for row in rows]
    assert predict(transfers, date(2026, 3, 10))[0].kind is StreamKind.TRANSFER


def test_disputed_same_slot_charges_keep_review_evidence_without_projection():
    rows = [posting(f"A{m}", date(2026, m, 5), card="A") for m in (1, 2, 3)]
    rows += [posting(f"B{m}", date(2026, m, 5), card="B") for m in (1, 2, 3)]
    output = predict(rows, date(2026, 3, 10))
    assert len(output) == 2
    assert all(item.confidence is Confidence.POSSIBLE for item in output)
    assert all(item.expected is None and item.next_date is None for item in output)
    assert all("possible_duplicate" in codes(item) for item in output)


def test_unique_card_migration_keeps_one_stream_and_reports_change():
    rows = [
        posting(str(month), date(2026, month, 5), card="A" if month < 3 else "B")
        for month in (1, 2, 3, 4)
    ]
    (result,) = predict(rows, date(2026, 4, 10))
    assert result.confidence is Confidence.HIGH
    assert result.frequency is Frequency.MONTHLY
    assert result.next_date == date(2026, 5, 5)
    assert "possible_card_change" in codes(result)


def test_provisional_price_step_lowers_confidence_and_uses_latest_price():
    rows = [
        posting(str(m), date(2026, m, 5), 1200 if m < 4 else 1600) for m in (1, 2, 3, 4)
    ]
    (result,) = predict(rows, date(2026, 4, 10))
    assert result.expected.cents == 1600
    assert result.confidence is Confidence.PROBABLE
    assert "price_step_provisional" in codes(result)
    rows.append(posting("5", date(2026, 5, 5), 1600))
    (sustained,) = predict(rows, date(2026, 5, 10))
    assert sustained.confidence is Confidence.HIGH
    assert "price_step_sustained" in codes(sustained)


def test_uncertain_currency_and_future_observations_never_create_projection():
    rows = [
        replace(
            posting(str(m), date(2026, m, 5)),
            currency_source=CurrencySource.LEGACY_UNKNOWN,
        )
        for m in (1, 2, 3)
    ]
    (legacy,) = predict(rows, date(2026, 3, 10))
    assert legacy.expected is None and legacy.next_date is None
    assert legacy.confidence is Confidence.POSSIBLE
    source = Grouping(
        (
            Candidate(
                "hint",
                (
                    posting("early", date(2026, 1, 5)),
                    posting("future", date(2026, 4, 5)),
                ),
                (Reason("observations"),),
            ),
        ),
        (),
        (),
        (),
        date(2026, 2, 1),
    )
    (cutoff,) = detect(source, date(2026, 2, 1), DetectionConfig())
    assert cutoff.evidence_ids == ("early",)
    assert cutoff.frequency is None


def test_null_legacy_versions_keep_cadence_identity_without_money():
    rows = [
        replace(
            posting(str(month), date(2026, month, 5)),
            currency=None,
            currency_source=CurrencySource.LEGACY_UNKNOWN,
        )
        for month in (1, 2, 3)
    ]
    (candidate,) = predict(rows, date(2026, 3, 10))
    assert candidate.evidence_ids == ("1", "2", "3")
    assert candidate.frequency is Frequency.MONTHLY
    assert candidate.anchor == date(2026, 1, 5)
    assert candidate.confidence is Confidence.POSSIBLE
    assert candidate.expected is None and candidate.next_date is None
    assert {"legacy_unknown", "uncertain_currency"} <= codes(candidate)

    # A generic missing code is never promoted into this review bucket.
    missing = [replace(row, currency_source=CurrencySource.MISSING) for row in rows]
    assert predict(missing, date(2026, 3, 10)) == ()


def test_duplicate_null_legacy_slots_stay_out_of_money():
    rows = [
        replace(
            posting(f"{card}{month}", date(2026, month, 5), card=card),
            currency=None,
            currency_source=CurrencySource.LEGACY_UNKNOWN,
        )
        for card in ("A", "B")
        for month in (1, 2, 3)
    ]
    predictions = predict(rows, date(2026, 3, 10))
    assert len(predictions) == 2
    assert all("possible_duplicate" in codes(item) for item in predictions)
    assert all(item.expected is None and item.next_date is None for item in predictions)


def test_manual_grouping_cannot_promote_a_credit_to_a_purchase():
    credit = posting("credit", date(2026, 1, 5), -1200)
    source = Grouping((Candidate("hint", (credit,), ()),), (), (), (), date(2026, 2, 1))
    assert detect(source, date(2026, 2, 1), DetectionConfig()) == ()


def test_input_order_cannot_change_detection_or_expose_raw_descriptors():
    rows = [
        replace(
            posting(str(m), date(2026, m, 5)), descriptor="SENSITIVE RAW DESCRIPTOR"
        )
        for m in (1, 2, 3)
    ]
    left = predict(rows, date(2026, 3, 10))
    right = predict(list(reversed(rows)), date(2026, 3, 10))
    assert left == right
    assert "SENSITIVE RAW DESCRIPTOR" not in repr(left[0].reasons)


def test_introductory_price_is_explained_and_not_high():
    rows = [
        posting(str(month), date(2026, month, 5), 600 if month == 1 else 1200)
        for month in (1, 2, 3)
    ]
    (result,) = predict(rows, date(2026, 3, 10))
    assert result.confidence is Confidence.PROBABLE
    assert result.expected.cents == 1200
    assert "introductory_price_possible" in codes(result)
    assert any(
        reason.code == "price_change" and dict(reason.facts)["delta_cents"] == 600
        for reason in result.reasons
    )


def test_two_charges_at_lower_new_price_are_a_sustained_decrease():
    rows = [
        posting(str(month), date(2026, month, 5), amount)
        for month, amount in zip((1, 2, 3), (1600, 1200, 1200), strict=True)
    ]
    (result,) = predict(rows, date(2026, 3, 10))
    assert result.kind is StreamKind.SUBSCRIPTION
    assert result.confidence is Confidence.HIGH
    assert result.expected.cents == 1200
    assert "price_step_sustained" in codes(result)
    assert "introductory_price_possible" not in codes(result)
    assert any(
        reason.code == "price_change" and dict(reason.facts)["delta_cents"] == -400
        for reason in result.reasons
    )


def test_single_out_of_band_price_step_is_provisional():
    rows = [posting("a", date(2026, 1, 5), 1200), posting("b", date(2026, 2, 5), 1600)]
    (result,) = predict(rows, date(2026, 2, 10))
    assert result.kind is StreamKind.SUBSCRIPTION
    assert result.confidence is Confidence.PROBABLE
    assert "price_step_provisional" in codes(result)
    assert "introductory_price_possible" not in codes(result)


def test_future_grouping_cannot_restate_past_classification():
    old = [
        replace(posting(str(month), date(2026, month, 5)), merchant_id=None)
        for month in (1, 2, 3)
    ]
    future = [
        replace(
            posting(str(month), date(2026, month, 5)),
            merchant_id=f"entity-{month}",
        )
        for month in (4, 5)
    ]
    cutoff = date(2026, 3, 10)
    (past,) = detect(group(old, cutoff), cutoff, DetectionConfig())
    assert past.confidence is Confidence.HIGH and past.expected is not None
    with pytest.raises(ValueError, match="grouping cutoff"):
        detect(group([*old, *future], date(2026, 5, 10)), cutoff, DetectionConfig())


def test_equal_quality_anchor_tie_is_explained_without_demoting_confidence():
    rows = [
        posting(str(month), date(2026, month, 5 if month % 2 else 6))
        for month in (1, 2, 3, 4)
    ]
    (result,) = predict(rows, date(2026, 4, 10))
    assert result.frequency is Frequency.MONTHLY
    assert result.anchor == date(2026, 1, 5)
    assert result.next_date == date(2026, 5, 5)
    assert result.confidence is Confidence.HIGH
    assert "anchor_tie" in codes(result)
    assert "timing_tie" not in codes(result)
    assert result.algorithm_version == "3"
    assert predict(list(reversed(rows)), date(2026, 4, 10)) == (result,)


def test_single_isolated_price_step_can_remain_high():
    rows = [
        posting(str(month), date(2026, month, 5), 1600 if month == 2 else 1200)
        for month in (1, 2, 3)
    ]
    (result,) = predict(rows, date(2026, 3, 10))
    assert result.confidence is Confidence.HIGH
    assert result.expected.cents == 1200
    assert "isolated_price_step" in codes(result)


def test_unresolved_concurrent_tracks_have_no_estimate():
    rows = tuple(posting(str(month), date(2026, month, 5)) for month in (1, 2, 3))
    source = Grouping(
        (Candidate("hint", rows, (Reason("concurrent_phases"),)),),
        (),
        (),
        (),
        date(2026, 3, 10),
    )
    (result,) = detect(source, date(2026, 3, 10), DetectionConfig())
    assert result.confidence is Confidence.POSSIBLE
    assert result.expected is None and result.next_date is None
