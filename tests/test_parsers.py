import io
import json
from datetime import date, datetime
from decimal import Decimal

import openpyxl
import pytest

from milaan.parsers import FileError, parse_gstr2b, parse_purchase_register

CLIENT = "27AAPFU0939F1ZV"


def gstr2b(**sections) -> bytes:
    return json.dumps({"data": {"gstin": CLIENT, "rtnprd": "112026", "docdata": sections}}).encode()


def supplier(key, *docs):
    return [{"ctin": CLIENT, "trdnm": "Acme", key: list(docs)}]


INVOICE = {"inum": "A/1", "typ": "R", "dt": "05-11-2026", "val": 118.0, "txval": 100.0, "igst": 18.0, "cgst": 0,
           "sgst": 0, "cess": 0, "rev": "N", "itcavl": "Y", "rsn": ""}  # fmt: skip


def test_reads_invoices_and_notes():
    note = {**INVOICE, "ntnum": "CN/1", "typ": "C", "itcavl": "N", "rsn": "C"}
    parsed = parse_gstr2b(gstr2b(b2b=supplier("inv", INVOICE), cdnr=supplier("nt", note)), CLIENT, "2026-11")
    inv, cn = parsed.docs
    assert (inv.number, inv.date, inv.igst, inv.itc_available) == ("A/1", date(2026, 11, 5), Decimal(18), True)
    assert (cn.doc_type, cn.credit, cn.itc_available) == ("CN", Decimal(-18), False)
    assert "cut-off" in cn.itc_reason
    assert parsed.warnings == []


def test_amounts_given_only_per_rate_line_are_added_up():
    raw = {k: v for k, v in INVOICE.items() if k not in ("txval", "igst")}
    raw["items"] = [{"rt": 18, "txval": 100, "igst": 18}, {"rt": 5, "txval": 200, "igst": 10}]
    doc = parse_gstr2b(gstr2b(b2b=supplier("inv", raw)), CLIENT, "2026-11").docs[0]
    assert (doc.taxable, doc.igst) == (Decimal(300), Decimal(28))


def test_sections_it_cannot_read_are_reported():
    parsed = parse_gstr2b(gstr2b(b2ba=supplier("inv", INVOICE), impg=[{"boenum": 1}]), CLIENT, "2026-11")
    assert parsed.docs == []
    assert len(parsed.warnings) == 2 and "amended invoices" in parsed.warnings[0]


def test_a_bad_document_is_reported_and_the_rest_are_read():
    parsed = parse_gstr2b(gstr2b(b2b=supplier("inv", {**INVOICE, "dt": "soon"}, INVOICE)), CLIENT, "2026-11")
    assert len(parsed.docs) == 1 and "cannot read the date" in parsed.warnings[0]


def test_another_clients_file_is_refused():
    with pytest.raises(FileError, match="belongs to 27AAPFU0939F1ZV"):
        parse_gstr2b(gstr2b(), "29AAPFU0939F1ZR", "2026-11")


def test_another_months_file_is_refused():
    with pytest.raises(FileError, match="is for 11/2026"):
        parse_gstr2b(gstr2b(), CLIENT, "2026-10")


@pytest.mark.parametrize("content", [b"", b"hello", b"[]", b"{}", b'{"data": {"gstin": "x"}}', b"\xff\xfe"])
def test_junk_is_refused_politely(content):
    with pytest.raises(FileError, match="not a GSTR-2B"):
        parse_gstr2b(content, CLIENT, "2026-11")


# Purchase register --------------------------------------------------------------------------------

HEAD = "Date,Particulars,GSTIN/UIN,Vch Type,Vch No.,Supplier Invoice No.,Taxable Value,Integrated Tax,Central Tax,State Tax"  # noqa: E501


def register(*rows, head=HEAD):
    return parse_purchase_register(
        "\n".join(["Acme Ltd", "Purchase Register", head, *rows]).encode(), "r.csv", "2026-11"
    )


def test_reads_an_export_with_title_lines_and_a_total():
    parsed = register(
        f'05-11-2026,Acme,{CLIENT},Purchase,1,A/1,"1,00,000.00",,"9,000.00",9000', ",Grand Total,,,,,100000,,,"
    )
    doc = parsed.docs[0]
    assert (len(parsed.docs), doc.taxable, doc.cgst, doc.tax) == (1, Decimal(100000), Decimal(9000), Decimal(18000))
    assert parsed.warnings == []


def test_other_headings_and_dates():
    head = "Invoice Date,Supplier Name,GSTIN of Supplier,Invoice Number,Taxable Amount,IGST Amount"
    docs = register(
        f"2026-11-05,Acme,{CLIENT.lower()},A/1,100,18", f"5-Nov-26,Acme,{CLIENT},A/2,₹ 100,Rs. 18", head=head
    ).docs
    assert [(d.number, d.date, d.igst) for d in docs] == [
        ("A/1", date(2026, 11, 5), Decimal(18)),
        ("A/2", date(2026, 11, 5), Decimal(18)),
    ]


def test_credit_notes_by_type_or_by_sign():
    docs = register(
        f"05-11-2026,Acme,{CLIENT},Credit Note,1,C/1,100,18,,", f"05-11-2026,Acme,{CLIENT},Purchase,2,C/2,(100),(18),,"
    ).docs
    assert [(d.doc_type, d.igst, d.credit) for d in docs] == [("CN", Decimal(18), Decimal(-18))] * 2


def test_unusable_rows_are_named():
    warnings = register(
        f"05-11-2026,Acme,{CLIENT},Purchase,1,,100,18,,",
        "05-11-2026,Acme,12345,Purchase,2,A/2,100,18,,",
        f"32-11-2026,Acme,{CLIENT},Purchase,3,A/3,100,18,,",
        f"05-11-2026,Acme,{CLIENT},Purchase,4,A/4,abc,18,,",
        "05-11-2026,Corner shop,,Purchase,5,A/5,100,,,",
        f"05-11-2026,Acme,{CLIENT[:-1]}W,Purchase,6,A/6,100,18,,",
    ).warnings
    for row, phrase in (
        (4, "no invoice number"),
        (5, "not a 15-character"),
        (6, "date"),
        (7, "amount"),
        (9, "check digit"),
    ):
        assert any(w.startswith(f"Row {row}:") and phrase in w for w in warnings), (row, warnings)
    assert "1 rows have no supplier GSTIN" in warnings[-1]


def test_rate_lines_are_added_but_double_bookings_are_kept():
    line = f"05-11-2026,Acme,{CLIENT},Purchase,{{v}},A/1,{{amount}},{{tax}},,"
    same_voucher = register(line.format(v=1, amount=100, tax=18), line.format(v=1, amount=200, tax=10)).docs
    assert [(d.taxable, d.igst) for d in same_voucher] == [(Decimal(300), Decimal(28))]
    two_vouchers = register(line.format(v=1, amount=100, tax=18), line.format(v=2, amount=100, tax=18)).docs
    assert len(two_vouchers) == 2
    no_voucher = register(line.format(v="", amount=100, tax=18), line.format(v="", amount=100, tax=18)).docs
    assert len(no_voucher) == 2


def test_excel():
    book = openpyxl.Workbook()
    book.active.append(["Acme Ltd"])
    book.active.append(["Invoice Date", "Supplier", "GSTIN", "Invoice No", "Taxable Value", "IGST"])
    book.active.append([datetime(2026, 11, 5), "Acme", CLIENT, 42, 100.1, 18.02])
    out = io.BytesIO()
    book.save(out)
    doc = parse_purchase_register(out.getvalue(), "register.xlsx", "2026-11").docs[0]
    assert (doc.number, doc.date, doc.igst) == ("42", date(2026, 11, 5), Decimal("18.02"))


def test_missing_columns_are_named():
    with pytest.raises(FileError, match="gstin, number"):
        parse_purchase_register(b"Date,Taxable Value\n1,2", "r.csv", "2026-11")
    with pytest.raises(FileError, match="could not be opened"):
        parse_purchase_register(b"not a workbook", "r.xlsx", "2026-11")


def test_a_spreadsheet_that_unpacks_to_gigabytes_is_refused_unopened():
    import zipfile

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z, z.open("xl/worksheets/sheet1.xml", "w") as sheet:
        for _ in range(61):
            sheet.write(bytes(1024 * 1024))
    assert len(out.getvalue()) < 100 * 1024
    with pytest.raises(FileError, match="too large once unpacked"):
        parse_purchase_register(out.getvalue(), "r.xlsx", "2026-11")


def test_absurd_amounts_are_skipped():
    parsed = register(f"05-11-2026,Acme,{CLIENT},Purchase,1,A/1,1e300,18,,")
    assert parsed.docs == [] and "amount" in parsed.warnings[0]


def test_a_csv_with_one_enormous_field_is_refused_politely():
    with pytest.raises(FileError, match="too long"):
        parse_purchase_register(b"a" * 200_000, "r.csv", "2026-11")


def test_a_bzip2_member_with_a_forged_size_is_refused():
    """zipfile inflates bzip2 without regard to the declared size, so the size check alone would miss this."""
    import zipfile

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_BZIP2) as z:
        z.writestr("xl/workbook.xml", bytes(5 * 1024 * 1024))
    size = (5 * 1024 * 1024).to_bytes(4, "little")
    forged = out.getvalue().replace(size, (10).to_bytes(4, "little"))
    assert zipfile.ZipFile(io.BytesIO(forged)).infolist()[0].file_size == 10
    with pytest.raises(FileError, match="could not be opened"):
        parse_purchase_register(forged, "r.xlsx", "2026-11")


def test_too_many_rows_and_columns_in_a_csv():
    with pytest.raises(FileError, match="More than 50,000 rows"):
        parse_purchase_register(b"a,b\n" * 60_000, "r.csv", "2026-11")
    wide = f"{HEAD}{',x' * 5000}\n05-11-2026,Acme,{CLIENT},Purchase,1,A/1,100,18,,{',' * 5000}"
    assert len(parse_purchase_register(wide.encode(), "r.csv", "2026-11").docs) == 1
