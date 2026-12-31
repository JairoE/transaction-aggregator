from dataclasses import replace
from datetime import UTC, date, datetime

import pytest

from app.reporting.domain import CurrencySource, Evidence
from app.subscriptions.merchant import identify, normalize

ROW = Evidence(
    "id",
    "card",
    "bank",
    date(2026, 1, 1),
    1000,
    "USD",
    CurrencySource.EXPLICIT,
    None,
    None,
    "",
    None,
    None,
    datetime(2026, 1, 1, tzinfo=UTC),
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  Ｓtraße \t CAFÉ  POS 1998  ", "strasse café"),
        ("STRASSE cafe\u0301 / 7482", "strasse café"),
        ("Árbol—Plan 2  Terminal #8812", "árbol plan 2"),
        ("News+ 365 ORDER #AA42", "news 365"),
        ("Plan #1234", "plan 1234"),
        ("मुंबई संगीत", "मुंबई संगीत"),
        ("Studio 54", "studio 54"),
        ("Cloud_Storage", "cloud storage"),
    ],
)
def test_unicode_and_known_volatile_suffixes(raw, expected):
    assert normalize(raw) == expected


@pytest.mark.parametrize(
    "processor", ["PAYPAL", "SQ", "Square", "Stripe", "Lantern Pay"]
)
def test_shared_processor_id_cannot_link_different_payees(processor):
    row = replace(ROW, merchant_id="shared", merchant=processor)
    assert identify(row) is None
    assert identify(replace(row, descriptor=f"{processor} * 998345")) is None
    first = identify(replace(row, descriptor=f"{processor} * Music POS 7751"))
    second = identify(replace(row, descriptor=f"{processor} * Books POS 7751"))
    assert first.key != second.key
    assert first.key == identify(replace(row, merchant=f"{processor}*MUSIC")).key


def test_entity_survives_descriptor_and_name_changes_but_not_plan_changes():
    row = replace(
        ROW, merchant_id="entity", merchant="Sample", descriptor="Sample POS 42"
    )
    renamed = replace(row, merchant="Sample Plus", descriptor="NEW SERVICE")
    assert identify(row).key == identify(renamed).key
    assert (
        identify(replace(row, descriptor="Plan 1")).key
        != identify(replace(row, descriptor="Plan 2")).key
    )


def test_echoed_processor_payee_is_part_of_identity_even_with_an_entity():
    row = replace(ROW, merchant_id="entity", merchant="Sample", descriptor="SQ*Sample")
    renamed = replace(row, merchant="Sample Plus", descriptor="NEW SERVICE")
    other = replace(row, merchant="Sample Plus", descriptor="SQ*Sample Plus")
    assert identify(row).key == identify(replace(row, merchant="Square")).key
    assert identify(row).key != identify(other).key
    assert identify(row).key != identify(renamed).key


def test_same_fallback_key_across_name_and_descriptor():
    named = identify(replace(ROW, merchant="Film Studio"))
    descriptor = identify(replace(ROW, descriptor="PAYPAL*Film Studio POS 4419"))
    assert named.key == descriptor.key
    assert identify(ROW) is None


def test_preserve_long_plan_ids_and_reject_contradictory_processor_payees():
    assert normalize("Music Plan #12345") == "music plan 12345"
    assert (
        identify(replace(ROW, merchant="PayPal*Movie", descriptor="PayPal*Music"))
        is None
    )
    assert identify(replace(ROW, merchant="PayPal", descriptor="Payment")) is None


@pytest.mark.parametrize(
    "name", ["PayPal Inc", "PayPal, Inc.", "PayPal LLC", "PayPal Holdings, Inc."]
)
def test_processor_legal_name_is_not_the_submerchant(name):
    processor = replace(ROW, merchant_id="entity", merchant=name)
    assert identify(processor) is None
    music = identify(replace(processor, descriptor="PAYPAL*Music"))
    books = identify(replace(processor, descriptor="PAYPAL*Books"))
    assert music.key != books.key
    assert music.key == identify(replace(processor, merchant="PayPal*Music")).key


def test_explicit_processor_payee_survives_unrecognized_merchant_aliases():
    row = replace(ROW, merchant_id="shared", descriptor="SQ*Studio POS 9123")
    expected = identify(replace(row, merchant="Square"))
    alias = identify(replace(row, merchant="Mobile Wallet"))
    assert alias == expected
    assert (
        alias.key
        != identify(replace(row, merchant="Mobile Wallet", descriptor="SQ*News")).key
    )


@pytest.mark.parametrize(
    ("marker", "separator"),
    [
        ("Plan", ": #"),
        ("Plan", " / "),
        ("Tier", " — / "),
        ("Package", " :\t#"),
        ("Package", "＿／"),
        ("Tier", ""),
    ],
)
def test_marked_number_is_canonical_before_removing_volatile_suffixes(
    marker, separator
):
    raw = f"Studio {marker}{separator}12345"
    expected = f"studio {marker.lower()} 12345"
    assert normalize(raw) == normalize(f"{raw} ORDER A123") == expected
    direct = identify(replace(ROW, merchant=raw))
    processor = identify(replace(ROW, descriptor=f"SQ * {raw} / 5678"))
    assert direct.plan == processor.plan == f"{marker.lower()} 12345"
    assert direct.key == processor.key
    assert normalize("Studio #12345") == normalize("Studio / 12345") == "studio"


@pytest.mark.parametrize("entity", [None, "shared"])
@pytest.mark.parametrize(
    ("merchant", "descriptor"),
    [
        ("Online Payment", "PAYPAL *"),
        ("Recurring Payment", "SQ* 123456"),
        ("Online Purchase", "Stripe"),
        ("PayPal Holdings, Inc.", "Payment"),
        (None, "SQ *"),
    ],
)
def test_processor_without_any_specific_name_is_anonymous(entity, merchant, descriptor):
    row = replace(ROW, merchant_id=entity, merchant=merchant, descriptor=descriptor)
    assert identify(row) is None


def test_processor_uses_independently_specific_name_on_either_side():
    row = replace(ROW, merchant_id="shared", merchant="Studio", descriptor="SQ*")
    expected = identify(replace(row, merchant="Square", descriptor="SQ*Studio"))
    assert identify(row) == expected
    assert identify(replace(row, descriptor="SQ * Online Payment")) == expected
    assert (
        identify(replace(row, merchant="Online Payment", descriptor="SQ*Studio"))
        == expected
    )
    assert identify(replace(row, merchant="Books")).key != expected.key


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("Plan ID", "plan"),
        ("Plan Number", "plan"),
        ("Tier No.", "tier"),
        ("Package ID #", "package"),
        ("Tier Identifier /", "tier"),
        ("Plan_Nbr:", "plan"),
    ],
)
def test_number_labels_are_canonical_in_both_fields(label, expected):
    raw = f"Studio {label} 012345"
    canonical = f"studio {expected} 012345"
    assert normalize(raw) == canonical
    named = identify(replace(ROW, merchant=raw, descriptor=canonical))
    paid = identify(replace(ROW, merchant="PayPal", descriptor=f"PAYPAL*{raw}"))
    assert named.key == paid.key == (None, "studio", f"{expected} 012345")
    assert normalize("Studio Plan Number Nine 365") == "studio plan number nine 365"


@pytest.mark.parametrize(
    "label",
    [
        "POINT OF SALE",
        "VISA DEBIT CARD PURCHASE 4321",
        "MASTERCARD POS DEBIT 1234",
        "ACH DEBIT",
        "ACH TRANSFER WEB ID 1234567890",
        "VISA CHECKCARD XXXX4321",
        "Debit card ending in 4321",
        "Recurring American Express payment",
        "POS PURCHASE",
    ],
)
def test_processor_card_or_rail_label_cannot_identify_a_payee(label):
    row = replace(ROW, merchant="PayPal", descriptor=f"PAYPAL * {label}")
    assert identify(row) is None
    specific = replace(row, merchant="Studio")
    assert identify(specific).name == "studio"
    assert identify(replace(row, descriptor=f"PAYPAL * {label} Studio")).name.endswith(
        "studio"
    )


@pytest.mark.parametrize("entity", [None, "processor"])
@pytest.mark.parametrize("name", ["Café 365", "मुंबई संगीत"])
def test_payee_key_is_invariant_under_plan_placement_and_order(entity, name):
    row = replace(ROW, merchant_id=entity)
    first, second = "Plan Code PRO-01", "Tier No. 002"
    # Move either or both markers, echo them and vary their order independently
    # of which field carries the processor prefix and the specific payee.
    for merchant, descriptor in (
        (name, f"SQ*{name} {first} {second}"),
        (f"{name} {second} {first}", f"SQ*{name}"),
        (f"SQ*{name} {first}", f"SQ*{name} {second}"),
        (f"SQ*{second} {name}", first),
        (f"{first} {second}", f"SQ*{name}"),
        (f"SQ*{name} {first} {second}", f"{second} {first}"),
        (f"{name} Tier 002", f"Plan ID pro-01 {name}"),
    ):
        identity = identify(replace(row, merchant=merchant, descriptor=descriptor))
        assert identity is not None
        assert identity.named_key == (entity, normalize(name), "plan pro-01 tier 002")


@pytest.mark.parametrize("label", ["Plan ID 12345", "Tier Code A-1", "Package 002"])
@pytest.mark.parametrize("entity", [None, "processor"])
def test_plan_is_never_itself_a_processor_payee(label, entity):
    row = replace(
        ROW, merchant_id=entity, merchant="PayPal", descriptor=f"PAYPAL*{label}"
    )
    assert identify(row) is None
    assert identify(replace(row, merchant=f"SQ*Online Payment {label}")) is None
    named = identify(replace(row, merchant="Studio"))
    assert named == identify(replace(row, merchant=f"SQ*Studio {label}", descriptor=""))
    assert named.name == "studio"
    conflict = replace(row, merchant="SQ*Books", descriptor=f"SQ*Studio {label}")
    assert identify(conflict) is None


@pytest.mark.parametrize(
    "metadata",
    [
        "POS 12345",
        "Terminal #23456",
        "Term No 34567",
        "Order ID 1234",
        "Ord Number: A45",
        "TXN 12345",
        "Transaction-123",
        "Ref 1234",
        "Ref: #1234",
        "Reference No. 4321",
        "POS 12345 REF 1234",
        "/ 1234",
        "#12345",
    ],
)
@pytest.mark.parametrize("prefix", ["", "SQ*", "SQ * ", "SQ:", "SQ/", "SQ#", "SQ-"])
def test_administrative_suffix_cannot_supply_a_processor_payee(prefix, metadata):
    row = replace(ROW, merchant_id="processor", merchant="SQ")
    for base in ("", "Online Payment ", "Visa Debit Card Purchase 4321 "):
        field = prefix + base + metadata
        assert identify(replace(row, descriptor=field)) is None
        assert identify(replace(row, merchant=field, descriptor="SQ")) is None
        named = identify(replace(row, merchant="SQ*Studio", descriptor=field))
        assert named.name == named.submerchant == "studio"


@pytest.mark.parametrize(
    "wrapper", [" {} ", "({})", "[{}]", "{{{}}}", ",{},", ";{};", "|{}|"]
)
@pytest.mark.parametrize("suffix", ["POS 12345", "REF ID AB42", "ORDER #456"])
def test_plan_delimiters_do_not_interfere_with_terminal_metadata(wrapper, suffix):
    plan = wrapper.format("Plan ID X-01")
    for payee in ("Studio 54", "Online Payment"):
        base = f"SQ*{payee}"
        expected = identify(replace(ROW, merchant=base, descriptor="Plan ID X-01"))
        if payee == "Studio 54":
            assert expected.named_key == (None, "studio 54", "plan x-01")
        else:
            assert expected is None
        for left, right in (
            (base, f"{base} {suffix}{plan}"),
            (base + plan, f"{base} {suffix}"),
            (base, f"{base}{plan} {suffix}"),
            (base, f"SQ*{plan}{payee} {suffix}"),
            (base, f"SQ*{suffix}{plan}"),
        ):
            assert identify(replace(ROW, merchant=left, descriptor=right)) == expected
            assert identify(replace(ROW, merchant=right, descriptor=left)) == expected


@pytest.mark.parametrize(
    "name", ["Studio 54", "Post365", "Termite42", "Order Number Nine", "Refinery 55"]
)
def test_administrative_labels_must_not_consume_product_names(name):
    identity = identify(replace(ROW, merchant="SQ", descriptor=f"SQ*{name}"))
    assert identity.name == name.casefold()


@pytest.mark.parametrize("entity", [None, "shared"])
@pytest.mark.parametrize(
    "label",
    [
        "AUTOPAY",
        "PPD ID AB1234",
        "PAYPAL POS 12345",
        "PAYPAL",
        "PAYPAL*SQ*",
        "PPD ID AB1234 ONLINE PAYMENT",
        "TERMINAL #23456 AUTOPAY",
        "PPD ID AB1234 PAY PAL",
        "AUTOPAY SQ*TERMINAL #23456",
        "ONLINE PAYMENT PAYPAL HOLDINGS, INC. AUTO PMT",
        "AUTO PAY VISA DEBIT ORDER ID AB1234 SQ",
        "SQ*AUTOPAY (Plan ID A-1) POS 1234",
    ],
)
def test_only_administrative_fields_cannot_supply_a_fallback(entity, label):
    row = replace(ROW, merchant_id=entity)
    for field in (label, f"PAYPAL*{label}", f"SQ * PAYPAL*{label}"):
        for merchant, descriptor in ((field, "SQ"), ("SQ", field), (field, field)):
            assert (
                identify(replace(row, merchant=merchant, descriptor=descriptor)) is None
            )
        for name in ("Studio", "Credit Card Payment Services", "Autopay Studio"):
            for merchant, descriptor in ((name, field), (field, name)):
                named = identify(replace(row, merchant=merchant, descriptor=descriptor))
                assert named.name == name.casefold()


def test_repeated_prefixes_leave_the_actual_payee_and_plan():
    row = replace(ROW, merchant="PayPal", descriptor="PAYPAL*SQ*Studio Plan ID A-1")
    assert identify(row) == identify(replace(row, descriptor="SQ*Studio Plan ID A-1"))
    assert identify(replace(row, merchant="SQ*Books")) is None
