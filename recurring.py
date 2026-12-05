"""Materialize due recurring expenses once per rule and calendar month."""

import calendar
from datetime import date, datetime, timezone


def next_month(month):
    year, number = map(int, month.split("-"))
    return f"{year + (number == 12):04d}-{number % 12 + 1:02d}"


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
                year, number = map(int, month.split("-"))
                day = min(rule["day_of_month"], calendar.monthrange(year, number)[1])
                due = date(year, number, day)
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
