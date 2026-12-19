"""GST facts used across the app: GSTIN check digits, return periods and claim deadlines."""

import re
from datetime import date

_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_GSTIN = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z][0-9A-Z][0-9A-Z]$")


def gstin_check_digit(first14: str) -> str:
    total = 0
    for i, ch in enumerate(first14):
        product = _ALPHABET.index(ch) * (2 if i % 2 else 1)
        total += product // 36 + product % 36
    return _ALPHABET[(36 - total % 36) % 36]


def is_valid_gstin(gstin: str) -> bool:
    return bool(_GSTIN.match(gstin)) and gstin_check_digit(gstin[:14]) == gstin[14]


def pan_of(gstin: str) -> str:
    """Characters 3-12 are the PAN. One business has one PAN and a separate GSTIN in each state."""
    return gstin[2:12]


def fy_start(d: date) -> int:
    """The calendar year in which the financial year (April to March) containing `d` began."""
    return d.year if d.month >= 4 else d.year - 1


def shift_period(period: str, months: int) -> str:
    index = int(period[:4]) * 12 + int(period[5:]) - 1 + months
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def filing_date(period: str) -> date:
    """GSTR-3B for a month is due on the 20th of the next month (monthly filers)."""
    following = shift_period(period, 1)
    return date(int(following[:4]), int(following[5:]), 20)


def claim_deadline(doc_date: date) -> date:
    """Section 16(4) CGST Act: no credit after 30 November following the end of the financial year.

    The annual return, if filed earlier, brings the deadline forward; we are not told about that.
    """
    return date(fy_start(doc_date) + 1, 11, 30)


def lookback_start(period: str) -> str:
    """April of the previous financial year: anything older is already past its deadline."""
    year, month = int(period[:4]), int(period[5:])
    return f"{year - 1 if month >= 4 else year - 2:04d}-04"
