"""Match a purchase register against GSTR-2B.

Pure functions over plain data: no database, no clock, no randomness. The same input always gives the same
answer, and every answer carries the reasons for it, because a partner has to be able to defend a claim.

How it works:
  1. Documents are grouped by supplier PAN, so an invoice booked under a supplier's other state
     registration can still be found.
  2. Within a group, indexes on the invoice number and on (date, tax) produce a short list of candidate
     pairs. Nothing compares every row with every other row.
  3. Each pair is scored on number, GSTIN, tax and date. Pairs are then taken best first, one to one.
  4. Only a narrow set of pairs is claimed without a person. Anything that needs judgement goes to
     review with the reason spelt out.
"""

import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from functools import lru_cache

from .gst import claim_deadline, filing_date, fy_start, is_valid_gstin, pan_of

# Limits that only a broken or hostile file reaches. They keep the work proportional to the number of rows.
MAX_CANDIDATES = 25  # GSTR-2B documents compared with one booking
MAX_PAIRS = 1_000_000  # kept for the final assignment, per run

ZERO = Decimal(0)
HEADS = ("igst", "cgst", "sgst", "cess")

BUCKETS = {
    "claim": "Matched. Claim this credit now.",
    "review": "Probably the same document, but a person must decide.",
    "chase": "In the books, not in GSTR-2B. Ask the supplier to report it.",
    "not_in_books": "In GSTR-2B, not in the books. Find the bill or query the supplier.",
    "blocked": "GSTR-2B marks this credit as not available.",
    "duplicate": "Booked more than once. Reverse the extra entry.",
    "lapsed": "Past the section 16(4) deadline. No credit can be claimed.",
}


class TooManyLookalikes(ValueError):
    """So many documents resemble each other that matching them would mean nothing."""


@dataclass(frozen=True, slots=True)
class Doc:
    source: str  # "books" | "portal"
    period: str  # "YYYY-MM": the month it was booked, or the GSTR-2B it appeared in
    gstin: str
    supplier: str
    doc_type: str  # "INV" | "CN" | "DN"
    number: str
    date: date
    taxable: Decimal
    igst: Decimal = ZERO
    cgst: Decimal = ZERO
    sgst: Decimal = ZERO
    cess: Decimal = ZERO
    itc_available: bool = True
    itc_reason: str = ""
    reverse_charge: bool = False

    @property
    def tax(self) -> Decimal:
        return self.igst + self.cgst + self.sgst + self.cess

    @property
    def credit(self) -> Decimal:
        """Effect on input tax credit: a credit note takes credit away."""
        return -self.tax if self.doc_type == "CN" else self.tax

    @property
    def key(self) -> str:
        """What the document says it is. Survives a re-upload, unlike a row id."""
        return f"{self.gstin}|{self.doc_type}|{self.number.strip().upper()}|{self.date.isoformat()}"


@dataclass(slots=True)
class Item:
    bucket: str
    itc: Decimal
    reasons: list[str]
    action: str
    books: Doc | None = None
    portal: Doc | None = None
    score: int = 0

    @property
    def doc(self) -> Doc:
        return self.portal or self.books

    @property
    def claim_by(self) -> date:
        return claim_deadline(self.doc.date)


@dataclass(frozen=True, slots=True)
class Decision:
    verdict: str  # "same" | "different"
    period: str
    by: str


# Invoice numbers -----------------------------------------------------------------------------------

_TOKEN = re.compile(r"[A-Z]+|\d+")


@dataclass(frozen=True, slots=True)
class Number:
    raw: str
    canonical: str  # letters and digits, without separators, zero padding or financial year
    digits: str  # the same, digits only
    tail: str  # the last group of digits: usually the running serial


@lru_cache
def _financial_year(start: int) -> re.Pattern:
    """2025-26, 25-26, 2025/2026 or 2526, for this financial year and the ones either side of it."""
    years = (f"(?:20)?{y % 100:02d}[-/ ]?(?:20)?{(y + 1) % 100:02d}" for y in (start - 1, start, start + 1))
    return re.compile(rf"(?<!\d)(?:{'|'.join(years)})(?!\d)")


def parse_number(number: str, doc_date: date) -> Number:
    raw = " ".join(number.upper().split())
    stripped = _financial_year(fy_start(doc_date)).sub(" ", raw)
    if not any(c.isdigit() for c in stripped):
        stripped = raw  # "2526" on its own is a serial number, not a financial year
    tokens = [t.lstrip("0") or "0" if t.isdigit() else t for t in _TOKEN.findall(stripped)]
    digits = [t for t in tokens if t.isdigit()]
    # "-" between adjacent digit groups keeps 1/12 and 11/2 apart.
    canonical = re.sub(r"(?<=\d) (?=\d)", "-", " ".join(tokens)).replace(" ", "")
    return Number(raw, canonical or raw, "-".join(digits), digits[-1] if digits else "")


def one_slip_apart(a: str, b: str) -> bool:
    """True if one wrong, missing, extra or swapped-with-its-neighbour character separates a and b."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    i = 0
    while i < min(len(a), len(b)) and a[i] == b[i]:
        i += 1
    if len(a) == len(b):
        swapped = a[i : i + 2] == b[i : i + 2][::-1] and a[i + 2 :] == b[i + 2 :]
        return a[i + 1 :] == b[i + 1 :] or swapped
    longer, shorter = (a, b) if len(a) > len(b) else (b, a)
    return longer[i + 1 :] == shorter[i:]


# Comparing one pair --------------------------------------------------------------------------------

_NUMBER_SCORE = {"exact": 50, "format": 47, "digits": 38, "tail": 28, "slip": 25, "none": 5}


@dataclass(frozen=True, slots=True)
class Pair:
    books: int
    portal: int
    score: int
    auto: bool
    reasons: tuple[str, ...]


def _compare_numbers(b: Number, p: Number) -> str:
    if b.raw == p.raw:
        return "exact"
    if b.canonical == p.canonical:
        return "format"
    if b.digits and b.digits == p.digits:
        return "digits"
    if b.tail and b.tail == p.tail:
        return "tail"
    return "slip" if one_slip_apart(b.canonical, p.canonical) else "none"


def rupees(x: Decimal) -> str:
    """Indian digit grouping: 12,34,567.00."""
    sign, (whole, _, paise) = "-" if x < 0 else "", f"{abs(x):.2f}".partition(".")
    head, last3 = whole[:-3], whole[-3:]
    groups = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return f"{sign}₹{','.join([*groups, last3])}.{paise}"


def _compare(
    b: Doc, p: Doc, bn: Number, pn: Number, tol: Decimal, repaired: bool
) -> tuple[int, bool, list[str]] | None:
    """Score a pair as (score, safe to claim unattended, reasons), or None if it is not worth showing."""
    number = _compare_numbers(bn, pn)
    same_gstin = b.gstin == p.gstin
    heads_agree = all(abs(getattr(b, h) - getattr(p, h)) <= tol for h in HEADS)
    total_agrees = abs(b.tax - p.tax) <= tol
    days = abs((b.date - p.date).days)
    same_fy = fy_start(b.date) == fy_start(p.date)
    swapped = days > 0 and b.date.year == p.date.year and (b.date.day, b.date.month) == (p.date.month, p.date.day)
    strong = number in ("exact", "format")

    plausible = (
        (strong and (same_gstin or total_agrees))
        or (number == "digits" and ((total_agrees and days <= 31) or (same_gstin and days == 0)))
        or (number == "tail" and total_agrees and days <= 3)
        or (number == "slip" and total_agrees and days <= 3)
        or (number == "none" and total_agrees and b.tax > 0 and days == 0)
    )
    if not plausible or (strong and not same_fy and not total_agrees):
        return None

    reasons = []
    if number == "format":
        reasons.append(f"Same number written differently: {b.number} in the books, {p.number} in GSTR-2B")
    elif number in ("digits", "tail"):
        part = "digits" if number == "digits" else "last group of digits"
        reasons.append(f"Number agrees only in its {part}: {b.number} in the books, {p.number} in GSTR-2B")
    elif number == "slip":
        reasons.append(f"Number is one keystroke apart: {b.number} in the books, {p.number} in GSTR-2B")
    elif number == "none":
        reasons.append(f"Same date and tax, different number: {b.number} in the books, {p.number} in GSTR-2B")
    if repaired:
        reasons.append(f"GSTIN in the books ({b.gstin}) fails its check digit; the supplier's is {p.gstin}")
    elif not same_gstin:
        reasons.append(f"Booked under {b.gstin}, but the supplier reported it from {p.gstin} (same PAN)")
    if not total_agrees:
        more = "more" if b.tax > p.tax else "less"
        reasons.append(f"Books show {rupees(abs(b.tax - p.tax))} {more} tax than GSTR-2B")
    elif not heads_agree:
        reasons.append("Total tax agrees but the split between IGST, CGST and SGST does not")
    if not same_fy:
        reasons.append(f"Dates fall in different financial years: {b.date:%d-%m-%Y} and {p.date:%d-%m-%Y}")
    elif swapped:
        reasons.append(f"Day and month are swapped in the books: {b.date:%d-%m-%Y}, should be {p.date:%d-%m-%Y}")
    elif days:
        reasons.append(f"Dates differ: {b.date:%d-%m-%Y} in the books, {p.date:%d-%m-%Y} in GSTR-2B")

    score = _NUMBER_SCORE[number] + (20 if same_gstin else 8)
    score += 20 if heads_agree else 12 if total_agrees else 0
    score += 10 if days == 0 else 8 if days <= 3 else 5 if days <= 31 else 2 if same_fy else 0
    near = days <= 31 or swapped
    auto = same_gstin and same_fy and heads_agree and ((strong and near) or (number == "digits" and days <= 3))
    return score, auto, reasons


# Matching ------------------------------------------------------------------------------------------


def _repair_gstins(books: list[Doc], portal: list[Doc]) -> dict[int, str]:
    """For a booked GSTIN that fails its check digit, find the one portal supplier it is a slip away from."""
    known = {p.gstin for p in portal}
    # One slip changes the first seven characters or the last seven, never both (the eighth is in neither).
    halves: dict[tuple[str, str], list[str]] = defaultdict(list)
    for g in sorted(known):
        halves["first", g[:7]].append(g)
        halves["last", g[8:]].append(g)
    fixes: dict[str, str | None] = {}
    out = {}
    for i, b in enumerate(books):
        if b.gstin in known or is_valid_gstin(b.gstin):
            continue
        if b.gstin not in fixes:
            alike = [*halves.get(("first", b.gstin[:7]), ()), *halves.get(("last", b.gstin[8:]), ())]
            near = {g for g in alike if one_slip_apart(b.gstin, g)} if len(alike) <= 1000 else set()
            fixes[b.gstin] = near.pop() if len(near) == 1 else None
        if fixes[b.gstin]:
            out[i] = fixes[b.gstin]
    return out


def _candidates(
    books: list[Doc], portal: list[Doc], live: Iterable[int], tol: Decimal, refused: set[tuple[str, str]]
) -> list[Pair]:
    repaired = _repair_gstins(books, portal)
    book_numbers = {i: parse_number(books[i].number, books[i].date) for i in live}
    portal_numbers = [parse_number(p.number, p.date) for p in portal]

    index: dict[tuple, list[int]] = defaultdict(list)
    for j, p in enumerate(portal):
        block, n = (pan_of(p.gstin), p.doc_type), portal_numbers[j]
        index[(*block, "canonical", n.canonical)].append(j)
        index[(*block, "digits", n.digits)].append(j)
        index[(*block, "tax", p.date, int(p.tax))].append(j)

    pairs = []
    reach = int(tol) + 1
    for i in live:
        b, n = books[i], book_numbers[i]
        block = (pan_of(repaired.get(i, b.gstin)), b.doc_type)
        # The likeliest places first, because the list is cut off at MAX_CANDIDATES.
        keys = [(*block, "canonical", n.canonical)]
        if n.digits:
            keys.append((*block, "digits", n.digits))
        for day in (0, -1, 1, -2, 2, -3, 3):
            for rupee in range(-reach, reach + 1):
                keys.append((*block, "tax", b.date + timedelta(day), int(b.tax) + rupee))
        found: dict[int, None] = {}  # used as an ordered set
        for key in keys:
            for j in index.get(key, ()):
                if len(found) >= MAX_CANDIDATES:
                    break
                found[j] = None
        for j in found:
            if (b.key, portal[j].key) in refused:
                continue
            result = _compare(b, portal[j], n, portal_numbers[j], tol, i in repaired)
            if result:
                pairs.append(Pair(i, j, result[0], result[1], tuple(result[2])))
        if len(pairs) > MAX_PAIRS:
            raise TooManyLookalikes("Too many invoices look alike. Check the files for repeated rows.")
    return pairs


def _assign(pairs: list[Pair], books: list[Doc], portal: list[Doc]) -> list[Pair]:
    """Take pairs best first, one to one. A near-tie for either document is never claimed unattended."""

    def rank(x: Pair):
        b, p = books[x.books], portal[x.portal]
        return (-x.score, abs((b.date - p.date).days), abs(b.tax - p.tax), b.period, x.books, x.portal)

    by_book, by_portal = defaultdict(list), defaultdict(list)
    for x in pairs:
        by_book[x.books].append(x)
        by_portal[x.portal].append(x)

    used_b, used_p, chosen = set(), set(), []
    for x in sorted(pairs, key=rank):
        if x.books in used_b or x.portal in used_p:
            continue
        rivals = sum(
            1
            for y in (*by_book[x.books], *by_portal[x.portal])
            if y is not x and y.books not in used_b and y.portal not in used_p and y.score >= x.score - 3
        )
        if rivals:
            note = f"{rivals} other document{'s fit' if rivals > 1 else ' fits'} almost as well"
            x = Pair(x.books, x.portal, x.score, False, (*x.reasons, note))
        used_b.add(x.books)
        used_p.add(x.portal)
        chosen.append(x)
    return chosen


def _booking(b: Doc) -> tuple:
    return b.gstin, b.doc_type, parse_number(b.number, b.date).canonical, fy_start(b.date)


def _find_duplicates(books: list[Doc]) -> dict[int, int]:
    """Map each repeated booking to the entry it repeats: same supplier, number, year and tax."""
    first, repeats = {}, {}
    for i in sorted(range(len(books)), key=lambda i: (books[i].period, i)):
        k = (*_booking(books[i]), books[i].tax)
        if k in first:
            repeats[i] = first[k]
        else:
            first[k] = i
    return repeats


def _ims(doc: Doc, action: str) -> str:
    """What to do on the portal's Invoice Management System. Rejecting is always left to a person."""
    if action == "hold" and doc.doc_type == "CN":
        return "Check with the supplier before filing; the portal may not let a credit note stay pending"
    return {"accept": "Accept in IMS", "hold": "Keep pending in IMS until settled"}[action]


def reconcile(
    books: list[Doc],
    portal: list[Doc],
    period: str,
    tolerance: Decimal = Decimal(1),
    decisions: dict[tuple[str, str], Decision] | None = None,
) -> list[Item]:
    """Reconcile everything up to `period` and return what matters for that month's GSTR-3B.

    `books` and `portal` hold this month and earlier ones: a supplier who files late shows up in a later
    GSTR-2B, so open invoices have to be carried forward. Pairs already settled in an earlier month are
    left out of the result.
    """
    decisions = decisions or {}
    filed_on = filing_date(period)
    items: list[Item] = []

    duplicates = _find_duplicates(books)
    for i, original in duplicates.items():
        if books[i].period == period:
            first = books[original]
            why = f"Already booked as {first.number} dated {first.date:%d-%m-%Y} in {first.period}"
            items.append(Item("duplicate", books[i].credit, [why], "Reverse this entry in the books", books[i]))

    live = [i for i in range(len(books)) if i not in duplicates]

    # Pairs a person has confirmed are fixed first; pairs a person has refused are never offered again.
    book_at, portal_at = {books[i].key: i for i in live}, {p.key: j for j, p in enumerate(portal)}
    settled: list[tuple[Pair, Decision | None]] = []
    used_b, used_p = set(), set()
    for (bk, pk), d in decisions.items():
        i, j = book_at.get(bk), portal_at.get(pk)
        if d.verdict == "same" and i is not None and j is not None and i not in used_b and j not in used_p:
            settled.append((Pair(i, j, 100, True, (f"Confirmed by {d.by}",)), d))
            used_b.add(i)
            used_p.add(j)

    refused = {k for k, d in decisions.items() if d.verdict == "different"}
    open_books = [i for i in live if i not in used_b]
    pairs = [x for x in _candidates(books, portal, open_books, tolerance, refused) if x.portal not in used_p]
    settled += [(x, None) for x in _assign(pairs, books, portal)]

    for x, decision in settled:
        used_b.add(x.books)
        used_p.add(x.portal)
        item = _paired_item(books[x.books], portal[x.portal], x, decision, period, filed_on)
        if item:
            items.append(item)

    entries = Counter(_booking(books[i]) for i in live)
    for i in live:
        if i not in used_b:
            items.append(_unpaired_books(books[i], filed_on, rebooked=entries[_booking(books[i])] > 1))
    items += [_unpaired_portal(p, filed_on) for j, p in enumerate(portal) if j not in used_p]
    return items


def _paired_item(b: Doc, p: Doc, x: Pair, decision: Decision | None, period: str, filed_on: date) -> Item | None:
    reasons = list(x.reasons)
    # Credit belongs to the month both sides exist, or the month a person confirmed the pair.
    claim_period = max(b.period, p.period, decision.period if decision else "")
    # Never claim more than the books or GSTR-2B supports.
    credit = min(b.credit, p.credit)

    if not p.itc_available:
        if p.period != period:
            return None
        return Item(
            "blocked",
            credit,
            [p.itc_reason or "Marked not available in GSTR-2B", *reasons],
            "Do not claim; check the reason with the supplier",
            b,
            p,
            x.score,
        )
    if not x.auto or (p.reverse_charge and not decision):
        if p.reverse_charge:
            reasons.insert(0, "Reverse charge: pay the tax in cash first, then claim it")
        if filed_on > claim_deadline(p.date):
            return _lapsed(credit, reasons, b, p, x.score)
        return Item("review", credit, reasons, _ims(p, "hold"), b, p, x.score)
    if claim_period != period:
        return None
    if filed_on > claim_deadline(p.date):
        return _lapsed(credit, reasons, b, p, x.score)
    if b.period != p.period:
        reasons.append(f"Booked in {b.period}, reported in the {p.period} GSTR-2B")
    return Item("claim", credit, reasons, _ims(p, "accept"), b, p, x.score)


def _lapsed(credit: Decimal, reasons: list[str], b: Doc | None, p: Doc | None, score: int = 0) -> Item:
    deadline = claim_deadline((p or b).date)
    why = f"The last day to claim was {deadline:%d-%m-%Y} (section 16(4))"
    return Item("lapsed", credit, [why, *reasons], "Write off the credit or take advice", b, p, score)


def _unpaired_books(b: Doc, filed_on: date, rebooked: bool) -> Item:
    if b.doc_type == "CN":
        return Item(
            "review",
            b.credit,
            ["Credit note booked, but the supplier has not reported it"],
            "Reduce the credit claimed even though GSTR-2B does not show it",
            b,
        )
    if filed_on > claim_deadline(b.date):
        return _lapsed(b.credit, ["Never appeared in GSTR-2B"], b, None)
    if rebooked:
        return Item(
            "review",
            b.credit,
            ["This number is booked more than once with different tax"],
            "Find out which entry is right before claiming or chasing",
            b,
        )
    why = [f"Not in any GSTR-2B up to now; booked in {b.period}"]
    if not is_valid_gstin(b.gstin):
        why.append(f"GSTIN {b.gstin} fails its check digit: correct it in the books before chasing anyone")
    return Item("chase", b.credit, why, "Ask the supplier to report it in GSTR-1", b)


def _unpaired_portal(p: Doc, filed_on: date) -> Item:
    if not p.itc_available:
        return Item(
            "blocked",
            p.credit,
            [p.itc_reason or "Marked not available in GSTR-2B", "Not in the books"],
            "Do not claim",
            portal=p,
        )
    if p.doc_type == "CN":
        return Item(
            "not_in_books",
            p.credit,
            ["The supplier has reduced your credit with a credit note you have not booked"],
            _ims(p, "hold"),
            portal=p,
        )
    if filed_on > claim_deadline(p.date):
        return _lapsed(p.credit, ["Never booked"], None, p)
    return Item(
        "not_in_books", p.credit, [f"Reported in the {p.period} GSTR-2B, never booked"], _ims(p, "hold"), portal=p
    )


def summarise(items: list[Item]) -> dict:
    counts = Counter(i.bucket for i in items)
    totals: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for i in items:
        totals[i.bucket] += i.itc
    return {b: {"count": counts[b], "itc": str(totals[b].quantize(Decimal("0.01")))} for b in BUCKETS}
