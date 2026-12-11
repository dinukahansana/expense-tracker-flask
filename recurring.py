"""Materialize due recurring expenses once per rule and calendar month."""

import calendar
from datetime import date, datetime, timedelta, timezone


def next_month(month):
    year, number = map(int, month.split("-"))
    return f"{year + (number == 12):04d}-{number % 12 + 1:02d}"


def due_date(month, day):
    year, number = map(int, month.split("-"))
    return date(year, number, min(day, calendar.monthrange(year, number)[1]))


def next_due_date(db, user_id, today):
    """Find the earliest future occurrence that has not already been recorded."""
    current_month = today.isoformat()[:7]
    earliest = None
    rules = db.execute("SELECT * FROM recurring_rules WHERE user_id=? AND active=1", (user_id,))
    for rule in rules:
        month = max(current_month, rule["start_month"], rule["generate_from_month"])
        end = rule["end_month"] or "9999-12"
        recorded = {row[0] for row in db.execute("""SELECT occurrence_month FROM recurring_occurrences
            WHERE rule_id=? AND occurrence_month BETWEEN ? AND ?""", (rule["id"], month, end))}
        while month <= end:
            due = due_date(month, rule["day_of_month"])
            if due > today and month not in recorded:
                earliest = min(earliest, due) if earliest is not None else due
                break
            month = next_month(month)
    return earliest


def upcoming_bills(db, user_id, today):
    """List unrecorded occurrences from today through the next 29 days."""
    end = today + timedelta(days=29)
    first_month, last_month = today.isoformat()[:7], end.isoformat()[:7]
    bills = []
    month = first_month
    while True:
        rules = db.execute("""SELECT id, name, category, amount_cents, day_of_month FROM recurring_rules
            WHERE user_id=? AND active=1 AND start_month<=? AND generate_from_month<=?
            AND (end_month IS NULL OR end_month>=?)
            AND NOT EXISTS (SELECT 1 FROM recurring_occurrences
                WHERE rule_id=recurring_rules.id AND occurrence_month=?)""", (user_id, month, month, month, month))
        for rule in rules:
            due = due_date(month, rule["day_of_month"])
            if today <= due <= end:
                bills.append(dict(rule, due=due.isoformat()))
        if month == last_month:
            break
        month = next_month(month)
    return end, sorted(bills, key=lambda bill: (bill["due"], bill["name"].casefold(), bill["id"]))


def generate_due(db, user_id, today=None):
    today = today or date.today()
    current_month = today.strftime("%Y-%m")
    created = 0
    db.execute("BEGIN IMMEDIATE")
    try:
        rules = db.execute("SELECT * FROM recurring_rules WHERE user_id=? AND active=1", (user_id,)).fetchall()
        for rule in rules:
            month = max(rule["start_month"], rule["generate_from_month"])
            last_month = min(current_month, rule["end_month"] or current_month)
            recorded = {row[0] for row in db.execute("""SELECT occurrence_month FROM recurring_occurrences
                WHERE rule_id=? AND occurrence_month BETWEEN ? AND ?""", (rule["id"], month, last_month))}
            remaining = 120  # Limit new writes per rule and continue on the next run.
            while month <= last_month and remaining:
                due = due_date(month, rule["day_of_month"])
                if due <= today and month not in recorded:
                    expense = db.execute("""INSERT INTO expenses
                        (name,category,amount_cents,user_id,expense_date,created_at)
                        VALUES (?,?,?,?,?,?)""", (rule["name"], rule["category"], rule["amount_cents"],
                        user_id, due.isoformat(), datetime.now(timezone.utc).isoformat(timespec="seconds")))
                    db.execute("""INSERT INTO recurring_occurrences
                        (rule_id,occurrence_month,due_date,expense_id) VALUES (?,?,?,?)""",
                        (rule["id"], month, due.isoformat(), expense.lastrowid))
                    created += 1
                    remaining -= 1
                if month == last_month:
                    break
                month = next_month(month)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return created
