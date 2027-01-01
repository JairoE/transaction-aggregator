from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta

import pytest

from app.reporting.domain import CurrencySource, Evidence
from app.subscriptions.eligibility import Excluded
from app.subscriptions.grouping import compatible_price, group
from tests.si_data import Case, Cutoff, Event, replay

START = date(2026, 1, 1)
END = date(2026, 12, 31)
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def charge(id, month=1, day=1, amount=1200, card="A", **changes):
    return replace(
        Evidence(
            id,
            card,
            "bank",
            date(2026, month, day),
            amount,
            "USD",
            CurrencySource.EXPLICIT,
            "entity",
            "Studio",
            "Studio POS 7711",
            None,
            None,
            NOW,
        ),
        **changes,
    )


def tracks(result):
    return {tuple(row.id for row in candidate.purchases) for candidate in result.groups}


def codes(candidate):
    return {reason.code for reason in candidate.reasons}


def test_pending_posted_removal_and_replay_through_fixture_boundary():
    pending = charge("pending")
    posted = charge("posted", predecessor_id="pending")
    first = Event(NOW, 1, "add", "pending", "connection", pending, True)
    second = Event(
        NOW + timedelta(days=1),
        2,
        "replace",
        "posted",
        "connection",
        posted,
        False,
        "pending",
    )
    third = Event(NOW + timedelta(days=2), 3, "remove", "posted", "connection")
    cutoffs = [
        Cutoff(event.observed_at + timedelta(hours=6), START)
        for event in (first, second, third)
    ]
    case = Case(
        "case",
        (),
        "owner",
        ("pending", "posted"),
        "monthly",
        "stream",
        cutoffs[1],
        (first, second, third),
        (),
    )

    def at(cutoff):
        rows = [Evidence(**asdict(e)) for e in replay(case, cutoff).evidence]
        return group(rows + rows, cutoff.as_of)

    assert tracks(at(cutoffs[0])) == set()
    assert tracks(at(cutoffs[1])) == {("posted",)}
    assert tracks(at(cutoffs[2])) == set()


def test_currency_isolation_legacy_review_and_credit_order():
    rows = [
        charge("u"),
        charge("e", currency="EUR"),
        charge("v", 2, currency_source="owner_confirmed"),
        charge("l", currency_source="legacy_unknown"),
        charge("n", 3, currency_source="legacy_unknown", currency=None),
        charge("m", currency_source="missing", currency=None),
        charge("j", currency="JPY"),
        charge("r", amount=-100),
        charge("q", amount=-200),
    ]
    result = group(rows, END)
    assert tracks(result) == {("u", "v"), ("e",), ("l", "n")}
    assert "legacy_unknown" in codes(next(c for c in result.groups if c.key == "l"))
    assert tuple(row.id for row in result.credits) == ("q", "r")
    assert result.excluded == (
        Excluded("j", "unknown_currency"),
        Excluded("m", "unknown_currency"),
    )
    assert result == group(list(reversed(rows)) + rows, END)


def test_only_unique_entity_can_absorb_a_fallback_name_and_future_cannot_influence_it():
    first = charge("a")
    missing = charge("b", 2, merchant_id=None, merchant=None)
    rival = charge("c", 3, merchant_id="rival")
    result = group([first, missing], date(2026, 2, 1))
    assert tracks(result) == {("a", "b")}
    assert group([first, missing, rival], date(2026, 2, 1)) == result
    later = group([first, missing, rival], END)
    assert tracks(later) == {("a",), ("b",), ("c",)}
    assert "ambiguous_merchant" in codes(next(c for c in later.groups if c.key == "b"))


def test_processor_only_is_excluded_and_named_plans_stay_distinct():
    rows = [charge("p", merchant="PayPal", descriptor="PAYPAL*")]
    for month in (1, 2):
        for service in ("audio", "video"):
            rows.append(
                charge(
                    f"{service}{month}",
                    month,
                    merchant="PayPal",
                    descriptor=f"PAYPAL*{service}",
                )
            )
    result = group(rows, END)
    assert tracks(result) == {("audio1", "audio2"), ("video1", "video2")}
    assert result.excluded == (Excluded("p", "unspecific_merchant"),)
    assert result.disputed_ids == ()
    for candidate in result.groups:
        assert "processor_payee" in codes(candidate)
        assert "PAYPAL" not in repr((candidate.key, candidate.reasons))


def test_payment_and_transfer_are_isolated_and_excluded_from_spend():
    rows = [
        charge("real"),
        charge("transfer", category="TRANSFER_OUT"),
        charge("card", category="LOAN_PAYMENTS_CREDIT_CARD_PAYMENT"),
        charge("bank", 2, descriptor="ACH transfer to savings"),
        charge("payment", amount=-1200, descriptor="Payment - thank you"),
    ]
    result = group(rows, END)
    assert tracks(result) == {("real",), ("transfer", "bank"), ("card",)}
    assert not result.credits
    assert result.excluded == (
        Excluded("bank", "transfer"),
        Excluded("card", "card_payment"),
        Excluded("payment", "card_payment"),
        Excluded("transfer", "transfer"),
    )


def test_distinct_concurrent_amounts_and_no_duplicate_assignment():
    rows = [charge(f"{m}-{a}", m, amount=a) for m in range(1, 4) for a in (800, 1500)]
    result = group(rows, END)
    assert tracks(result) == {
        ("1-800", "2-800", "3-800"),
        ("1-1500", "2-1500", "3-1500"),
    }
    assert all("concurrent_amounts" in codes(c) for c in result.groups)
    assert result.disputed_ids == ()
    assert result == group(rows[::-1], END)


def test_equal_amount_two_distinct_monthly_phases():
    rows = [charge(f"{m}-{d}", m, d) for m in range(1, 4) for d in (2, 23)]
    result = group(rows, END)
    assert tracks(result) == {("1-2", "2-2", "3-2"), ("1-23", "2-23", "3-23")}
    assert all("concurrent_phases" in codes(c) for c in result.groups)


@pytest.mark.parametrize(
    "prices", [(100, 900, 900), (1900, 1900, 1000, 1000), (900, 900, 1300)]
)
def test_non_overlapping_steps_preserve_single_track(prices):
    rows = [charge(str(i), i, amount=price) for i, price in enumerate(prices, 1)]
    assert tracks(group(rows, END)) == {tuple(row.id for row in rows)}


def test_duplicate_matches_are_symmetric_and_only_overlapping_payments_disputed():
    rows = [
        charge("a"),
        charge("b", 2),
        charge("c", 2, 3, card="B"),
        charge("d", 3, card="B"),
    ]
    result = group(rows, END)
    assert tracks(result) == {("a", "b"), ("c", "d")}
    assert result.disputed_ids == ("b", "c")
    for candidate in result.groups:
        reason = next(r for r in candidate.reasons if r.code == "possible_duplicate")
        assert set(dict(reason.facts)["keys"]) == {"a", "c"} - {candidate.key}


def test_provisional_migration_allows_one_skipped_period_only():
    first = [charge("a"), charge("b", 2)]
    second = [charge("c", 4, card="B"), charge("d", 5, card="B")]
    result = group(first + second, END)
    assert tracks(result) == {("a", "b", "c", "d")}
    assert "possible_card_change" in codes(result.groups[0])
    assert not result.disputed_ids
    for incompatible in (
        [charge("c", 5, card="B"), charge("d", 6, card="B")],
        [charge("c", 4, card="B", amount=3000), charge("d", 5, card="B", amount=3000)],
        [charge("c", 4, card="B"), charge("d", 4, 8, card="B")],
    ):
        assert tracks(group(first + incompatible, END)) == {("a", "b"), ("c", "d")}


def test_ambiguous_card_migration_does_not_choose_between_two_alternatives():
    rows = [
        charge("a"),
        charge("b", 2),
        charge("c", 3, card="B"),
        charge("d", 3, card="C"),
    ]
    result = group(rows, END)
    assert tracks(result) == {("a", "b"), ("c",), ("d",)}
    assert result.disputed_ids == ("c", "d")


def test_price_comparisons_are_exact_at_boundary():
    assert compatible_price(500, 550)
    assert not compatible_price(500, 551)
    assert compatible_price(1100, 1045)
    assert not compatible_price(1100, 1044)


def test_fixed_first_and_fifteenth_phases_are_distinct_from_regular_fortnights():
    fixed = [charge(f"{m}-{d}", m, d) for m in range(1, 5) for d in (1, 15)]
    assert len(group(fixed, END).groups) == 2
    fortnight = [
        charge(str(i), posted_date=START + timedelta(days=14 * i)) for i in range(8)
    ]
    assert len(group(fortnight, END).groups) == 1


def test_cross_card_overlap_stays_on_original_cards_when_posting_order_flips():
    rows = [
        charge("a", 1, 1),
        charge("b", 1, 4, card="B"),
        charge("c", 2, 1, card="B"),
        charge("d", 2, 4),
        charge("e", 3, 1),
        charge("f", 3, 4, card="B"),
    ]
    result = group(rows, END)
    assert tracks(result) == {("a", "d", "e"), ("b", "c", "f")}
    assert result.disputed_ids == tuple("abcdef")


@pytest.mark.parametrize("merchant", ["PayPal Inc", "PayPal Holdings, Inc.", "Wallet"])
@pytest.mark.parametrize("entity", ["shared", None])
def test_shared_processor_alias_cannot_merge_payees(merchant, entity):
    rows = [
        charge(
            str(m),
            m,
            merchant_id=entity,
            merchant=merchant,
            descriptor="PAYPAL*Music" if m % 2 else "PAYPAL*Books",
        )
        for m in range(1, 7)
    ]
    assert tracks(group(rows, END)) == {("1", "3", "5"), ("2", "4", "6")}


@pytest.mark.parametrize("entity", ["entity", None])
def test_echoed_payees_stay_distinct_even_with_plain_descriptors(entity):
    rows = [
        charge(
            str(m),
            m,
            merchant=payee,
            merchant_id=entity if m <= 2 else "entity",
            descriptor=f"PAYPAL*{payee}" if m <= 2 else payee,
        )
        for m, payee in enumerate(["Music", "Books"] * 3, 1)
    ]
    result = group(rows, END)
    assert tracks(result) == {("1", "3", "5"), ("2", "4", "6")}
    assert all("processor_payee" in codes(c) for c in result.groups)
    assert result == group(rows[::-1] + rows[:2], END)


def test_ordinary_entity_rename_remains_one_track():
    rows = [
        charge("old"),
        charge("new", 2, merchant="Studio Plus", descriptor="New Service"),
    ]
    assert tracks(group(rows, END)) == {("old", "new")}
    processor = charge("wallet", 3, descriptor="SQ*Studio")
    assert tracks(group([processor, *rows], END)) == {("old", "new", "wallet")}
    # The processor alone cannot establish that Studio became Studio Plus.
    assert tracks(group([processor, rows[1]], END)) == {("new",), ("wallet",)}


@pytest.mark.parametrize("missing", [2, 23])
def test_two_phases_survive_one_missing_observation(missing):
    rows = [
        charge(f"{m}-{d}", m, d)
        for m in range(1, 6)
        for d in (2, 23)
        if (m, d) != (3, missing)
    ]
    result = group(rows, END)
    assert tracks(result) == {
        tuple(f"{m}-{d}" for m in range(1, 6) if (m, d) != (3, missing))
        for d in (2, 23)
    }
    assert all("concurrent_phases" in codes(c) for c in result.groups)


def test_unpaired_months_can_each_extend_a_unique_recurring_phase():
    missing = {(2, 3), (5, 24)}
    months = range(1, 7)
    days = (3, 24)
    rows = [
        charge(f"{m}-{d}", m, d) for m in months for d in days if (m, d) not in missing
    ]
    result = group(rows, END)
    assert tracks(result) == {
        tuple(f"{m}-{d}" for m in months if (m, d) not in missing) for d in days
    }
    assert result == group(rows[::-1], END)


def test_ambiguous_unpaired_month_is_not_assigned_by_input_order():
    rows = [charge(f"{m}-{d}", m, d) for m in range(1, 4) for d in (3, 9)]
    rows.extend([charge("clear", 4, 3), charge("unclear", 5, 6)])
    assert tracks(group(rows, END)) == {tuple(row.id for row in rows)}


def test_price_jitter_does_not_fragment_two_recurring_calendar_phases():
    rows = [
        charge(f"{m}-{d}", m, d, amount=price + 10 * (m % 2))
        for m in range(1, 7)
        for d, price in ((2, 1200), (6, 1220))
    ]
    result = group(rows, END)
    assert tracks(result) == {tuple(f"{m}-{d}" for m in range(1, 7)) for d in (2, 6)}
    assert all("concurrent_phases" in codes(c) for c in result.groups)
    assert result == group(rows[::-1], END)


def test_an_isolated_visit_outside_both_phases_stays_visible():
    rows = [charge(f"{m}-{d}", m, d) for m in range(1, 7) for d in (2, 23)]
    extra = charge("extra", 2, 12)
    result = group([*rows, extra], END)
    assert tracks(result) == tracks(group(rows, END)) | {("extra",)}
    assert "unmatched_phase" in codes(
        next(c for c in result.groups if c.key == "extra")
    )
    assert result == group([extra, *reversed(rows)], END)


@pytest.mark.parametrize("days", [(3,), (12, 12)])
def test_ambiguous_or_repeated_extra_visits_remain_contradictions(days):
    rows = [charge(f"{m}-{d}", m, d) for m in range(1, 7) for d in (2, 23)]
    rows.extend(charge(f"extra-{m}", m, day) for m, day in enumerate(days, 1))
    assert len(group(rows, END).groups) == 1


@pytest.mark.parametrize("amount", [1220, 1260])
@pytest.mark.parametrize("interval", [14, None])
@pytest.mark.parametrize("incidental", [False, True])
def test_stable_price_variation_on_one_schedule_stays_together(
    interval, amount, incidental
):
    rows = [
        charge(
            str(i),
            posted_date=(
                START + timedelta(days=interval * i + i % 2)
                if interval
                else date(2026, i + 1, 12)
            ),
            amount=amount if i % 2 else 1200,
        )
        for i in range(8)
    ]
    if incidental:
        rows[2] = replace(rows[2], amount_cents=4200)
    result = group(rows, END)
    assert tracks(result) == {tuple(row.id for row in rows)}
    assert result == group(rows[::-1] + rows[:2], END)


def test_price_tolerance_does_not_hide_repeated_simultaneous_billing():
    rows = [
        charge(f"{m}-{a}", m, 12, amount=a) for m in range(1, 5) for a in (1200, 1220)
    ]
    assert tracks(group(rows, END)) == {
        tuple(f"{m}-{a}" for m in range(1, 5)) for a in (1200, 1220)
    }


def test_another_concurrent_plan_does_not_fragment_a_stable_price_band():
    rows = [
        charge(f"{m}-{name}", m, 12, amount=amount)
        for m in range(1, 7)
        for name, amount in (("base", 1200 + 20 * (m % 2)), ("extra", 2400))
    ]
    assert tracks(group(rows, END)) == {
        tuple(f"{m}-{name}" for m in range(1, 7)) for name in ("base", "extra")
    }


def test_single_other_price_does_not_hide_concurrent_amounts():
    rows = [
        charge(f"{m}-{a}", m, day, amount=a)
        for m in range(1, 6)
        for a, day in ((1200, 2), (2400, 23))
    ]
    rows.append(charge("extra", 3, 14, amount=4200))
    result = group(rows, END)
    assert tracks(result) == {
        tuple(f"{m}-{a}" for m in range(1, 6)) for a in (1200, 2400)
    } | {("extra",)}
    assert "unmatched_amount" in codes(
        next(c for c in result.groups if c.key == "extra")
    )
    assert result == group(rows[::-1], END)


@pytest.mark.parametrize(
    ("days", "prices"),
    [
        (1, (100, 200, 100, 300, 200, 100, 200)),
        (14, (100, 200, 100, 300, 200, 100, 200)),
        (31, (100, 100, 300, 200, 200)),
    ],
)
def test_incidental_price_does_not_split_single_track(days, prices):
    rows = [
        charge(str(i), posted_date=START + timedelta(days=i * days), amount=price)
        for i, price in enumerate(prices)
    ]
    assert tracks(group(rows, END)) == {tuple(row.id for row in rows)}


def test_fortnights_with_one_skipped_posting_stay_together():
    rows = [
        charge(str(i), posted_date=date(2026, 1, 9) + timedelta(days=i * 14))
        for i in range(6)
        if i != 2
    ]
    assert tracks(group(rows, END)) == {tuple(row.id for row in rows)}


@pytest.mark.parametrize(("a", "b"), [("a", "b"), ("b", "a")])
def test_same_day_duplicate_tolerance_does_not_depend_on_source_ids(a, b):
    first = charge(a, amount=2000, card="A")
    second = charge(b, amount=2105, card="B")
    result = group([first, second], END)
    assert result.disputed_ids == ("a", "b")
    assert all("possible_duplicate" in codes(c) for c in result.groups)
    assert not group([first, replace(second, amount_cents=2106)], END).disputed_ids


@pytest.mark.parametrize("prefix", ["", "PAYPAL*"])
def test_equivalent_marked_plans_group_separately_under_a_shared_entity(prefix):
    rows = [
        charge(
            str(month),
            month,
            merchant="PayPal" if prefix else "Studio",
            descriptor=f"{prefix}Studio Plan{separator}{number}",
        )
        for month, (separator, number) in enumerate(
            [(": #", 12344), (" / ", 12345), (" / ", 12344), (": #", 12345)], 1
        )
    ]
    result = group(rows, END)
    assert tracks(result) == {("1", "3"), ("2", "4")}
    assert result == group(rows[::-1] + rows[:2], END)


def test_processor_without_descriptor_payee_needs_a_specific_merchant():
    rows = [
        charge("anonymous", merchant="Online Payment", descriptor="PAYPAL *"),
        charge("music", 2, merchant="Music", descriptor="PAYPAL *"),
        charge("books", 3, merchant="Books", descriptor="PAYPAL *"),
    ]
    result = group(rows, END)
    assert tracks(result) == {("music",), ("books",)}
    assert result.excluded == (Excluded("anonymous", "unspecific_merchant"),)


@pytest.mark.parametrize("prefix", ["", "PAYPAL*"])
@pytest.mark.parametrize("entity", ["entity", None])
def test_missing_plan_disputes_only_matching_slots_without_merging(prefix, entity):
    rows = [
        charge(
            f"{card}{m}",
            month=m,
            day=day,
            card=card,
            merchant_id=entity,
            merchant="PayPal" if prefix else "Studio",
            descriptor=f"{prefix}Studio{plan}",
        )
        for m in range(1, 4)
        for card, plan, day in (
            ("A", " Plan ID 1", 1),
            ("B", "", (1, 4, 6)[m - 1]),
            ("C", " Plan 2", 1),
        )
    ]
    explicit = group([r for r in rows if r.card_id != "B"], END)
    assert not explicit.disputed_ids
    result = group(rows, END)
    assert tracks(result) == {tuple(f"{c}{m}" for m in range(1, 4)) for c in "ABC"}
    assert result.disputed_ids == ("A1", "A2", "B1", "B2", "C1", "C2")
    assert result == group(rows[::-1] + rows, END)
    for candidate in result.groups:
        reason = next(r for r in candidate.reasons if r.code == "possible_duplicate")
        card = candidate.key[0]
        assert dict(reason.facts) == {
            "keys": ("A1", "C1") if card == "B" else ("B1",),
            "ids": (f"{card}1", f"{card}2"),
        }


@pytest.mark.parametrize(
    "change",
    [
        dict(descriptor="PAYPAL*Books"),
        dict(merchant_id="other"),
        dict(currency="EUR"),
        dict(category="TRANSFER_OUT"),
        dict(amount_cents=1800),
    ],
)
def test_missing_plan_does_not_override_other_duplicate_boundaries(change):
    first = charge("a", merchant="PayPal", descriptor="PAYPAL*Studio Plan 1")
    second = charge("b", card="B", merchant="PayPal", descriptor="PAYPAL*Studio")
    result = group([first, replace(second, **change)], END)
    assert tracks(result) == {("a",), ("b",)}
    assert result.disputed_ids == ()


def test_another_plan_cannot_supply_a_missing_link_to_a_processor_payee():
    rows = [
        charge("a", merchant="PayPal", descriptor="PAYPAL*Studio Plan 1"),
        charge("b", month=2, merchant="Books", descriptor="Books Plan 1"),
        charge("c", month=3, merchant="Studio", descriptor="Studio Plan 2"),
        charge("d", card="B", merchant="Books", descriptor="Books"),
    ]
    result = group(rows, END)
    assert tracks(result) == {("a",), ("b",), ("c",), ("d",)}
    assert not result.disputed_ids


@pytest.mark.parametrize("entity", ["shared", None])
def test_plan_moves_between_fields_without_splitting_or_bridging_payees(entity):
    rows = []
    for payee, code in (("Music", "X-01"), ("Music", "X-02"), ("Books", "X-01")):
        for month in range(1, 7):
            plan = f"Plan ID {code}"
            merchant, descriptor = (
                (payee, f"SQ*{payee} Tier 2 {plan}")
                if month % 2
                else (f"SQ*{payee} {plan}", f"SQ*{payee} Tier No. 2")
            )
            rows.append(
                charge(
                    f"{payee}-{code}-{month}",
                    month,
                    merchant=merchant,
                    descriptor=descriptor,
                    merchant_id=entity if month < 4 else None,
                )
            )
    rows.append(charge("anonymous", merchant="SQ", descriptor="SQ*Plan ID X-01"))
    result = group(rows, END)
    assert tracks(result) == {
        tuple(f"{key}-{month}" for month in range(1, 7))
        for key in ("Music-X-01", "Music-X-02", "Books-X-01")
    }
    assert result.excluded == (Excluded("anonymous", "unspecific_merchant"),)
    assert not result.disputed_ids
    assert result == group(rows[::-1] + rows[:3], END)


@pytest.mark.parametrize("prefix", ["PAYPAL*", ""])
@pytest.mark.parametrize("missing", ["a", "b"])
def test_missing_plan_and_entity_still_surface_a_unique_named_overlap(prefix, missing):
    rows = [
        charge(
            key,
            card=key,
            merchant="PayPal" if prefix else "Studio",
            descriptor=f"{prefix}Studio POS 1234{plan}",
            merchant_id=None if key == missing else "entity",
        )
        for key, plan in (("a", " (Plan ID X-01)"), ("b", ""))
    ]
    result = group(rows, END)
    assert tracks(result) == {("a",), ("b",)}
    assert result.disputed_ids == ("a", "b")
    assert result == group(rows[::-1] + rows, END)
    for candidate in result.groups:
        reason = next(r for r in candidate.reasons if r.code == "possible_duplicate")
        assert dict(reason.facts) == {
            "keys": ("b",) if candidate.key == "a" else ("a",),
            "ids": (candidate.key,),
        }


@pytest.mark.parametrize(
    "change",
    [
        dict(descriptor="PAYPAL*Books"),
        dict(descriptor="PAYPAL*Studio Plan 2"),
        dict(merchant_id="other"),
        dict(currency="EUR"),
        dict(category="TRANSFER_OUT"),
        dict(amount_cents=1800),
    ],
)
def test_missing_entity_cannot_bypass_dispute_boundaries(change):
    first = charge("a", merchant="PayPal", descriptor="PAYPAL*Studio Plan 1")
    second = charge(
        "b", card="B", merchant="PayPal", descriptor="PAYPAL*Studio", merchant_id=None
    )
    result = group([first, replace(second, **change)], END)
    assert tracks(result) == {("a",), ("b",)}
    assert not result.disputed_ids


def test_cross_plan_name_never_selects_between_entities_or_merges_aliases():
    first = charge("a", merchant="Studio", descriptor="Studio Plan 1")
    missing = charge("b", card="B", merchant_id=None)
    alias = charge("c", month=2, card="B", merchant="Books", descriptor="Books")
    result = group([first, missing, alias], END)
    assert tracks(result) == {("a",), ("b",), ("c",)}
    assert result.disputed_ids == ("a", "b")
    rival = replace(first, id="d", merchant_id="other")
    ambiguous = group([first, missing, rival], END)
    assert tracks(ambiguous) == {("a",), ("b",), ("d",)}
    assert not ambiguous.disputed_ids


@pytest.mark.parametrize("entity", [None, "shared"])
def test_only_named_processor_charges_can_join_a_track(entity):
    rows = [
        charge("a", merchant="PayPal", descriptor="PAYPAL*AUTOPAY"),
        charge("b", 2, merchant="SQ*PPD ID AB1234", descriptor="SQ"),
        charge("c", 3, merchant="SQ*PAYPAL POS 12345", descriptor="Online Payment"),
        charge("d", 4, merchant="Studio", descriptor="PAYPAL*AUTOPAY"),
        charge("e", 5, merchant="SQ*PAYPAL*Studio", descriptor="SQ"),
    ]
    result = group([replace(row, merchant_id=entity) for row in rows], END)
    assert tracks(result) == {("d", "e")}
    assert result.excluded == tuple(
        Excluded(key, "unspecific_merchant") for key in "abc"
    )
