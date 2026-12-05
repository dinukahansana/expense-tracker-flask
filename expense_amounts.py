"""Validate and convert expense amounts without floating-point rounding."""

from decimal import Decimal
import re


AMOUNT_PATTERN = re.compile(r"\d+(?:\.\d{1,2})?\Z")


def parse_amount(raw):
    raw = (raw or "").strip()
    if len(raw) > 20 or not AMOUNT_PATTERN.fullmatch(raw):
        raise ValueError("Enter a positive amount with at most two decimal places.")
    cents = int(Decimal(raw) * 100)
    if cents <= 0 or cents > 9_000_000_000_000_000:
        raise ValueError("Enter a positive amount within the supported range.")
    return cents
