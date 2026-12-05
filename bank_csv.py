"""Read and validate a bank CSV and find possible duplicate expenses."""

import csv
from dataclasses import dataclass
from datetime import datetime
from io import StringIO
import re

from expense_amounts import parse_amount


DELIMITERS = {"comma": ",", "semicolon": ";", "tab": "\t"}
DATE_FORMATS = {
    "%Y-%m-%d": "YYYY-MM-DD",
    "%d/%m/%Y": "DD/MM/YYYY",
    "%d-%m-%Y": "DD-MM-YYYY",
    "%m/%d/%Y": "MM/DD/YYYY",
}
MAX_BYTES = 1_048_576
MAX_ROWS = 2_000
AMOUNT = re.compile(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]{1,2})?")


@dataclass(frozen=True)
class BankExpense:
    row: int
    date: str
    name: str
    cents: int

    @property
    def match_key(self):
        return self.date, " ".join(self.name.split()).casefold(), self.cents


def read_statement(raw, separator):
    if separator not in DELIMITERS:
        raise ValueError("Choose a CSV separator.")
    if len(raw) > MAX_BYTES:
        raise ValueError("CSV file must be 1 MB or smaller.")
    try:
        reader = csv.reader(StringIO(raw.decode("utf-8-sig"), newline=""),
                            delimiter=DELIMITERS[separator], strict=True)
        headers = next(reader, [])
        if not 3 <= len(headers) <= 100 or any(len(header) > 120 for header in headers):
            raise ValueError("Use a header row with 3 to 100 columns. Check the CSV separator.")
        rows = []
        while True:
            number = reader.line_num + 1
            row = next(reader, None)
            if row is None:
                break
            if not any(cell.strip() for cell in row):
                continue
            if len(row) != len(headers):
                raise ValueError(f"Row {number} has a different number of columns than the header.")
            if len(rows) == MAX_ROWS:
                raise ValueError("Import at most 2,000 statement rows at once.")
            rows.append((number, row))
    except UnicodeDecodeError as exc:
        raise ValueError("Save your statement as a UTF-8 CSV and try again.") from exc
    except csv.Error as exc:
        raise ValueError("The file is not a readable CSV. Check the separator and quoting.") from exc
    if not rows:
        raise ValueError("The CSV contains no transaction rows.")
    return [header.strip() for header in headers], rows


def expense_amount(value, expense_sign):
    if not value:
        return None
    if value.startswith("(") and value.endswith(")") and value[1:2] not in {"-", "+"}:
        value = "-" + value[1:-1]
    if not AMOUNT.fullmatch(value):
        raise ValueError("Use a number such as 1250.50 or -1,250.50.")
    magnitude = value.lstrip("+-").replace(",", "")
    if not magnitude.strip("0.") or value.startswith("-") != (expense_sign == "negative"):
        return None
    return parse_amount(magnitude)


def map_expenses(headers, rows, columns, date_format, expense_sign):
    if len(set(columns)) != 3 or any(not 0 <= column < len(headers) for column in columns):
        raise ValueError("Choose three different columns for date, description, and amount.")
    if date_format not in DATE_FORMATS or expense_sign not in {"positive", "negative"}:
        raise ValueError("Choose a date format and the sign used for expenses.")
    date_column, name_column, amount_column = columns
    expenses = []
    for number, row in rows:
        try:
            cents = expense_amount(row[amount_column].strip(), expense_sign)
        except ValueError as exc:
            raise ValueError(f"Row {number}: {exc}") from exc
        if cents is None:
            continue
        raw_date = row[date_column].strip()
        try:
            expense_date = datetime.strptime(raw_date, date_format).date().isoformat()
        except ValueError as exc:
            raise ValueError(f"Row {number}: expected a date in {DATE_FORMATS[date_format]} format.") from exc
        name = " ".join(row[name_column].split())
        if not 1 <= len(name) <= 120 or any(ord(char) < 32 for char in name):
            raise ValueError(f"Row {number}: enter a description of 1 to 120 printable characters.")
        expenses.append(BankExpense(number, expense_date, name, cents))
    if not expenses:
        raise ValueError("No expenses match the selected amount column and sign.")
    return expenses


def possible_duplicates(db, user_id, expenses):
    dates = [expense.date for expense in expenses]
    keys = {expense.match_key for expense in expenses}
    seen = set()
    for row in db.execute("""SELECT expense_date, name, amount_cents FROM expenses
            WHERE user_id=? AND expense_date BETWEEN ? AND ?""", (user_id, min(dates), max(dates))):
        key = row["expense_date"], " ".join(row["name"].split()).casefold(), row["amount_cents"]
        if key in keys:
            seen.add(key)
    duplicates = []
    for expense in expenses:
        if expense.match_key in seen:
            duplicates.append(expense.row)
        seen.add(expense.match_key)
    return duplicates
