"""Identity follows owner evidence, not a normalized name hash."""

from dataclasses import replace
from datetime import date

import pytest

from app.reporting.domain import Confidence, Frequency, Money, StreamKind
from app.subscriptions.detection import DetectionConfig, Prediction, detect
from app.subscriptions.grouping import group
from app.subscriptions.lineage import Prior, match_streams, validate_lineage
from app.subscriptions.merchant import identify
from tests.services.test_si_cadence import posting


def prediction(key, ids, *, kind=StreamKind.SUBSCRIPTION):
    return Prediction(
        key,
        tuple(ids),
        kind,
        Frequency.MONTHLY,
        date(2026, 1, 5),
        Confidence.HIGH,
        Money("USD", 1200),
        date(2026, 4, 5),
        (),
        (),
        "1",
        "1",
    )


def prior(stream_id, ids, *, key="same"):
    return Prior(
        stream_id,
        key,
        frozenset(ids),
        StreamKind.SUBSCRIPTION,
        Frequency.MONTHLY,
        Money("USD", 1200),
    )


def test_unique_overlap_keeps_id_across_rename_and_classification_change():
    (matched,) = match_streams(
        (prediction("new-name", ("old", "new"), kind=StreamKind.BILL),),
        (prior("stable", ("old",)),),
    )
    assert matched.stream_id == "stable"
    assert not matched.conflicts


def test_ambiguous_split_or_merge_does_not_inherit_a_decision():
    split = match_streams(
        (prediction("left", ("a",)), prediction("right", ("b",))),
        (prior("original", ("a", "b")),),
    )
    assert all(
        item.stream_id is None and item.conflicts == ("original",) for item in split
    )
    merged = match_streams(
        (prediction("combined", ("a", "b")),),
        (prior("one", ("a",)), prior("two", ("b",))),
    )
    assert merged[0].stream_id is None
    assert merged[0].conflicts == ("one", "two")


def test_explicit_predecessor_can_bridge_changed_provider_id_but_key_cannot():
    candidate = prediction("same", ("replacement",))
    old = prior("stable", ("removed",))
    assert match_streams((candidate,), (old,))[0].stream_id is None
    assert (
        match_streams((candidate,), (old,), predecessors={"replacement": "removed"})[
            0
        ].stream_id
        == "stable"
    )


def test_proven_replacement_keeps_identity_and_flags_corrected_money():
    old = prior("stable", ("removed",))
    candidate = prediction("new", ("replacement",))
    for changed in (
        replace(candidate, expected=Money("USD", 2000)),
        replace(candidate, expected=Money("CAD", 1200)),
        replace(candidate, kind=StreamKind.BILL),
    ):
        (matched,) = match_streams(
            (changed,),
            (old,),
            predecessors={"replacement": "removed"},
        )
        assert matched.stream_id == "stable"
        assert matched.conflicts == ("stable",)


def test_real_settled_price_step_keeps_identity_without_lineage_conflict():
    old_rows = [posting(f"old{month}", date(2026, month, 5)) for month in (1, 2, 3)]
    all_rows = [
        *old_rows,
        posting("new4", date(2026, 4, 5), amount=1600),
        posting("new5", date(2026, 5, 5), amount=1600),
    ]
    (old_prediction,) = detect(
        group(old_rows, date(2026, 3, 10)), date(2026, 3, 10), DetectionConfig()
    )
    (new_prediction,) = detect(
        group(all_rows, date(2026, 5, 10)), date(2026, 5, 10), DetectionConfig()
    )
    assert old_prediction.confidence is Confidence.HIGH
    assert old_prediction.expected == Money("USD", 1200)
    assert new_prediction.confidence is Confidence.HIGH
    assert new_prediction.expected == Money("USD", 1600)
    assert any(
        reason.code == "price_step_sustained" for reason in new_prediction.reasons
    )
    (matched,) = match_streams(
        (new_prediction,),
        (
            Prior(
                "stable",
                old_prediction.key,
                frozenset(old_prediction.evidence_ids),
                old_prediction.kind,
                old_prediction.frequency,
                old_prediction.expected,
            ),
        ),
    )
    assert matched.stream_id == "stable"
    assert matched.conflicts == ()


def test_real_corrected_price_without_retained_sources_needs_review():
    old_rows = [posting(f"old{month}", date(2026, month, 5)) for month in (1, 2, 3)]
    corrected_rows = [
        posting(f"new{month}", date(2026, month, 5), amount=2000) for month in (1, 2, 3)
    ]
    (old_prediction,) = detect(
        group(old_rows, date(2026, 3, 10)), date(2026, 3, 10), DetectionConfig()
    )
    (corrected_prediction,) = detect(
        group(corrected_rows, date(2026, 3, 10)), date(2026, 3, 10), DetectionConfig()
    )
    (matched,) = match_streams(
        (corrected_prediction,),
        (
            Prior(
                "stable",
                old_prediction.key,
                frozenset(old_prediction.evidence_ids),
                old_prediction.kind,
                old_prediction.frequency,
                old_prediction.expected,
            ),
        ),
        predecessors={f"new{month}": f"old{month}" for month in (1, 2, 3)},
    )
    assert corrected_prediction.confidence is Confidence.HIGH
    assert corrected_prediction.expected == Money("USD", 2000)
    assert matched.stream_id == "stable"
    assert matched.conflicts == ("stable",)


def test_real_retained_source_price_correction_needs_review():
    old_rows = [posting(f"id{month}", date(2026, month, 5)) for month in (1, 2, 3)]
    corrected_rows = [replace(row, amount_cents=2000) for row in old_rows]
    (old_prediction,) = detect(
        group(old_rows, date(2026, 3, 10)), date(2026, 3, 10), DetectionConfig()
    )
    (corrected_prediction,) = detect(
        group(corrected_rows, date(2026, 3, 10)), date(2026, 3, 10), DetectionConfig()
    )
    (matched,) = match_streams(
        (corrected_prediction,),
        (
            Prior(
                "stable",
                old_prediction.key,
                frozenset(old_prediction.evidence_ids),
                old_prediction.kind,
                old_prediction.frequency,
                old_prediction.expected,
            ),
        ),
    )
    assert corrected_prediction.expected == Money("USD", 2000)
    assert matched.stream_id == "stable"
    assert matched.conflicts == ("stable",)


def test_retained_source_flags_currency_cadence_and_merchant_contradictions():
    old = replace(prior("stable", ("same-source",)), merchant_key=("entity-a", "", ""))
    candidate = prediction("new", ("same-source",))
    variants = (
        replace(candidate, expected=Money("CAD", 1200)),
        replace(candidate, frequency=Frequency.ANNUAL),
    )
    for changed in variants:
        (matched,) = match_streams((changed,), (old,))
        assert matched.stream_id == "stable"
        assert matched.conflicts == ("stable",)
    (merchant_changed,) = match_streams(
        (candidate,), (old,), merchant_keys={"new": ("entity-b", "", "")}
    )
    assert merchant_changed.stream_id == "stable"
    assert merchant_changed.conflicts == ("stable",)


def test_partial_pin_does_not_hide_an_unresolved_merge():
    combined = prediction("combined", ("a", "b"))
    old = (prior("A", ("a",)), prior("B", ("b",)))
    (partial,) = match_streams((combined,), old, pins={"a": "A"})
    assert partial.stream_id is None
    assert partial.conflicts == ("A", "B")
    (explicit,) = match_streams((combined,), old, pins={"a": "A", "b": "A"})
    assert explicit.stream_id == "A"
    assert not explicit.conflicts


def test_pins_take_precedence_and_lineage_cycles_are_rejected():
    item = match_streams(
        (prediction("x", ("a",)),),
        (prior("manual", ("unrelated",)),),
        pins={"a": "manual"},
    )[0]
    assert item.stream_id == "manual"
    validate_lineage((("a", "b"), ("b", "c")), ("c", "d"))
    with pytest.raises(ValueError, match="cycle"):
        validate_lineage((("a", "b"), ("b", "c")), ("c", "a"))


def test_unique_cross_card_continuation_needs_slot_price_and_identity():
    identity = ("merchant", "", "")
    old = Prior(
        "stable",
        "same",
        frozenset(("old",)),
        StreamKind.SUBSCRIPTION,
        Frequency.MONTHLY,
        Money("USD", 1200),
        date(2026, 3, 5),
        date(2026, 1, 5),
        "card-a",
        identity,
    )
    new = prediction("new-key", ("new",))
    assert (
        match_streams(
            (new,),
            (old,),
            first_posted={new.key: date(2026, 4, 5)},
            first_card={new.key: "card-b"},
            merchant_keys={new.key: identity},
        )[0].stream_id
        == "stable"
    )
    assert (
        match_streams(
            (new,),
            (old,),
            first_posted={new.key: date(2026, 4, 5)},
            first_card={new.key: "card-b"},
        )[0].stream_id
        is None
    )
    for changed in (
        replace(new, expected=Money("USD", 2000)),
        replace(new, expected=Money("CAD", 1200)),
        replace(new, frequency=Frequency.ANNUAL),
    ):
        assert (
            match_streams(
                (changed,),
                (old,),
                first_posted={changed.key: date(2026, 4, 5)},
                first_card={changed.key: "card-b"},
                merchant_keys={changed.key: identity},
            )[0].stream_id
            is None
        )
    rival = replace(old, stream_id="other", evidence_ids=frozenset(("other-old",)))
    (ambiguous,) = match_streams(
        (new,),
        (old, rival),
        first_posted={new.key: date(2026, 4, 5)},
        first_card={new.key: "card-b"},
        merchant_keys={new.key: identity},
    )
    assert ambiguous.stream_id is None
    assert ambiguous.conflicts == ("other", "stable")
    assert (
        match_streams(
            (new,),
            (old,),
            first_posted={new.key: date(2026, 4, 5)},
            first_card={new.key: "card-b"},
            merchant_keys={new.key: ("other", "", "")},
        )[0].stream_id
        is None
    )
    for day, card in (
        (date(2026, 3, 5), "card-b"),
        (date(2026, 4, 5), "card-a"),
        (date(2026, 7, 5), "card-b"),
    ):
        assert (
            match_streams(
                (new,),
                (old,),
                first_posted={new.key: day},
                first_card={new.key: card},
                merchant_keys={new.key: identity},
            )[0].stream_id
            is None
        )


def test_annual_card_continuation_at_calendar_limit_uses_bounded_drift():
    identity = ("merchant", "", "")
    old = Prior(
        "stable",
        "old",
        frozenset(("old-source",)),
        StreamKind.SUBSCRIPTION,
        Frequency.ANNUAL,
        Money("USD", 1200),
        date(9998, 12, 31),
        date(9996, 12, 31),
        "old-card",
        identity,
    )
    new = replace(
        prediction("new", ("new-source",)),
        frequency=Frequency.ANNUAL,
        anchor=date.max,
        next_date=None,
    )

    def matched(day):
        return match_streams(
            (new,),
            (old,),
            first_posted={"new": day},
            first_card={"new": "new-card"},
            merchant_keys={"new": identity},
        )[0]

    assert matched(date.max).stream_id == "stable"
    assert matched(date(9999, 12, 24)).stream_id == "stable"
    assert matched(date(9999, 12, 23)).stream_id is None


def test_real_grouping_keys_do_not_block_unique_card_continuation():
    old_rows = [
        posting(f"old{month}", date(2026, month, 5), card="card-a")
        for month in (1, 2, 3)
    ]
    new_rows = [
        posting(f"new{month}", date(2026, month, 5), card="card-b")
        for month in (4, 5, 6)
    ]
    old_prediction = detect(
        group(old_rows, date(2026, 3, 10)), date(2026, 3, 10), DetectionConfig()
    )[0]
    new_prediction = detect(
        group(new_rows, date(2026, 6, 10)), date(2026, 6, 10), DetectionConfig()
    )[0]
    assert old_prediction.key != new_prediction.key
    old_merchant = identify(old_rows[0])
    new_merchant = identify(new_rows[0])
    assert old_merchant is not None and new_merchant is not None
    prior_stream = Prior(
        "stable",
        old_prediction.key,
        frozenset(old_prediction.evidence_ids),
        old_prediction.kind,
        old_prediction.frequency,
        old_prediction.expected,
        date(2026, 3, 5),
        old_prediction.anchor,
        "card-a",
        old_merchant.key,
    )
    (matched,) = match_streams(
        (new_prediction,),
        (prior_stream,),
        first_posted={new_prediction.key: date(2026, 4, 5)},
        first_card={new_prediction.key: "card-b"},
        merchant_keys={new_prediction.key: new_merchant.key},
    )
    assert matched.stream_id == "stable"
    assert matched.conflicts == ()
