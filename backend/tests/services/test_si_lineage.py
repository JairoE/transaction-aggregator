"""Identity follows owner evidence, not a normalized name hash."""

from datetime import date

import pytest

from app.reporting.domain import Confidence, Frequency, Money, StreamKind
from app.subscriptions.detection import Prediction
from app.subscriptions.lineage import Prior, match_streams, validate_lineage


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
    )
    new = prediction("same", ("new",))
    assert (
        match_streams(
            (new,),
            (old,),
            first_posted={"same": date(2026, 4, 5)},
            first_card={"same": "card-b"},
        )[0].stream_id
        == "stable"
    )
    for day, card in (
        (date(2026, 3, 5), "card-b"),
        (date(2026, 4, 5), "card-a"),
        (date(2026, 7, 5), "card-b"),
    ):
        assert (
            match_streams(
                (new,), (old,), first_posted={"same": day}, first_card={"same": card}
            )[0].stream_id
            is None
        )
