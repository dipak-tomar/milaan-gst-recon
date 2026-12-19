"""Read the two files an accountant already has: the portal's GSTR-2B JSON and a purchase register export.

Nothing is dropped quietly. Whatever cannot be used comes back as a warning naming the row and the reason.
"""

import csv
import io
import json
import re
import zipfile
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from itertools import islice

import openpyxl

from .engine import Doc
from .gst import is_valid_gstin

MAX_ROWS = 50_000
MAX_COLUMNS = 100
MAX_LINE = 64 * 1024
# An .xlsx is a zip file, and a small one can unpack to gigabytes. 50,000 real rows need about 40 MB.
MAX_UNZIPPED = 60 * 1024 * 1024
MAX_SHARED_STRINGS = 20 * 1024 * 1024  # openpyxl keeps all of this part in memory


class FileError(ValueError):
    """The file cannot be used. The message is shown to the person who uploaded it."""


@dataclass(slots=True)
class Parsed:
    docs: list[Doc]
    warnings: list[str] = field(default_factory=list)


def _amount(value) -> Decimal:
    if value is None or value == "":
        return Decimal(0)
    text = re.sub(r"[₹,\s]|(?i:rs\.?|inr|dr\.?|cr\.?)", "", str(value))
    if text in ("", "-"):
        return Decimal(0)
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1]
    number = Decimal(text)
    if not number.is_finite() or abs(number) >= 10**13:
        raise InvalidOperation
    return number.quantize(Decimal("0.01"))


_DATE_FORMATS = (
    "%d-%m-%Y",
    "%d/%m/%Y",
    "%d.%m.%Y",
    "%Y-%m-%d",
    "%d-%b-%Y",
    "%d-%b-%y",
    "%d %b %Y",
    "%d-%m-%y",
    "%d/%m/%y",
)


def _date(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"cannot read the date {text!r}")


# GSTR-2B -------------------------------------------------------------------------------------------

_ITC_REASONS = {
    "P": "Place of supply is in the supplier's state, but the buyer is registered in another",
    "C": "The supplier filed after the section 16(4) cut-off",
}
_READ_SECTIONS = {"b2b": ("inv", "inum"), "cdnr": ("nt", "ntnum")}
_UNREAD_SECTIONS = {
    "b2ba": "amended invoices",
    "cdnra": "amended credit and debit notes",
    "isd": "input service distributor credit",
    "isda": "amended input service distributor credit",
    "impg": "imports of goods",
    "impgsez": "imports from SEZ",
    "ecom": "e-commerce operator supplies",
    "ecoma": "amended e-commerce operator supplies",
}


def parse_gstr2b(content: bytes, client_gstin: str, period: str) -> Parsed:
    try:
        root = json.loads(content, parse_float=Decimal)
        root = root.get("data", root)
        sections = root["docdata"]
        gstin, month = root["gstin"], root["rtnprd"]
    except (ValueError, KeyError, AttributeError, TypeError) as e:
        raise FileError("This is not a GSTR-2B JSON file as downloaded from the GST portal.") from e

    # Two clients' files swapped is the mistake this tool must never let through.
    if gstin != client_gstin:
        raise FileError(f"This GSTR-2B belongs to {gstin}, not to this client ({client_gstin}).")
    if f"{month[2:]}-{month[:2]}" != period:
        raise FileError(f"This GSTR-2B is for {month[:2]}/{month[2:]}, not for {period}.")

    docs, warnings = [], []
    for section, (list_key, number_key) in _READ_SECTIONS.items():
        for supplier in sections.get(section) or []:
            for raw in supplier.get(list_key) or []:
                where = f"{section} {supplier.get('ctin')} {raw.get(number_key)}"
                try:
                    docs.append(_portal_doc(supplier, raw, section, number_key, period))
                except (KeyError, ValueError, InvalidOperation) as e:
                    warnings.append(f"{where}: skipped, {e or 'unreadable amount'}")
    for section, meaning in _UNREAD_SECTIONS.items():
        if sections.get(section):
            warnings.append(
                f"This file also has {meaning} ({section}), which Milaan does not read. Check them by hand."
            )
    if len(docs) > MAX_ROWS:
        raise FileError(f"More than {MAX_ROWS:,} documents in one file.")
    return Parsed(docs, warnings)


def _portal_doc(supplier: dict, raw: dict, section: str, number_key: str, period: str) -> Doc:
    doc_type = "INV" if section == "b2b" else {"C": "CN", "D": "DN"}[raw["typ"]]
    amounts = {k: _amount(raw.get(k)) for k in ("txval", "igst", "cgst", "sgst", "cess")}
    if not any(amounts.values()):  # some versions give amounts per rate line only
        for line in raw.get("items") or []:
            for k in amounts:
                amounts[k] += _amount(line.get(k))
    return Doc(
        source="portal",
        period=period,
        gstin=supplier["ctin"],
        supplier=supplier.get("trdnm") or supplier["ctin"],
        doc_type=doc_type,
        number=str(raw[number_key]).strip(),
        date=_date(raw["dt"]),
        taxable=amounts.pop("txval"),
        **amounts,
        itc_available=raw.get("itcavl", "Y") == "Y",
        itc_reason=_ITC_REASONS.get(raw.get("rsn", ""), ""),
        reverse_charge=raw.get("rev") == "Y",
    )


# Purchase register ---------------------------------------------------------------------------------

# Column headings as they appear in common exports, lower case with punctuation removed.
_COLUMNS = {
    "gstin": {"gstin", "gstin uin", "supplier gstin", "gstin of supplier", "party gstin", "vendor gstin", "gst no",
              "gst number", "gstin uin of supplier", "party gstin uin", "gst identification number gstin"},
    "supplier": {"supplier", "supplier name", "particulars", "party name", "vendor name", "name of supplier",
                 "trade name", "party", "vendor", "trade legal name"},
    "number": {"invoice no", "invoice number", "supplier invoice no", "bill no", "bill number", "document number",
               "doc no", "supplier inv no", "ref no", "reference no", "inv no", "supplier invoice number"},
    "date": {"invoice date", "supplier invoice date", "bill date", "document date", "doc date", "date", "inv date"},
    "type": {"document type", "doc type", "voucher type", "type", "vch type"},
    "voucher": {"voucher no", "voucher number", "vch no", "entry no"},
    "taxable": {"taxable value", "taxable amount", "taxable", "assessable value", "net amount"},
    "igst": {"igst", "igst amount", "integrated tax", "integrated tax amount"},
    "cgst": {"cgst", "cgst amount", "central tax", "central tax amount"},
    "sgst": {"sgst", "sgst amount", "sgst utgst", "state tax", "state ut tax", "state tax amount", "sgst utgst amount"},
    "cess": {"cess", "cess amount"},
}  # fmt: skip
_REQUIRED = ("gstin", "number", "date", "taxable")


def _heading(value) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).split())


def _find_header(rows: list[tuple]) -> tuple[int, dict[str, int]]:
    """Exports open with the company name and a date range, so the heading row is searched for."""
    best: tuple[int, dict[str, int]] = (0, {})
    for r, row in enumerate(rows[:25]):
        found: dict[str, int] = {}
        for c, cell in enumerate(row):
            heading = _heading(cell)
            for name, aliases in _COLUMNS.items():
                if name not in found and heading in aliases:
                    found[name] = c
                    break
        if len(found) > len(best[1]):
            best = (r, found)
    missing = [c for c in _REQUIRED if c not in best[1]]
    if missing:
        raise FileError(f"No heading row found with these columns: {', '.join(missing)}.")
    return best


def _check_workbook(content: bytes) -> None:
    """Refuse a spreadsheet that would unpack to something huge, before unpacking any of it."""
    try:
        members = zipfile.ZipFile(io.BytesIO(content)).infolist()
    except zipfile.BadZipFile as e:
        raise FileError("This Excel file could not be opened.") from e
    # For these two methods zipfile stops at the declared size, so a forged size gains nothing. For bzip2 and LZMA
    # it does not, and no spreadsheet program writes them.
    if any(m.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) for m in members):
        raise FileError("This Excel file could not be opened.")
    shared = sum(m.file_size for m in members if "sharedstrings" in m.filename.lower())
    if sum(m.file_size for m in members) > MAX_UNZIPPED or shared > MAX_SHARED_STRINGS:
        raise FileError("This Excel file is too large once unpacked. Export the register as CSV instead.")


def _csv_lines(text: str) -> Iterator[str]:
    for line in io.StringIO(text):
        if len(line) > MAX_LINE:
            raise FileError("This CSV file has a line that is too long to be an invoice.")
        yield line


def _read_table(content: bytes, filename: str) -> list[tuple]:
    if filename.lower().endswith((".xlsx", ".xlsm")):
        _check_workbook(content)
        try:
            book = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            source = book.worksheets[0].iter_rows(values_only=True, max_col=MAX_COLUMNS)
            rows = list(islice(source, MAX_ROWS + 1))
        except Exception as e:  # openpyxl raises many kinds of error for a damaged file
            raise FileError("This Excel file could not be opened.") from e
    else:
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = content.decode("cp1252", errors="replace")
        try:
            rows = [tuple(r[:MAX_COLUMNS]) for r in islice(csv.reader(_csv_lines(text)), MAX_ROWS + 1)]
        except csv.Error as e:
            raise FileError("This CSV file could not be read.") from e
    if len(rows) > MAX_ROWS:
        raise FileError(f"More than {MAX_ROWS:,} rows in one file.")
    return rows


def parse_purchase_register(content: bytes, filename: str, period: str) -> Parsed:
    rows = _read_table(content, filename)
    header_at, columns = _find_header(rows)
    warnings: list[str] = []
    entries: list[tuple[Doc, str]] = []  # (document, voucher number)
    no_gstin = 0

    for line, row in enumerate(rows[header_at + 1 :], start=header_at + 2):

        def cell(name, row=row):
            c = columns.get(name)
            return row[c] if c is not None and c < len(row) else None

        gstin, number = str(cell("gstin") or "").strip().upper(), str(cell("number") or "").strip()
        if not gstin:
            no_gstin += bool(number)  # unregistered supplier, or a total line if there is no number either
            continue
        if not number:
            warnings.append(f"Row {line}: skipped, no invoice number")
            continue
        if not re.fullmatch(r"[0-9A-Z]{15}", gstin):
            warnings.append(f"Row {line}: skipped, {gstin!r} is not a 15-character GSTIN")
            continue
        try:
            amounts = {k: _amount(cell(k)) for k in ("taxable", "igst", "cgst", "sgst", "cess")}
            doc_date = _date(cell("date"))
        except ValueError as e:
            warnings.append(f"Row {line}: skipped, {e}")
            continue
        except InvalidOperation:
            warnings.append(f"Row {line}: skipped, an amount is not a number")
            continue
        if not is_valid_gstin(gstin):
            warnings.append(f"Row {line}: GSTIN {gstin} fails its check digit")

        kind = _heading(cell("type"))
        doc_type = "CN" if "credit" in kind or kind == "cn" else "DN" if "debit" in kind or kind == "dn" else "INV"
        if doc_type == "INV" and amounts["taxable"] < 0:
            doc_type = "CN"
        if doc_type == "CN":
            amounts = {k: abs(v) for k, v in amounts.items()}
        supplier = str(cell("supplier") or gstin).strip()
        doc = Doc("books", period, gstin, supplier, doc_type, number, doc_date, **amounts)
        entries.append((doc, str(cell("voucher") or "").strip()))

    if no_gstin:
        warnings.append(f"{no_gstin} rows have no supplier GSTIN and were left out: no credit can be claimed on them")
    return Parsed(_merge_rate_lines(entries), warnings)


def _merge_rate_lines(entries: list[tuple[Doc, str]]) -> list[Doc]:
    """Add up invoices exported as one row per tax rate, without hiding an invoice that was booked twice.

    Rows with the same number are one invoice if they share a voucher number. Without voucher numbers,
    rows that differ are rate lines, and rows that are identical are separate bookings.
    """
    groups: dict[tuple, list[Doc]] = defaultdict(list)
    for doc, voucher in entries:
        groups[(doc.gstin, doc.doc_type, doc.number.upper(), doc.date, voucher)].append(doc)

    out = []
    for (*_, voucher), docs in groups.items():
        if len(docs) > 1 and not voucher and len(set(docs)) < len(docs):
            out.extend(docs)
            continue
        total = docs[0]
        for d in docs[1:]:
            total = replace(
                total, **{k: getattr(total, k) + getattr(d, k) for k in ("taxable", "igst", "cgst", "sgst", "cess")}
            )
        out.append(total)
    return out
