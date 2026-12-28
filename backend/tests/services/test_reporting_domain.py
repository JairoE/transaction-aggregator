import json
from dataclasses import FrozenInstanceError, dataclass, replace
from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from app.reporting.domain import (
    SNAPSHOT_SCHEMA_VERSION,
    Change,
    Charge,
    ChargeRole,
    Clock,
    Confidence,
    CurrencySource,
    Evidence,
    Frequency,
    HistoryCharge,
    Item,
    Lifecycle,
    Money,
    Period,
    Reason,
    Renewal,
    Snapshot,
    SourceAction,
    SourceHealth,
    SourceState,
    StreamKind,
    SystemClock,
    Totals,
)
from app.reporting.money import MAX_SAFE_JSON_INTEGER

LEAP_DAY = date(2028, 2, 29)
MARCH_START = date(2028, 3, 1)
KNOWLEDGE_AT = datetime(2028, 3, 1, 2, 30, tzinfo=UTC)


def test_period_is_inclusive_at_start_and_exclusive_at_end_across_leap_day():
    period = Period(date(2028, 2, 1), MARCH_START)

    assert date(2028, 1, 31) not in period
    assert period.start in period
    assert LEAP_DAY in period
    assert MARCH_START not in period


@pytest.mark.parametrize(
    ("start", "end", "error"),
    [
        (LEAP_DAY, LEAP_DAY, ValueError),
        (MARCH_START, LEAP_DAY, ValueError),
        (KNOWLEDGE_AT, MARCH_START, TypeError),
        (LEAP_DAY, KNOWLEDGE_AT, TypeError),
    ],
)
def test_period_requires_ordered_civil_dates(start, end, error):
    with pytest.raises(error):
        Period(start, end)


def test_system_clock_returns_aware_utc():
    clock: Clock = SystemClock()
    before = datetime.now(UTC)
    instant = clock.now()

    assert before <= instant <= datetime.now(UTC)
    assert instant.tzinfo is UTC


@pytest.fixture
def evidence():
    return Evidence(
        id="source-1",
        card_id="card-1",
        institution_id="institution-1",
        posted_date=LEAP_DAY,
        amount_cents=-500,
        currency=None,
        currency_source=CurrencySource.MISSING,
        merchant_id=None,
        merchant=None,
        descriptor="Synthetic purchase reversal",
        category=None,
        predecessor_id="source-0",
        observed_at=datetime(2028, 2, 29, 21, 30, tzinfo=timezone(timedelta(hours=-5))),
    )


def test_evidence_separates_posted_date_from_inclusive_knowledge_instant(evidence):
    assert evidence.posted_date == LEAP_DAY
    assert evidence.observed_at == KNOWLEDGE_AT
    assert evidence.observed_at.tzinfo is UTC
    assert evidence.is_visible(as_of=LEAP_DAY, knowledge_at=KNOWLEDGE_AT)
    assert not evidence.is_visible(as_of=date(2028, 2, 28), knowledge_at=KNOWLEDGE_AT)
    assert not evidence.is_visible(
        as_of=LEAP_DAY, knowledge_at=KNOWLEDGE_AT - timedelta(microseconds=1)
    )
    assert not replace(evidence, posted_date=None).is_visible(
        as_of=LEAP_DAY, knowledge_at=KNOWLEDGE_AT
    )


@pytest.mark.parametrize(
    ("currency", "source"),
    [
        (None, "missing"),
        ("USD", "legacy_unknown"),
        ("JPY", "unsupported"),
        ("EUR", "explicit"),
        ("USD", "owner_confirmed"),
    ],
)
def test_evidence_preserves_currency_provenance_for_review(evidence, currency, source):
    row = replace(evidence, currency=currency, currency_source=source, amount_cents=0)
    assert row.currency == currency
    assert row.currency_source is CurrencySource(source)
    assert row.amount_cents == 0
    assert row.id == evidence.id


def test_evidence_rejects_invalid_dates_amounts_and_cutoffs(evidence):
    with pytest.raises(ValueError, match="timezone-aware"):
        replace(evidence, observed_at=KNOWLEDGE_AT.replace(tzinfo=None))
    with pytest.raises(ValueError, match="timezone-aware"):
        evidence.is_visible(LEAP_DAY, KNOWLEDGE_AT.replace(tzinfo=None))
    with pytest.raises(TypeError, match="civil date"):
        replace(evidence, posted_date=KNOWLEDGE_AT)
    with pytest.raises(TypeError, match="civil date"):
        evidence.is_visible(KNOWLEDGE_AT, KNOWLEDGE_AT)
    with pytest.raises(TypeError, match="integer"):
        replace(evidence, amount_cents=5.5)
    with pytest.raises(OverflowError):
        replace(evidence, amount_cents=MAX_SAFE_JSON_INTEGER + 1)


@pytest.fixture
def snapshot():
    purchase = Charge(date(2028, 2, 1), Money("USD", 1200))
    refund = HistoryCharge(LEAP_DAY, Money("USD", -500), ChargeRole.REFUND)
    item = Item(
        stream_id="stream-1",
        version=3,
        name="Synthetic Plan",
        merchant=None,
        institution="Sample Bank",
        mask="1234",
        kind=StreamKind.SUBSCRIPTION,
        frequency=Frequency.WEEKLY,
        confidence=Confidence.HIGH,
        decision="confirmed",
        lifecycle=Lifecycle.ACTIVE,
        included=True,
        last=purchase,
        previous=None,
        expected=Money("USD", 1200),
        next_date=MARCH_START,
        monthly=Money("USD", 5200),
        annual=Money("USD", 62400),
        reasons=(Reason("matched_slots", (("count", 3), ("drift_days", (0, 1, -2)))),),
        history=(refund,),
        duplicate_ids=(),
    )
    return Snapshot(
        schema_version=SNAPSHOT_SCHEMA_VERSION,
        algorithm_version="v1",
        config_version="v1",
        as_of=LEAP_DAY,
        knowledge_at=KNOWLEDGE_AT,
        generation=9,
        decision_version=2,
        period=Period(date(2028, 2, 1), MARCH_START),
        comparison=Period(date(2028, 1, 1), date(2028, 1, 30)),
        previous_report_id=None,
        active_count=1,
        confirmed_count=1,
        candidate_count=0,
        totals=(Totals("USD", -500, 0, -500, 5200, 62400, 2400), Totals("CAD")),
        renewals=(
            Renewal(item.stream_id, MARCH_START, item.expected),
            Renewal(item.stream_id, date(2028, 3, 8), item.expected),
        ),
        changes=(
            Change(
                "price_change",
                stream_id=item.stream_id,
                before=Money("USD", 1100),
                after=item.expected,
            ),
            Change("frequency_change", item.stream_id, before=Frequency.BIWEEKLY),
        ),
        items=(item,),
        sources=(
            SourceHealth(
                connection_id="connection-1",
                institution="Sample Bank",
                cache_as_of=datetime(
                    2028, 2, 29, 21, 0, tzinfo=timezone(timedelta(hours=-5))
                ),
                state=SourceState.STALE,
                action=SourceAction.SYNC,
                warnings=("short_history",),
                earliest_posted_date=date(2028, 1, 30),
                latest_posted_date=LEAP_DAY,
            ),
        ),
        warnings=("stale_source",),
        partial=True,
    )


def test_snapshot_serializes_frozen_values_to_detached_json_primitives(snapshot):
    payload = snapshot.to_json_dict()
    encoded = json.dumps(payload, allow_nan=False, sort_keys=True)
    assert json.loads(encoded) == payload
    assert payload["schema_version"] == 1
    assert payload["as_of"] == "2028-02-29"
    assert payload["knowledge_at"] == "2028-03-01T02:30:00Z"
    assert payload["previous_report_id"] is None
    assert payload["period"] == {
        "start": "2028-02-01",
        "end_exclusive": "2028-03-01",
    }
    assert payload["totals"][0]["actual_cents"] == -500
    assert payload["totals"][0]["prior_actual_cents"] == 0
    assert payload["totals"][1] == {
        "currency": "CAD",
        "actual_cents": None,
        "prior_actual_cents": None,
        "delta_cents": None,
        "monthly_cents": None,
        "annual_cents": None,
        "upcoming_cents": None,
    }
    assert payload["changes"] == [
        {
            "kind": "price_change",
            "stream_id": "stream-1",
            "related_id": None,
            "before": {"currency": "USD", "cents": 1100},
            "after": {"currency": "USD", "cents": 1200},
        },
        {
            "kind": "frequency_change",
            "stream_id": "stream-1",
            "related_id": None,
            "before": "biweekly",
            "after": None,
        },
    ]
    assert payload["items"][0]["frequency"] == "weekly"
    assert type(payload["items"][0]["frequency"]) is str
    assert payload["items"][0]["previous"] is None
    assert payload["items"][0]["reasons"] == [
        {"code": "matched_slots", "facts": {"count": 3, "drift_days": [0, 1, -2]}}
    ]
    assert payload["items"][0]["history"] == [
        {
            "date": "2028-02-29",
            "amount": {"currency": "USD", "cents": -500},
            "role": "refund",
            "institution": None,
            "card": None,
            "mask": None,
        }
    ]
    assert payload["items"][0]["duplicate_ids"] == []
    assert payload["sources"][0]["cache_as_of"] == "2028-03-01T02:00:00Z"
    assert payload["sources"][0]["warnings"] == ["short_history"]
    assert payload["sources"][0]["earliest_posted_date"] == "2028-01-30"
    assert payload["upcoming_count"] == snapshot.upcoming_count == 2

    payload["items"][0]["history"].clear()
    assert (
        json.dumps(snapshot.to_json_dict(), allow_nan=False, sort_keys=True) == encoded
    )
    with pytest.raises(FrozenInstanceError):
        snapshot.totals[0].actual_cents = 0
    with pytest.raises(FrozenInstanceError):
        snapshot.partial = False


@pytest.mark.parametrize("cents", [0, -500])
def test_item_expected_amount_must_be_positive(snapshot, cents):
    with pytest.raises(ValueError, match="positive"):
        replace(snapshot.items[0], expected=Money("USD", cents))


@pytest.mark.parametrize("field", ["monthly", "annual"])
def test_item_equivalent_amounts_must_be_nonnegative(snapshot, field):
    with pytest.raises(ValueError, match="nonnegative"):
        replace(snapshot.items[0], **{field: Money("USD", -1)})


@pytest.mark.parametrize(
    "amounts",
    [
        {"expected": Money("CAD", 1)},
        {"monthly": Money("CAD", 0)},
        {"expected": None, "annual": Money("CAD", 1)},
    ],
)
def test_item_forecasts_must_use_one_currency(snapshot, amounts):
    with pytest.raises(ValueError, match="same currency"):
        replace(snapshot.items[0], **amounts)


@pytest.mark.parametrize("cents", [0, -500])
def test_renewal_amount_must_be_positive(snapshot, cents):
    with pytest.raises(ValueError, match="positive"):
        replace(snapshot.renewals[0], amount=Money("USD", cents))


@pytest.mark.parametrize(
    ("record_name", "field"),
    [
        ("renewal", "date"),
        ("charge", "date"),
        ("history_charge", "date"),
        ("item", "next_date"),
        ("source", "earliest_posted_date"),
        ("source", "latest_posted_date"),
    ],
)
def test_snapshot_records_reject_instants_in_civil_date_fields(
    snapshot, record_name, field
):
    item = snapshot.items[0]
    records = {
        "renewal": snapshot.renewals[0],
        "charge": item.last,
        "history_charge": item.history[0],
        "item": item,
        "source": snapshot.sources[0],
    }
    with pytest.raises(TypeError, match="civil date"):
        replace(records[record_name], **{field: KNOWLEDGE_AT})


def test_snapshot_projects_charge_summaries_from_history_charges(snapshot):
    item = snapshot.items[0]
    purchase = HistoryCharge(
        date(2028, 2, 1),
        Money("USD", 1200),
        ChargeRole.PURCHASE,
        institution="Sample Bank",
        card="Sample Card",
        mask="1234",
    )
    item = replace(item, last=purchase, previous=purchase, history=(purchase,))
    payload = replace(snapshot, items=(item,)).to_json_dict()["items"][0]
    summary = {"date": "2028-02-01", "amount": {"currency": "USD", "cents": 1200}}

    assert payload["last"] == payload["previous"] == summary
    assert payload["history"] == [
        {
            **summary,
            "role": "purchase",
            "institution": "Sample Bank",
            "card": "Sample Card",
            "mask": "1234",
        }
    ]


@pytest.mark.parametrize(
    ("role", "cents", "message"),
    [
        (ChargeRole.PURCHASE, -1, "positive"),
        (ChargeRole.PURCHASE, 0, "positive"),
        (ChargeRole.REFUND, 1, "negative"),
        (ChargeRole.REFUND, 0, "negative"),
    ],
)
def test_history_charge_enforces_the_role_amount_sign(role, cents, message):
    with pytest.raises(ValueError, match=message):
        HistoryCharge(LEAP_DAY, Money("USD", cents), role)


def test_history_charge_validates_and_normalizes_role():
    with pytest.raises(ValueError, match="ChargeRole"):
        HistoryCharge(LEAP_DAY, Money("USD", 1), "credit")
    assert HistoryCharge(LEAP_DAY, Money("USD", -1), "refund").role is ChargeRole.REFUND


@pytest.mark.parametrize("field", ["monthly_cents", "annual_cents", "upcoming_cents"])
def test_totals_forecasts_must_be_nonnegative(field):
    with pytest.raises(ValueError, match="nonnegative"):
        Totals("USD", **{field: -1})


def test_snapshot_allows_zero_forecasts_and_signed_actuals(snapshot):
    totals = Totals("USD", -5, -2, -3, 0, 0, 0)
    item = replace(snapshot.items[0], monthly=Money("USD", 0), annual=Money("USD", 0))
    payload = replace(snapshot, totals=(totals,), items=(item,)).to_json_dict()

    assert payload["totals"][0] == {
        "currency": "USD",
        "actual_cents": -5,
        "prior_actual_cents": -2,
        "delta_cents": -3,
        "monthly_cents": 0,
        "annual_cents": 0,
        "upcoming_cents": 0,
    }
    zero = {"currency": "USD", "cents": 0}
    assert payload["items"][0]["monthly"] == payload["items"][0]["annual"] == zero


def test_totals_and_snapshot_reject_unsafe_money_or_fact_values(snapshot):
    with pytest.raises(ValueError, match="supported two-decimal ISO currency"):
        Totals("JPY")
    with pytest.raises(TypeError, match="integer"):
        Totals("USD", actual_cents=False)
    with pytest.raises(OverflowError):
        Totals("USD", delta_cents=-MAX_SAFE_JSON_INTEGER - 1)
    with pytest.raises(OverflowError):
        replace(
            snapshot,
            changes=(
                Change("count_change", "stream-1", after=MAX_SAFE_JSON_INTEGER + 1),
            ),
        ).to_json_dict()
    with pytest.raises(ValueError, match="timezone-aware"):
        replace(snapshot, knowledge_at=KNOWLEDGE_AT.replace(tzinfo=None))
    with pytest.raises(ValueError, match="timezone-aware"):
        replace(snapshot.sources[0], cache_as_of=KNOWLEDGE_AT.replace(tzinfo=None))
    with pytest.raises(ValueError, match="unique"):
        Reason("matched_slots", (("count", 2), ("count", 3)))


@pytest.mark.parametrize(
    "field",
    [
        "generation",
        "decision_version",
        "active_count",
        "confirmed_count",
        "candidate_count",
    ],
)
def test_snapshot_counts_and_versions_are_nonnegative_integers(snapshot, field):
    with pytest.raises(ValueError, match=field):
        replace(snapshot, **{field: -1})
    with pytest.raises(TypeError, match=field):
        replace(snapshot, **{field: False})
    with pytest.raises(OverflowError, match=field):
        replace(snapshot, **{field: MAX_SAFE_JSON_INTEGER + 1})


def test_snapshot_has_one_totals_row_per_currency(snapshot):
    with pytest.raises(ValueError, match="unique currencies"):
        replace(snapshot, totals=(*snapshot.totals, Totals("USD", actual_cents=0)))


@pytest.mark.parametrize("mask", ["1234", "1111222233334444", "****1234", "１２３４"])
def test_snapshot_keeps_only_safe_card_masks(snapshot, mask):
    item = snapshot.items[0]
    snapshot_with_mask = replace(
        snapshot,
        items=(
            replace(item, mask=mask, history=(replace(item.history[0], mask=mask),)),
        ),
    )
    item_json = snapshot_with_mask.to_json_dict()["items"][0]
    safe_mask = mask if mask == "1234" else None
    assert item_json["mask"] == item_json["history"][0]["mask"] == safe_mask


@pytest.mark.parametrize(
    "synthetic_number",
    [
        "1111222233334445",
        "1111 2222 3333 4445",
        "1111-2222-3333-4445",
        "1111\u200b2222\u20113333\u202f4445",
        "１１１１ ٢٢٢٢ 3333 ⁴⁴⁴⁵",
        "1111·2222·3333·4",
    ],
    ids=[
        "plain",
        "spaces",
        "hyphens",
        "unicode-separators",
        "unicode-digits",
        "13-digits",
    ],
)
def test_snapshot_discards_card_numbers_in_bank_display_labels(
    snapshot, synthetic_number
):
    label = f"Sample Bank ({synthetic_number})"
    item = snapshot.items[0]
    charge = replace(item.history[0], card=label, institution=label, mask="4445")
    item = replace(item, institution=label, history=(charge,))
    source = replace(snapshot.sources[0], institution=label)

    payload = replace(snapshot, items=(item,), sources=(source,)).to_json_dict()
    item_json = payload["items"][0]
    assert item_json["institution"] is None
    assert item_json["history"][0]["card"] is None
    assert item_json["history"][0]["institution"] is None
    assert item_json["history"][0]["mask"] == "4445"
    assert payload["sources"][0]["institution"] == "Unknown institution"


def test_snapshot_preserves_bank_labels_with_benign_digits(snapshot):
    label = "Sample Bank 24/7"
    item = snapshot.items[0]
    charge = replace(item.history[0], card="Sample Card •••• 1234", institution=label)
    item = replace(item, institution=label, history=(charge,))
    source = replace(snapshot.sources[0], institution=label)

    payload = replace(snapshot, items=(item,), sources=(source,)).to_json_dict()
    item_json = payload["items"][0]
    assert item_json["institution"] == item_json["history"][0]["institution"] == label
    assert item_json["history"][0]["card"] == "Sample Card •••• 1234"
    assert payload["sources"][0]["institution"] == label


def test_snapshot_rejects_objects_in_structured_facts_and_change_values(snapshot):
    @dataclass(frozen=True)
    class UnexpectedValue:
        token: str = "synthetic secret"

    item = snapshot.items[0]
    invalid_reason = Reason("unexpected", (("value", (UnexpectedValue(),)),))
    invalid_change = Change("unexpected", item.stream_id, after=UnexpectedValue())

    with pytest.raises(TypeError, match="no JSON representation"):
        replace(
            snapshot, items=(replace(item, reasons=(invalid_reason,)),)
        ).to_json_dict()
    with pytest.raises(TypeError, match="no JSON representation"):
        replace(snapshot, changes=(invalid_change,)).to_json_dict()
    with pytest.raises(TypeError, match="keys must be strings"):
        Reason("unexpected", ((123, "value"),))
