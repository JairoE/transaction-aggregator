from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from itertools import permutations

import pytest

from app.reporting.domain import CurrencySource, Evidence
from app.subscriptions.eligibility import (
    Excluded,
    currency_bucket,
    eligible,
    replacement_pairs,
    to_evidence,
)
from app.subscriptions.store import EvidenceRow

DAY = date(2026, 1, 10)
NOW = datetime(2026, 1, 20, tzinfo=UTC)
ROW = Evidence(
    "a",
    "card",
    "bank",
    DAY,
    1300,
    "USD",
    CurrencySource.EXPLICIT,
    "shop",
    "Shop",
    "Shop",
    None,
    None,
    NOW,
)


def test_store_adapter_keeps_local_source_and_provenance():
    stored = EvidenceRow(
        "a",
        "card",
        "bank",
        DAY,
        1300,
        "USD",
        "owner_confirmed",
        "shop",
        "Shop",
        "Shop",
        None,
        "pending",
        NOW,
        "connection",
        "a",
        3,
        4,
        "version",
    )
    assert to_evidence(stored) == replace(
        ROW, currency_source=CurrencySource.OWNER_CONFIRMED, predecessor_id="pending"
    )


def test_latest_correction_wins_even_if_moved_out_of_period():
    revised = replace(ROW, amount_cents=-400, observed_at=NOW + timedelta(hours=1))
    for rows in permutations([ROW, revised, ROW]):
        result = eligible(rows, DAY)
        assert result.credits == (revised,)
        assert result.purchases == result.excluded == result.disputed_ids == ()
    future = replace(revised, posted_date=DAY + timedelta(days=1))
    assert eligible([ROW, future], DAY) == eligible([], DAY)


def test_zero_missing_date_and_future_never_create_a_purchase():
    tomorrow = replace(
        ROW, id="b", posted_date=DAY + timedelta(days=1), predecessor_id="a"
    )
    undated = replace(ROW, id="c", posted_date=None, predecessor_id="a")
    zero = replace(ROW, id="d", amount_cents=0)
    result = eligible([ROW, tomorrow, undated, zero], DAY)
    assert result.purchases == (ROW,)
    assert result.excluded == (Excluded("c", "missing_date"), Excluded("d", "zero"))


def test_only_last_posting_survives_an_explicit_replacement_chain():
    b = replace(ROW, id="b", predecessor_id="a")
    c = replace(ROW, id="c", predecessor_id="b", amount_cents=1200)
    for rows in permutations([ROW, b, c]):
        result = eligible(rows, DAY)
        assert result.purchases == (c,)
        assert result.excluded == (Excluded("a", "replaced"), Excluded("b", "replaced"))
    assert eligible([c], DAY).purchases == (c,)


@pytest.mark.parametrize(
    "rows",
    [
        [ROW, replace(ROW, amount_cents=1)],
        [replace(ROW, predecessor_id="a")],
        [replace(ROW, predecessor_id="b"), replace(ROW, id="b", predecessor_id="a")],
        [
            replace(ROW, predecessor_id="pending"),
            replace(ROW, id="b", predecessor_id="pending"),
        ],
        [
            ROW,
            replace(ROW, id="b", predecessor_id="a"),
            replace(ROW, id="c", predecessor_id="a"),
        ],
    ],
)
def test_conflicts_are_quarantined_without_order_dependence(rows):
    other = replace(ROW, id="z")
    result = eligible([*rows, other], DAY)
    assert result == eligible([other, *reversed(rows)], DAY)
    assert result.purchases == (other,)
    assert result.disputed_ids == tuple(sorted({r.id for r in rows}))
    assert result.excluded == tuple(
        Excluded(i, "conflicting_evidence") for i in result.disputed_ids
    )


@pytest.mark.parametrize(
    ("currency", "source", "expected"),
    [
        ("USD", "legacy_unknown", "legacy_unknown"),
        (None, "legacy_unknown", "legacy_unknown"),
        ("USD", "owner_confirmed", "USD"),
        ("EUR", "explicit", "EUR"),
        ("JPY", "explicit", None),
        ("CAD", "legacy_unknown", None),
        ("USD", "missing", None),
        ("USD", "unsupported", None),
        (None, "explicit", None),
        (None, "missing", None),
    ],
)
def test_currency_provenance_prevents_assumed_dollars(currency, source, expected):
    assert (
        currency_bucket(replace(ROW, currency=currency, currency_source=source))
        == expected
    )


@pytest.mark.parametrize(
    "change",
    [
        dict(card_id="other"),
        dict(merchant_id="other"),
        dict(currency="CAD"),
        dict(amount_cents=1301),
        dict(currency_source="legacy_unknown"),
        dict(posted_date=DAY + timedelta(days=4)),
        dict(posted_date=None),
    ],
)
def test_no_fuzzy_replacement_on_weak_or_contradictory_match(change):
    assert replacement_pairs([ROW], [replace(ROW, id="added", **change)]) == ()


def test_replacement_is_unique_in_both_directions_and_explicit_links_win():
    new = replace(ROW, id="new", posted_date=DAY - timedelta(days=3))
    other_old = replace(ROW, id="b")
    other_new = replace(new, id="c")
    assert replacement_pairs([ROW], [new]) == (("a", "new"),)
    assert replacement_pairs([ROW, other_old], [new]) == ()
    assert replacement_pairs([ROW], [new, other_new]) == ()
    linked = replace(other_new, amount_cents=1400, predecessor_id="a")
    assert replacement_pairs([ROW, other_old], [new, linked]) == (
        ("a", "c"),
        ("b", "new"),
    )
    assert replacement_pairs([ROW], [replace(ROW, amount_cents=1)]) == (("a", "a"),)


def test_non_spend_is_separate_even_before_grouping():
    transfer = replace(ROW, category="TRANSFER_OUT")
    payment = replace(ROW, id="b", category="LOAN_PAYMENTS_CREDIT_CARD_PAYMENT")
    result = eligible([payment, transfer], DAY)
    assert not result.purchases
    assert result.non_spend == (transfer, payment)
    assert result.excluded == (Excluded("a", "transfer"), Excluded("b", "card_payment"))


@pytest.mark.parametrize(
    "name",
    [
        "Card Payment Services Monthly Plan 2",
        "Credit Card Payment Services Monthly Plan 2",
    ],
)
def test_payment_abbreviation_with_primary_category_and_named_service(name):
    def named(id, name, category):
        return replace(ROW, id=id, merchant=name, descriptor=name, category=category)

    payment = named("p", "ACH CREDIT CARD PMT", "Loan Payments")
    plan = named("s", name, "Entertainment")
    loan = named("l", "Installment 2 of 12", "Loan Payments")
    result = eligible([plan, payment, loan], DAY)
    assert result.purchases == (loan, plan)
    assert result.non_spend == (payment,)
    assert result.excluded == (Excluded("p", "card_payment"),)


@pytest.mark.parametrize(
    "merchant",
    ["Credit Card Payment Services", "Credit Card Payment Services Monthly Plan 2"],
)
def test_primary_loan_category_does_not_convert_a_named_plan_to_payment(merchant):
    row = replace(
        ROW,
        merchant=merchant,
        descriptor="CREDIT CARD PAYMENT SERVICES MONTHLY PLAN 2",
        category="Loan Payments",
    )
    assert eligible([row], DAY).purchases == (row,)


@pytest.mark.parametrize(
    "descriptor", ["CREDIT CARD PAYMENT TO ISSUER", "CARD PMT BANK"]
)
def test_loan_category_with_card_payment_instruction_is_non_spend(descriptor):
    row = replace(ROW, descriptor=descriptor, category="Loan Payments")
    assert eligible([row], DAY).non_spend == (row,)


@pytest.mark.parametrize(
    "descriptor",
    ["ACH CREDIT CARD PMT BANK", "CREDIT CARD PAYMENT ONLINE", "ACH CREDIT CARD PMT"],
)
def test_explicit_payment_instruction_with_reference_and_missing_category(descriptor):
    row = replace(ROW, descriptor=descriptor)
    result = eligible([row], DAY)
    assert result.non_spend == (row,)
    assert not result.purchases


def test_correction_can_change_descriptor_format_but_not_processor_payee():
    music = replace(ROW, merchant="Music", descriptor="PAYPAL*Music")
    books = replace(ROW, id="b", merchant="Books", descriptor="PAYPAL*Books")
    direct = replace(music, id="c", descriptor="Music POS 123")
    assert replacement_pairs([music], [books]) == ()
    assert replacement_pairs([direct], [books]) == ()
    assert replacement_pairs([direct], [music]) == (("c", "a"),)
    assert replacement_pairs([music], [direct]) == (("a", "c"),)
    assert replacement_pairs([direct, music], [replace(music, id="d")]) == ()


@pytest.mark.parametrize("merchant", ["PayPal Inc", "PayPal Holdings, Inc.", "Wallet"])
@pytest.mark.parametrize("entity", ["shared", None])
def test_fuzzy_replacement_cannot_change_processor_payee(merchant, entity):
    music = replace(
        ROW, merchant_id=entity, merchant=merchant, descriptor="PAYPAL*Music"
    )
    books = replace(music, id="b", descriptor="PAYPAL*Books")
    assert replacement_pairs([music], [books]) == ()
    assert replacement_pairs([music], [replace(music, id="b")]) == (("a", "b"),)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("TRANSFER_OUT", None),
        (None, "TRANSFER_OUT"),
        ("LOAN_PAYMENTS_CREDIT_CARD_PAYMENT", None),
        (None, "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT"),
        ("TRANSFER_OUT", "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT"),
    ],
)
def test_only_explicit_links_survive_change_in_spend_kind(before, after):
    old = replace(ROW, category=before)
    new = replace(ROW, id="b", category=after)
    assert replacement_pairs([old], [new]) == ()
    assert replacement_pairs([old], [replace(new, predecessor_id="a")]) == (("a", "b"),)
    assert replacement_pairs([old], [replace(new, id="a")]) == (("a", "a"),)


@pytest.mark.parametrize("merchant", ["Studio", "PayPal"])
@pytest.mark.parametrize("marker", ["Plan", "Tier", "Package"])
def test_correction_accepts_format_changes_but_never_another_marked_id(
    merchant, marker
):
    prefix = "PAYPAL*" if merchant == "PayPal" else ""
    label = f"{prefix}Studio {marker}"
    old = replace(ROW, merchant=merchant, descriptor=f"{label}: #12344")
    same = replace(old, id="b", descriptor=f"{label} / 12344")
    other = replace(same, descriptor=f"{label} / 12345")
    assert replacement_pairs([old], [same]) == (("a", "b"),)
    assert replacement_pairs([old], [other]) == ()
    assert replacement_pairs([other], [old]) == ()


def test_anonymous_processor_cannot_transfer_a_decision_by_shared_entity():
    empty = replace(ROW, merchant="Online Payment", descriptor="PAYPAL *")
    specific = replace(ROW, id="b", merchant="Studio", descriptor="PAYPAL *")
    assert replacement_pairs([empty], [specific]) == ()
    assert (
        replacement_pairs([specific], [replace(specific, id="c", merchant="Books")])
        == ()
    )


@pytest.mark.parametrize(
    ("descriptor", "kind"),
    [
        ("CREDIT CARD PAYMENT TO ISSUER", "card_payment"),
        ("Card PMT - from checking", "card_payment"),
        ("Credit card payment via ACH", "card_payment"),
        ("CARD PMT ENDING IN 4321", "card_payment"),
        ("CREDIT CARD PAYMENT RECEIVED FROM CHECKING", "card_payment"),
        ("ACH CREDIT CARD PMT ISSUER", "card_payment"),
        ("CARD PMT BANK OF SPRINGFIELD", "card_payment"),
        ("ACH TRANSFER SAVINGS", "transfer"),
        ("WIRE TRANSFER TO CHECKING", "transfer"),
        ("TRANSFER FROM SAVINGS", "transfer"),
    ],
)
def test_instruction_alone_prevents_spend_and_fuzzy_purchase_links(descriptor, kind):
    payment = replace(ROW, id="b", merchant=None, descriptor=descriptor)
    result = eligible([payment], DAY)
    assert result.non_spend == (payment,)
    assert result.excluded == (Excluded("b", kind),)
    assert not result.purchases
    assert replacement_pairs([ROW], [payment]) == ()
    assert replacement_pairs([payment], [ROW]) == ()


@pytest.mark.parametrize(
    "name",
    [
        "Credit Card Payment Tools",
        "ACH Credit Card Payment Services Monthly Plan 2",
        "Transfer Learning Studio Plan 3",
    ],
)
def test_named_service_is_not_an_instruction_without_a_category(name):
    row = replace(ROW, merchant=name, descriptor=name)
    assert eligible([row], DAY).purchases == (row,)


@pytest.mark.parametrize(
    ("merchant", "prefix"),
    [
        ("Studio Plan #12344", "Studio Plan"),
        ("Studio Tier 2", "Studio Package"),
        ("Studio", "Studio Tier 2 Plan"),
    ],
)
def test_first_marked_number_cannot_hide_a_different_plan(merchant, prefix):
    old = replace(ROW, merchant=merchant, descriptor=f"{prefix}: #12344")
    new = replace(old, id="b", descriptor=f"{prefix} / 12345")
    assert replacement_pairs([old], [new]) == ()


@pytest.mark.parametrize(
    "label", ["Plan ID", "Plan Number", "Tier No.", "Package ID #"]
)
@pytest.mark.parametrize("field", ["merchant", "descriptor"])
def test_number_label_corrections_require_the_same_plan(field, label):
    old = replace(ROW, **{field: f"Shop {label} 12345"})
    same = replace(ROW, id="b", descriptor=f"Shop {label.split()[0]} 12345")
    other = replace(ROW, id="b", **{field: f"Shop {label} 67890"})
    assert replacement_pairs([old], [same]) == (("a", "b"),)
    assert replacement_pairs([old], [other]) == ()
    assert replacement_pairs([other], [old]) == ()


@pytest.mark.parametrize(
    ("instruction", "kind"),
    [
        ("ACH CREDIT CARD PAYMENT AUTOPAY", "card_payment"),
        ("ACH CREDIT CARD PAYMENT WEB ID 1234567890", "card_payment"),
        ("ACH TRANSFER WEB ID 1234567890", "transfer"),
        ("CARD PMT AUTO PAY PPD ID AB1234", "card_payment"),
        ("ONLINE TRANSFER TRACE NUMBER 1234567", "transfer"),
    ],
)
def test_bank_instruction_can_end_in_administrative_fields(instruction, kind):
    row = replace(ROW, id="b", descriptor=instruction)
    result = eligible([row], DAY)
    assert result.non_spend == (row,)
    assert result.excluded == (Excluded("b", kind),)
    assert replacement_pairs([ROW], [row]) == ()
    service = replace(row, descriptor=f"{instruction} Services Monthly Plan 2")
    assert eligible([service], DAY).purchases == (service,)


@pytest.mark.parametrize("label", ["POINT OF SALE", "VISA DEBIT CARD PURCHASE 4321"])
def test_processor_metadata_alone_cannot_pass_a_decision(label):
    old = replace(ROW, merchant="PayPal", descriptor=f"PAYPAL * {label}")
    assert replacement_pairs([old], [replace(old, id="b")]) == ()


@pytest.mark.parametrize("entity", [None, "shared"])
@pytest.mark.parametrize("code", ["00123", "PRO", "V3.04", "7/A_01"])
def test_correction_requires_the_whole_signature_across_fields(entity, code):
    old = replace(
        ROW,
        merchant_id=entity,
        merchant="Shop Tier 2",
        descriptor=f"SQ*Shop Plan ID {code}-01",
    )
    new = replace(
        old,
        id="b",
        merchant=f"SQ*Shop Plan Code {code}-01 Tier No. 2",
        descriptor="SQ*Shop",
    )
    assert replacement_pairs([old], [new]) == (("a", "b"),)
    assert replacement_pairs([new], [old]) == (("b", "a"),)
    assert replacement_pairs([old], [new, replace(new, id="c")]) == ()
    for different in (
        replace(new, merchant=f"Shop Tier 2 Plan ID {code}-02"),
        replace(new, descriptor="SQ*Shop Tier 3"),
        replace(new, merchant="Shop Tier 2"),
        replace(new, descriptor="SQ*Another"),
    ):
        assert replacement_pairs([old], [different]) == ()
        assert replacement_pairs([different], [old]) == ()


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("12345-01", "12345-02"),
        ("PRO-01", "PRO-02"),
        ("A:3+X", "A:3+Y"),
        ("A-1", "A/1"),
    ],
)
def test_same_entity_cannot_override_distinct_compound_plans(first, second):
    old = replace(ROW, descriptor=f"Shop Plan ID {first}")
    other = replace(ROW, id="b", descriptor=f"Shop Plan ID {second}")
    assert replacement_pairs([old], [other]) == ()


def test_no_correction_between_anonymous_plan_labels():
    anonymous = replace(ROW, merchant="PayPal", descriptor="PAYPAL * Plan ID 12345")
    assert replacement_pairs([anonymous], [replace(anonymous, id="b")]) == ()


@pytest.mark.parametrize(
    "text",
    [
        "PAYPAL*TERMINAL 12345",
        "PAYPAL* TERMINAL 12345",
        "PAYPAL*ORDER ID 1234",
        "TERMINAL 12345",
        "ONLINE PAYMENT TERMINAL 12345",
        "PAYPAL*TXN 12345",
        "PAYPAL*REF 1234",
        "PAYPAL*ONLINE PAYMENT POS 4321 (Plan ID X-01)",
    ],
)
@pytest.mark.parametrize("merchant", ["PayPal", None, "Online Payment"])
def test_administrative_numbers_cannot_authorize_replacements(text, merchant):
    old = replace(ROW, merchant=merchant, descriptor=text)
    assert replacement_pairs([old], [replace(old, id="b")]) == ()


def test_volatile_reference_and_plan_placement_do_not_change_replacement():
    old = replace(
        ROW, merchant="SQ*Shop", descriptor="SQ*Shop POS 12345 (Plan ID X-01)"
    )
    new = replace(
        old, id="b", merchant="SQ*Shop [Plan ID X-01]", descriptor="SQ*Shop REF 456"
    )
    assert replacement_pairs([old], [new]) == (("a", "b"),)
    for other in ("SQ*Shop [Plan ID X-02]", "SQ*Books [Plan ID X-01]"):
        assert replacement_pairs([old], [replace(new, merchant=other)]) == ()


@pytest.mark.parametrize("entity", [None, "shared"])
@pytest.mark.parametrize(
    "label",
    ["AUTOPAY", "PPD ID AB1234", "PAYPAL POS 12345", "PAYPAL", "SQ*ONLINE PAYMENT"],
)
def test_administrative_label_cannot_link_processors(entity, label):
    old = replace(
        ROW, merchant_id=entity, merchant="PayPal", descriptor=f"PAYPAL*{label}"
    )
    for merchant, descriptor in (("SQ", f"SQ*{label}"), (f"SQ*{label}", "SQ")):
        new = replace(old, id="b", merchant=merchant, descriptor=descriptor)
        assert replacement_pairs([old], [new]) == ()
        assert replacement_pairs([new], [old]) == ()
        assert replacement_pairs([old], [replace(new, merchant="Studio")]) == ()
    named = replace(old, merchant="Studio")
    other = replace(old, id="b", merchant=f"SQ*{label}", descriptor="Studio")
    assert replacement_pairs([named], [other]) == (("a", "b"),)
    assert replacement_pairs([named], [replace(other, descriptor="Books")]) == ()
