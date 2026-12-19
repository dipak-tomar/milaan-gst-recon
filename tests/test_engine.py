from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from milaan.engine import Decision, Doc, one_slip_apart, parse_number, reconcile, rupees, summarise
from milaan.gst import claim_deadline, filing_date, gstin_check_digit, is_valid_gstin, lookback_start, shift_period

PAN = "AAPFU0939F"
GSTIN = "27AAPFU0939F1ZV"  # the widely published example of a valid GSTIN
OTHER_STATE = "29" + PAN + "1Z"
OTHER_STATE += gstin_check_digit(OTHER_STATE)
DAY = date(2026, 11, 5)


def portal(number="INV/2026-27/0042", tax="1800", day=DAY, period="2026-11", **kw) -> Doc:
    tax = Decimal(tax)
    fields = {"gstin": GSTIN, "supplier": "Acme", "doc_type": "INV", "taxable": tax / 18 * 100, "igst": tax} | kw
    return Doc(source="portal", period=period, number=number, date=day, **fields)


def books(number="INV/2026-27/0042", **kw) -> Doc:
    return replace(portal(number, **kw), source="books")


def only(items):
    assert len(items) == 1, [(i.bucket, i.reasons) for i in items]
    return items[0]


# GST rules ----------------------------------------------------------------------------------------


def test_gstin_check_digit():
    assert is_valid_gstin(GSTIN)
    assert not is_valid_gstin("27AAPFU0939F1ZW")
    assert not is_valid_gstin("27AAPFU0938F1ZV")


def test_dates():
    assert claim_deadline(date(2026, 3, 31)) == date(2026, 11, 30)  # FY 2025-26
    assert claim_deadline(date(2026, 4, 1)) == date(2027, 11, 30)  # FY 2026-27
    assert filing_date("2026-12") == date(2027, 1, 20)
    assert shift_period("2026-01", -1) == "2025-12"
    assert lookback_start("2026-11") == "2025-04"
    assert lookback_start("2026-02") == "2024-04"


# Invoice numbers ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("INV/2026-27/0042", "inv-26-27-42"),
        ("INV/2026-27/0042", "INV 42"),
        ("INV/2026-27/0042", "INV0042"),
        ("26-27/00042", "42"),
        ("GST2627/42", "GST-42"),
        ("01/26-27/7", "1/7"),
    ],
)
def test_same_number_written_differently(a, b):
    assert parse_number(a, DAY).canonical == parse_number(b, DAY).canonical


@pytest.mark.parametrize(
    ("a", "b"), [("1/12", "11/2"), ("A/42", "B/42"), ("INV/10-11", "INV"), ("2627", "42"), ("INV/42", "INV/420")]
)
def test_different_numbers_stay_different(a, b):
    assert parse_number(a, DAY).canonical != parse_number(b, DAY).canonical


def test_a_number_that_looks_like_a_financial_year_is_kept():
    assert parse_number("2627", DAY).canonical == "2627"
    assert parse_number("INV/2627", DAY).canonical == "INV2627"


def test_one_slip_apart():
    assert one_slip_apart("INV42", "INV43")
    assert one_slip_apart("INV42", "INV24")  # swapped
    assert one_slip_apart("INV42", "INV402")  # extra digit
    assert one_slip_apart("INV402", "INV42")
    assert not one_slip_apart("INV42", "INV42")
    assert not one_slip_apart("INV42", "INV35")
    assert not one_slip_apart("INV1234", "INV4321")


# What is claimed without a person ------------------------------------------------------------------


def test_exact_match_is_claimed():
    item = only(reconcile([books()], [portal()], "2026-11"))
    assert (item.bucket, item.itc, item.reasons) == ("claim", Decimal(1800), [])


def test_reformatted_number_is_claimed_and_explained():
    item = only(reconcile([books("inv 42")], [portal()], "2026-11"))
    assert item.bucket == "claim"
    assert "written differently" in item.reasons[0]


def test_claim_never_exceeds_either_side():
    b, p = books(tax="1800.60"), portal(tax="1800.00")
    assert only(reconcile([b], [p], "2026-11")).itc == Decimal("1800.00")
    b, p = books(tax="1799.50"), portal(tax="1800.00")
    assert only(reconcile([b], [p], "2026-11")).itc == Decimal("1799.50")


def test_tolerance_is_respected():
    b, p = books(tax="1803"), portal(tax="1800")
    assert only(reconcile([b], [p], "2026-11", Decimal(1))).bucket == "review"
    assert only(reconcile([b], [p], "2026-11", Decimal(5))).bucket == "claim"
    assert only(reconcile([books(tax="1800.01")], [p], "2026-11", Decimal(0))).bucket == "review"


# What a person must look at ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("b", "p", "phrase"),
    [
        (books(tax="1980"), portal(), "₹180.00 more tax"),
        (books("INV/2026-27/0043"), portal(), "one keystroke apart"),
        (books("XYZ-9"), portal(), "different number"),
        (books(gstin=OTHER_STATE), portal(), "same PAN"),
        (books(gstin="27AAPFU0938F1ZV"), portal(), "fails its check digit"),
        (books(igst=Decimal(0), cgst=Decimal(900), sgst=Decimal(900)), portal(), "split between"),
        (books(day=date(2026, 8, 5)), portal(), "Dates differ"),
        (books("INV/42", day=date(2026, 3, 30)), portal("INV/42", day=date(2026, 4, 2)), "different financial years"),
        (books(), portal(reverse_charge=True), "Reverse charge"),
    ],
)
def test_doubtful_pairs_go_to_review_with_the_reason(b, p, phrase):
    item = only(reconcile([b], [p], "2026-11"))
    assert item.bucket == "review"
    assert item.books and item.portal
    assert phrase in " ".join(item.reasons)


def test_two_equally_good_candidates_are_not_claimed():
    """The books say "42"; the supplier runs series A and B and billed the same amount on the same day."""
    items = reconcile([books("42")], [portal("A/42"), portal("B/42")], "2026-11")
    assert sorted(i.bucket for i in items) == ["not_in_books", "review"]
    assert "fits almost as well" in " ".join(next(i for i in items if i.bucket == "review").reasons)


def test_monthly_rent_is_not_matched_to_the_wrong_month():
    """Same amount every month: October's unreported bill must not be paired with November's unbooked one."""
    october = books("R/7", day=date(2026, 10, 1), period="2026-10")
    november = portal("R/9", day=date(2026, 11, 1))
    assert sorted(i.bucket for i in reconcile([october], [november], "2026-11")) == ["chase", "not_in_books"]


def test_credit_notes_never_match_invoices():
    items = reconcile([books()], [portal(doc_type="CN")], "2026-11")
    assert sorted(i.bucket for i in items) == ["chase", "not_in_books"]
    assert next(i for i in items if i.portal).itc == Decimal(-1800)


def test_exact_match_wins_over_a_near_one():
    b1, b2 = books("INV/41"), books("INV/42")
    p1, p2 = portal("INV/41"), portal("INV/42")
    items = reconcile([b2, b1], [p1, p2], "2026-11")
    assert {(i.books.number, i.portal.number, i.bucket) for i in items} == {
        ("INV/41", "INV/41", "claim"),
        ("INV/42", "INV/42", "claim"),
    }


# The other buckets ---------------------------------------------------------------------------------


def test_unreported_invoice_is_chased():
    item = only(reconcile([books()], [], "2026-11"))
    assert (item.bucket, item.claim_by) == ("chase", date(2027, 11, 30))


def test_past_the_deadline_is_lapsed_not_chased():
    old = books(day=date(2026, 2, 10), period="2026-02")
    assert only(reconcile([old], [], "2026-10")).bucket == "chase"  # filed 20 Nov: ten days to spare
    assert only(reconcile([old], [], "2026-11")).bucket == "lapsed"  # filed 20 Dec: too late


def test_credit_marked_unavailable_is_blocked():
    p = portal(itc_available=False, itc_reason="Filed late")
    item = only(reconcile([books()], [p], "2026-11"))
    assert (item.bucket, item.reasons[0]) == ("blocked", "Filed late")


def test_second_booking_is_a_duplicate_even_in_another_month():
    first = books(period="2026-10", day=date(2026, 10, 5))
    again = replace(first, period="2026-11", number="inv 42")
    items = reconcile([first, again], [portal(period="2026-11", day=date(2026, 10, 5))], "2026-11")
    assert sorted(i.bucket for i in items) == ["claim", "duplicate"]
    assert sum(i.itc for i in items if i.bucket == "claim") == 1800


def test_same_number_with_different_tax_is_not_chased():
    items = reconcile([books(tax="1800"), books(tax="900")], [portal()], "2026-11")
    assert sorted(i.bucket for i in items) == ["claim", "review"]


# Month to month ------------------------------------------------------------------------------------


def test_late_supplier_is_chased_then_claimed_once():
    b = books(period="2026-09", day=date(2026, 9, 5))
    p = portal(period="2026-10", day=date(2026, 9, 5))
    assert only(reconcile([b], [], "2026-09")).bucket == "chase"
    october = only(reconcile([b], [p], "2026-10"))
    assert october.bucket == "claim" and "reported in the 2026-10" in october.reasons[-1]
    assert reconcile([b], [p], "2026-11") == []  # already claimed in October


def test_confirmed_pair_is_claimed_in_the_month_it_was_confirmed():
    b = books("XYZ-9", period="2026-10", day=date(2026, 10, 5), tax="1900")
    p = portal(period="2026-10", day=date(2026, 10, 5), tax="1800")
    decisions = {(b.key, p.key): Decision("same", "2026-11", "Asha")}
    item = only(reconcile([b], [p], "2026-11", decisions=decisions))
    assert (item.bucket, item.itc) == ("claim", Decimal(1800))
    assert item.reasons[0] == "Confirmed by Asha"
    assert reconcile([b], [p], "2026-12", decisions=decisions) == []


def test_refused_pair_is_split_and_not_offered_again():
    b, p = books("INV/2026-27/0043"), portal()
    items = reconcile([b], [p], "2026-11", decisions={(b.key, p.key): Decision("different", "2026-11", "Asha")})
    assert sorted(i.bucket for i in items) == ["chase", "not_in_books"]


# Whole data sets -----------------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(3))
def test_every_document_is_accounted_for_once(seed):
    from milaan.synth import make_cases

    cases = make_cases(seed, 400, ["2026-11"])
    b = [c.books for c in cases if c.books]
    p = [c.portal for c in cases if c.portal and c.portal.period == "2026-11"]
    items = reconcile(b, p, "2026-11")
    assert sorted(id(i.books) for i in items if i.books) == sorted(map(id, b))
    assert sorted(id(i.portal) for i in items if i.portal) == sorted(map(id, p))
    assert sum(s["count"] for s in summarise(items).values()) == len(items)


def test_order_of_rows_does_not_change_the_answer():
    import random

    from milaan.synth import make_cases

    cases = [c for c in make_cases(5, 400, ["2026-11"]) if c.kind != "duplicate"]
    b = [c.books for c in cases if c.books]
    p = [c.portal for c in cases if c.portal]
    before = summarise(reconcile(b, p, "2026-12"))
    random.Random(0).shuffle(b)
    random.Random(1).shuffle(p)
    assert summarise(reconcile(b, p, "2026-12")) == before


def test_rupees_use_indian_grouping():
    assert [rupees(Decimal(x)) for x in ("0", "999", "1234567.5", "-100000")] == [
        "₹0.00",
        "₹999.00",
        "₹12,34,567.50",
        "-₹1,00,000.00",
    ]


def test_hostile_files_cannot_make_the_work_explode():
    """Every row identical in number, date and tax: without limits this is 400 million comparisons."""
    import time

    n = 20_000
    b = [books("1", taxable=Decimal(i)) for i in range(n)]
    b = [replace(x, igst=Decimal(1800) + Decimal(i % 100) / 1000 + Decimal(i) / 10**9) for i, x in enumerate(b)]
    p = [portal("1")] * n
    start = time.perf_counter()
    items = reconcile(b, p, "2026-11")
    assert time.perf_counter() - start < 30
    assert sum(1 for i in items if i.books) == n


def test_many_bad_gstins_are_not_compared_with_every_supplier():
    import random

    from milaan.synth import make_gstin

    rng = random.Random(3)
    good = [make_gstin(rng) for _ in range(5000)]
    bad = [g[:9] + ("1" if g[9] != "1" else "2") + g[10:] for g in good]
    from milaan.engine import _repair_gstins

    fixes = _repair_gstins([books(gstin=g) for g in bad], [portal(gstin=g) for g in good])
    assert all(fixes[i] == good[i] for i in fixes)
    assert len(fixes) > 4900
