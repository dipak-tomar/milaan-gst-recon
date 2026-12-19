"""Measure the matching engine on synthetic data where the right answer is known.

    uv run python eval/run_eval.py            print the tables
    uv run python eval/run_eval.py --write    also save them to eval/RESULTS.md

The comparison is what a spreadsheet does: VLOOKUP on supplier GSTIN + invoice number, then check the tax.
Thresholds in the engine were set while looking at seeds 1-5; the tables use seeds 101-120.
"""

import statistics
import sys
import time
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from milaan.engine import reconcile
from milaan.synth import MIX, make_cases

PERIODS = ["2026-08", "2026-09", "2026-10", "2026-11"]
SEEDS = range(101, 121)
INVOICES = 1000


def spreadsheet(books, portal):
    """VLOOKUP: exact GSTIN and number (spreadsheets ignore case), tax within one rupee."""
    sheet = {}
    for p in portal:
        sheet.setdefault((p.gstin, p.number.upper()), p)
    for b in books:
        p = sheet.get((b.gstin, b.number.upper()))
        if p and abs(p.tax - b.tax) <= 1 and p.itc_available:
            yield b, p


def milaan(books, portal):
    """Every pair the engine claims in any month, and every pair it sends to a person in the last one."""
    claimed, review = [], []
    for period in PERIODS:
        items = reconcile([b for b in books if b.period <= period], [p for p in portal if p.period <= period], period)
        claimed += [(i.books, i.portal) for i in items if i.bucket == "claim"]
        if period == PERIODS[-1]:
            review = [(i.books, i.portal) for i in items if i.bucket == "review" and i.books and i.portal]
    return claimed, review


def measure(seeds):
    stats = defaultdict(lambda: defaultdict(Decimal))
    kinds = defaultdict(lambda: defaultdict(int))
    for seed in seeds:
        # A supplier that files late can land after the last month; keep only what November can see.
        cases = [c for c in make_cases(seed, INVOICES, PERIODS) if not c.portal or c.portal.period <= PERIODS[-1]]
        books, portal = [c.books for c in cases if c.books], [c.portal for c in cases if c.portal]
        truth = {(id(c.books), id(c.portal)): c for c in cases if c.books and c.portal and c.portal.itc_available}
        claimed, review = milaan(books, portal)
        for name, pairs in (("VLOOKUP", list(spreadsheet(books, portal))), ("claimed", claimed), ("review", review)):
            s = stats[name]
            for b, p in pairs:
                case = truth.get((id(b), id(p)))
                s["pairs"] += 1
                s["right"] += case is not None
                s["wrong_rupees"] += 0 if case else abs(min(b.tax, p.tax))
                if case:
                    kinds[case.kind][name] += 1
        for case in truth.values():
            kinds[case.kind]["total"] += 1
            stats["truth"]["pairs"] += 1
    return stats, kinds


def report() -> str:
    stats, kinds = measure(SEEDS)
    total = stats["truth"]["pairs"]
    out = [f"{len(SEEDS)} data sets of about {INVOICES:,} invoices over {len(PERIODS)} months, "
           f"{total:,} true pairs with credit available.\n",
           "| | Pairs | Correct | Precision | Recall | Tax on wrong pairs |", "|---|---|---|---|---|---|"]  # fmt: skip
    for name, label in (("VLOOKUP", "VLOOKUP on GSTIN + number"), ("claimed", "Milaan, claimed unattended"),
                        ("review", "Milaan, sent to a person")):  # fmt: skip
        s = stats[name]
        out.append(f"| {label} | {s['pairs']:,} | {s['right']:,} | {s['right'] / s['pairs']:.4f} "
                   f"| {s['right'] / total:.4f} | ₹{s['wrong_rupees']:,.0f} |")  # fmt: skip
    found = stats["claimed"]["right"] + stats["review"]["right"]
    out += [f"\nClaimed or put in front of a person: {found / total:.4f} of true pairs.\n",
            "| What went wrong in the books | True pairs | VLOOKUP | Claimed | Review | Missed |", "|---|---|---|---|---|---|"]  # fmt: skip  # noqa: E501
    for kind, _ in MIX:
        k = kinds[kind]
        if k["total"]:
            missed = k["total"] - k["claimed"] - k["review"]
            out.append(f"| {kind} | {k['total']} | {k['VLOOKUP']} | {k['claimed']} | {k['review']} | {missed} |")
    return "\n".join(out)


def timing(repeats: int = 5) -> str:
    out = ["| Books rows | GSTR-2B rows | Median | Range |", "|---|---|---|---|"]
    for n in (1_000, 10_000, 50_000):
        cases = make_cases(7, n, PERIODS)
        books, portal = [c.books for c in cases if c.books], [c.portal for c in cases if c.portal]
        times = []
        for _ in range(repeats):
            start = time.perf_counter()
            reconcile(books, portal, PERIODS[-1])
            times.append(time.perf_counter() - start)
        spread = f"{min(times):.2f} to {max(times):.2f} s"
        out.append(f"| {len(books):,} | {len(portal):,} | {statistics.median(times):.2f} s | {spread} |")
    return "\n".join(out)


if __name__ == "__main__":
    if "--dev" in sys.argv:
        stats, kinds = measure(range(1, 6))
        print({k: dict(v) for k, v in stats.items()})
        print({k: dict(v) for k, v in kinds.items()})
        sys.exit()
    machine = "Engine time, one process, five runs each, on an Apple M1 Pro laptop in normal use:"
    text = f"{report()}\n\n{machine}\n\n{timing()}\n"
    print(text)
    if "--write" in sys.argv:
        path = Path(__file__).with_name("RESULTS.md")
        head = path.read_text().split("<!-- generated -->")[0] if path.exists() else "# Evaluation\n\n"
        path.write_text(f"{head}<!-- generated -->\n\n{text}")
