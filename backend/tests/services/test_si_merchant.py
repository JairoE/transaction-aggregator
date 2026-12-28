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
