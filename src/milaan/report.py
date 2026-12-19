"""What leaves the app: the Excel working paper and the message to each supplier."""

import io
from collections import defaultdict
from datetime import date
from decimal import Decimal

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .engine import BUCKETS, rupees

TITLES = {
    "claim": "To claim", "review": "To review", "chase": "Chase suppliers", "not_in_books": "Not in books",
    "blocked": "Blocked", "duplicate": "Booked twice", "lapsed": "Lapsed",
}  # fmt: skip


def chase_list(items: list[dict], client_name: str, client_gstin: str) -> list[dict]:
    """Group unreported invoices by supplier, largest credit first, with a message ready to send."""
    by_supplier = defaultdict(list)
    for item in items:
        by_supplier[item["gstin"]].append(item)
    out = []
    for gstin, rows in by_supplier.items():
        total = sum((Decimal(r["itc"]) for r in rows), Decimal(0))
        rows.sort(key=lambda r: r["books"]["date"])
        out.append({
            "gstin": gstin,
            "supplier": rows[0]["supplier"],
            "invoices": len(rows),
            "itc": str(total),
            "claim_by": min(r["claim_by"] for r in rows),
            "message": _message(rows, total, client_name, client_gstin),
        })  # fmt: skip
    return sorted(out, key=lambda s: (-Decimal(s["itc"]), s["gstin"]))


def _message(rows: list[dict], total: Decimal, client_name: str, client_gstin: str) -> str:
    lines = [
        f"{r['books']['number']} dated {date.fromisoformat(r['books']['date']):%d-%m-%Y}, GST {rupees(Decimal(r['itc']))}"  # noqa: E501
        for r in rows
    ]
    these = "this invoice" if len(rows) == 1 else f"these {len(rows)} invoices"
    last = min(r["claim_by"] for r in rows)
    return (
        f"Dear {rows[0]['supplier']},\n\n"
        f"We have booked {these} from you, but GSTR-2B for {client_name} (GSTIN {client_gstin}) does not show "
        f"{'it' if len(rows) == 1 else 'them'}:\n\n" + "\n".join(lines) + f"\n\nTotal GST: {rupees(total)}\n\n"
        f"Please report {'it' if len(rows) == 1 else 'them'} in your next GSTR-1 against the GSTIN above, or tell us "
        f"if you already have. We cannot take this credit after {last:%d-%m-%Y}."
    )


_HEAD = ("Supplier", "GSTIN", "Credit", "Why", "What to do", "Claim by", "Match score",
         "Books number", "Books date", "Books taxable", "Books tax", "Books month",
         "2B number", "2B date", "2B taxable", "2B tax", "2B month")  # fmt: skip
_WIDTHS = (28, 18, 14, 60, 40, 12, 12, 22, 12, 14, 14, 12, 22, 12, 14, 14, 12)


def _side(doc: dict | None) -> tuple:
    if not doc:
        return (None,) * 5
    tax = sum((Decimal(doc[h]) for h in ("igst", "cgst", "sgst", "cess")), Decimal(0))
    return doc["number"], date.fromisoformat(doc["date"]), Decimal(doc["taxable"]), tax, doc["period"]


def _append(sheet, values: tuple) -> None:
    sheet.append(values)
    for cell in sheet[sheet.max_row]:
        if cell.data_type == "f":  # a supplier named "=HYPERLINK(...)" must stay text
            cell.data_type = "s"


def working_paper(client: dict, run: dict, items: list[dict]) -> bytes:
    """One sheet per bucket, laid out for a reviewer who lives in Excel."""
    book = openpyxl.Workbook()
    front = book.active
    front.title = "Summary"
    _append(front, (client["name"], client["gstin"]))
    _append(front, ("Return period", run["period"]))
    _append(front, ("Prepared", run["finished_at"].replace(tzinfo=None)))
    front.append(())
    front.append(("Result", "Documents", "Credit", "Meaning"))
    for bucket, title in TITLES.items():
        s = run["summary"][bucket]
        front.append((title, s["count"], Decimal(s["itc"]), BUCKETS[bucket]))
    for column, width in zip("ABCD", (24, 18, 18, 70), strict=True):
        front.column_dimensions[column].width = width

    grouped = defaultdict(list)
    for item in items:
        grouped[item["bucket"]].append(item)
    for bucket, title in TITLES.items():
        sheet = book.create_sheet(title)
        sheet.append(_HEAD)
        for i in grouped[bucket]:
            _append(sheet, (i["supplier"], i["gstin"], Decimal(i["itc"]), "\n".join(i["reasons"]), i["action"], i["claim_by"],  # noqa: E501
                            i["score"] or None, *_side(i["books"]), *_side(i["portal"])))  # fmt: skip
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for n, width in enumerate(_WIDTHS, start=1):
            sheet.column_dimensions[get_column_letter(n)].width = width
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="7A1F2B")
        for row in sheet.iter_rows(min_row=2, min_col=4, max_col=5):
            for cell in row:
                cell.alignment = Alignment(wrap_text=True, vertical="top")
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()
