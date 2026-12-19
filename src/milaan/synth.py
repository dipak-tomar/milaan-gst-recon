"""Synthetic purchase data with a known right answer, for the demo and the evaluation.

Every company, GSTIN and amount is invented. The GSTINs have valid check digits but made-up PANs. How often
each kind of mistake happens is an assumption, not a measurement of real books.
"""

import csv
import io
import json
import random
import string
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal

from .engine import Doc
from .gst import fy_start, gstin_check_digit, shift_period

# (kind, share of invoices)
MIX = [
    ("clean", 58.0),
    ("reformatted", 15.0),  # the same number, typed the way the accountant likes it
    ("serial_only", 3.0),  # only the running serial was typed
    ("typo", 3.0),
    ("two_typos", 0.5),
    ("rounded", 3.0),  # tax off by under a rupee
    ("wrong_amount", 2.5),
    ("wrong_heads", 1.0),  # IGST booked as CGST + SGST
    ("other_state", 1.5),  # booked under the supplier's other registration
    ("gstin_typo", 1.0),
    ("date_swapped", 0.5),  # 04-11 typed as 11-04
    ("compound", 2.0),  # two different mistakes on one invoice
    ("late", 3.0),  # reported by the supplier one month later
    ("unreported", 3.0),  # never reported by the supplier
    ("unbooked", 2.0),  # reported, never booked
    ("blocked", 1.0),  # reported, credit not available
]

_FIRST = [
    "Aravalli",
    "Bluepeak",
    "Chandrika",
    "Deccan",
    "Eastgate",
    "Falguni",
    "Gomti",
    "Himalay",
    "Indus",
    "Jyoti",
    "Kaveri",
    "Lakeview",
    "Malwa",
    "Narmada",
    "Orchid",
    "Pinnacle",
    "Rohini",
    "Sahyadri",
    "Tapti",
    "Vindhya",
]
_SECOND = ["Packaging", "Steels", "Logistics", "Polymers", "Electricals", "Traders", "Papers", "Chemicals", "Textiles",
           "Hardware", "Printers", "Foods", "Tools", "Cables", "Ceramics"]  # fmt: skip
_STATES = ["07", "09", "24", "27", "29", "33", "06", "19"]


@dataclass(frozen=True, slots=True)
class Supplier:
    name: str
    gstin: str
    other_gstin: str  # the same PAN registered in another state
    style: int
    monthly_rent: Decimal | None  # bills the same amount every month
    prices: tuple[Decimal, ...]  # sells at a few fixed prices and bills several times on the same day
    two_series: bool  # runs two invoice books, A and B, whose serials overlap


@dataclass(frozen=True, slots=True)
class Case:
    """One real-world transaction, as each side recorded it."""

    kind: str
    books: Doc | None
    portal: Doc | None


def make_gstin(rng: random.Random, state: str | None = None, pan: str | None = None) -> str:
    letters = string.ascii_uppercase
    pan = pan or (
        "".join(rng.choices(letters, k=3)) + rng.choice("CFP") + rng.choice(letters)
        + f"{rng.randrange(10000):04d}" + rng.choice(letters)
    )  # fmt: skip
    body = f"{state or rng.choice(_STATES)}{pan}1Z"
    return body + gstin_check_digit(body)


def _number(style: int, serial: int, d: date) -> str:
    y = fy_start(d)
    return [
        f"INV/{y}-{(y + 1) % 100:02d}/{serial:04d}",
        f"{y % 100:02d}-{(y + 1) % 100:02d}/{serial:05d}",
        f"GST-{serial:06d}",
        f"DL/{y % 100:02d}{(y + 1) % 100:02d}/{serial}",
        f"{serial}",
        f"TX{y % 100:02d}{d.month:02d}{serial:04d}",
        f"B/{d.month:02d}/{serial:03d}",
    ][style]


def _reformat(rng: random.Random, number: str, d: date) -> str:
    y = fy_start(d)
    options = [
        number.replace("/", "-"),
        number.replace("/", " ").replace("-", " "),
        number.lower(),
        number.replace(f"{y}-{(y + 1) % 100:02d}", f"{y % 100:02d}-{(y + 1) % 100:02d}"),
        number.replace(f"/{y}-{(y + 1) % 100:02d}", "").replace(f"{y % 100:02d}-{(y + 1) % 100:02d}/", ""),
        number.replace("/000", "/").replace("/00", "/").replace("-000", "-"),
    ]
    changed = [o for o in options if o != number]
    return rng.choice(changed) if changed else f"INV {number}"


def _slip(rng: random.Random, text: str) -> str:
    spots = [i for i, c in enumerate(text) if c.isdigit()]
    i = rng.choice(spots)
    wrong = rng.choice([c for c in string.digits if c != text[i]])
    return text[:i] + wrong + text[i + 1 :]


def make_suppliers(rng: random.Random, count: int) -> list[Supplier]:
    out = []
    for n in range(count):
        gstin = make_gstin(rng)
        state = rng.choice([s for s in _STATES if s != gstin[:2]])
        rent = Decimal(rng.randrange(8, 120) * 500) if rng.random() < 0.15 else None
        fixed = not rent and rng.random() < 0.2
        prices = tuple(Decimal(rng.randrange(10, 400) * 50) for _ in range(2)) if fixed else ()
        name = f"{_FIRST[n % len(_FIRST)]} {_SECOND[rng.randrange(len(_SECOND))]}"
        out.append(Supplier(name, gstin, make_gstin(rng, state, gstin[2:12]), rng.randrange(7), rent, prices,
                            rng.random() < 0.15))  # fmt: skip
    return out


def make_cases(
    seed: int, invoices: int, periods: list[str], client_state: str = "27", suppliers: int | None = None
) -> list[Case]:
    rng = random.Random(seed)
    people = make_suppliers(rng, suppliers or max(8, invoices // 25))
    serials = {s.gstin: rng.randrange(1, 900) for s in people}
    kinds, weights = zip(*MIX, strict=True)
    cases: list[Case] = []

    rents = [(p, s) for p in periods for s in people if s.monthly_rent]
    plan = rents + [(rng.choice(periods), rng.choice(people)) for _ in range(max(0, invoices - len(rents)))]
    for period, s in plan:
        day = rng.choice([4, 14, 24]) if s.prices else rng.randrange(28)
        d = date(int(period[:4]), int(period[5:]), 1) + timedelta(day)
        book = rng.choice("AB") if s.two_series else ""
        serials[s.gstin + book] = serials.get(s.gstin + book, serials[s.gstin]) + rng.randrange(1, 4)
        price = s.monthly_rent or (rng.choice(s.prices) if s.prices else None)
        taxable = price or Decimal(rng.randrange(20_000, 40_000_000)) / 100
        rate = 18 if price else rng.choice([5, 18, 18, 18, 40])
        tax = (taxable * rate / 100).quantize(Decimal("0.01"))
        half = (tax / 2).quantize(Decimal("0.01"))
        local = s.gstin[:2] == client_state
        heads = {"cgst": half, "sgst": half} if local else {"igst": tax}
        is_note = rng.random() < 0.04
        number = ("CN" if is_note else "") + book + _number(s.style, serials[s.gstin + book], d)
        portal = Doc("portal", period, s.gstin, s.name, "CN" if is_note else "INV", number, d, taxable, **heads)
        kind = rng.choices(kinds, weights)[0]
        cases.append(_record(rng, kind, portal, s))

    # Booking the same bill twice, sometimes a month later and typed differently.
    for c in rng.sample([c for c in cases if c.kind == "clean"], k=len(cases) // 100):
        later = rng.choice([p for p in periods if p >= c.books.period])
        again = replace(c.books, period=later, number=rng.choice([c.books.number, c.books.number.lower()]))
        cases.append(Case("duplicate", again, None))
    return cases


def _record(rng: random.Random, kind: str, portal: Doc, s: Supplier) -> Case:
    if kind == "compound":
        number = _record(rng, rng.choice(["reformatted", "serial_only", "typo"]), portal, s).books.number
        other = _record(rng, rng.choice(["wrong_amount", "rounded", "other_state", "date_swapped"]), portal, s)
        return Case(kind, replace(other.books, number=number), portal)

    books = replace(portal, source="books")
    if kind == "reformatted":
        books = replace(books, number=_reformat(rng, portal.number, portal.date))
    elif kind == "serial_only":
        digits = "".join(c if c.isdigit() else " " for c in portal.number).split()
        books = replace(books, number=str(int(digits[-1])))
    elif kind == "typo":
        books = replace(books, number=_slip(rng, portal.number))
    elif kind == "two_typos":
        books = replace(books, number=_slip(rng, _slip(rng, portal.number)))
    elif kind == "rounded":
        head = "igst" if portal.igst else "cgst"
        books = replace(books, **{head: getattr(portal, head).quantize(Decimal(1))})
    elif kind == "wrong_amount":
        factor = Decimal(rng.choice(["0.9", "1.1", "0.5", "1.28"]))
        books = replace(books, **{h: (getattr(portal, h) * factor).quantize(Decimal("0.01"))
                                  for h in ("taxable", "igst", "cgst", "sgst")})  # fmt: skip
    elif kind == "wrong_heads":
        half = (portal.tax / 2).quantize(Decimal("0.01"))
        swapped = {"igst": Decimal(0), "cgst": half, "sgst": half} if portal.igst else {
            "igst": portal.tax, "cgst": Decimal(0), "sgst": Decimal(0)}  # fmt: skip
        books = replace(books, **swapped)
    elif kind == "other_state":
        books = replace(books, gstin=s.other_gstin)
    elif kind == "gstin_typo":
        i = rng.choice([7, 8, 9, 10])  # one of the PAN's four digits
        wrong = rng.choice([c for c in string.digits if c != portal.gstin[i]])
        books = replace(books, gstin=portal.gstin[:i] + wrong + portal.gstin[i + 1 :])
    elif kind == "date_swapped" and portal.date.day <= 12:
        books = replace(books, date=date(portal.date.year, portal.date.day, portal.date.month))
    elif kind == "late":
        portal = replace(portal, period=shift_period(portal.period, 1))
    elif kind == "unreported":
        return Case(kind, books, None)
    elif kind == "unbooked":
        return Case(kind, None, portal)
    elif kind == "blocked":
        portal = replace(portal, itc_available=False, itc_reason="The supplier filed after the section 16(4) cut-off")
    return Case(kind, books, portal)


# Files in the formats the app reads ------------------------------------------------------------------


def gstr2b_json(docs: list[Doc], client_gstin: str, period: str) -> bytes:
    """The layout the GST portal uses for a GSTR-2B download."""
    following = shift_period(period, 1)
    sections: dict[str, dict[str, dict]] = {"b2b": {}, "cdnr": {}}
    for d in docs:
        section, list_key, number_key = ("b2b", "inv", "inum") if d.doc_type == "INV" else ("cdnr", "nt", "ntnum")
        supplier = sections[section].setdefault(d.gstin, {
            "ctin": d.gstin, "trdnm": d.supplier, "supfildt": f"11-{following[5:]}-{following[:4]}",
            "supprd": period[5:] + period[:4], list_key: []})  # fmt: skip
        supplier[list_key].append({
            number_key: d.number, "typ": "R" if d.doc_type == "INV" else d.doc_type[0], "dt": f"{d.date:%d-%m-%Y}",
            "val": float(d.taxable + d.tax), "txval": float(d.taxable), "igst": float(d.igst), "cgst": float(d.cgst),
            "sgst": float(d.sgst), "cess": float(d.cess), "pos": client_gstin[:2], "rev": "Y" if d.reverse_charge else "N",  # noqa: E501
            "itcavl": "Y" if d.itc_available else "N", "rsn": "" if d.itc_available else "C"})  # fmt: skip
    body = {"gstin": client_gstin, "rtnprd": period[5:] + period[:4], "version": "1.0",
            "gendt": f"14-{following[5:]}-{following[:4]}",
            "docdata": {k: list(v.values()) for k, v in sections.items()}}  # fmt: skip
    return json.dumps({"data": body}, indent=1).encode()


def register_csv(docs: list[Doc], company: str, period: str) -> bytes:
    """Laid out like an accounting package's export: title lines first, then headings, then a total."""
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow([company])
    w.writerow([f"Purchase Register for {period}"])
    w.writerow(["Date", "Particulars", "GSTIN/UIN", "Vch Type", "Vch No.", "Supplier Invoice No.", "Taxable Value",
                "Integrated Tax", "Central Tax", "State Tax", "Cess"])  # fmt: skip
    for n, d in enumerate(docs, start=1):
        kind = "Credit Note" if d.doc_type == "CN" else "Purchase"
        w.writerow(
            [f"{d.date:%d-%m-%Y}", d.supplier, d.gstin, kind, n, d.number, d.taxable, d.igst, d.cgst, d.sgst, d.cess]
        )
    w.writerow(["", "Grand Total", "", "", "", "", sum(d.taxable for d in docs)])
    return out.getvalue().encode()


def describe(cases: list[Case]) -> dict[str, int]:
    return dict(Counter(c.kind for c in cases).most_common())
