"""Spending and budget figures for a selected calendar month."""

from calendar import monthrange
from datetime import date, timedelta


def category_spending(db, user_id, first_day):
    last_day = first_day.replace(day=monthrange(first_day.year, first_day.month)[1])
    return {row["category"]: row["spent"] for row in db.execute("""SELECT category, SUM(amount_cents) AS spent
        FROM expenses WHERE user_id=? AND expense_date BETWEEN ? AND ? GROUP BY category""",
        (user_id, first_day.isoformat(), last_day.isoformat()))}


def monthly_review(db, user_id, first_day):
    prior_month = (first_day - timedelta(days=1)).replace(day=1) if first_day > date.min else None
    spending = category_spending(db, user_id, first_day)
    spent = sum(spending.values())
    previous_spent = sum(category_spending(db, user_id, prior_month).values()) if prior_month else None
    month = first_day.isoformat()[:7]
    target = db.execute("SELECT amount_cents FROM budgets WHERE user_id=? AND month=?", (user_id, month)).fetchone()
    category_targets = {row["category"]: row["amount_cents"] for row in db.execute("""SELECT category,amount_cents
        FROM category_budgets WHERE user_id=? AND month=?""", (user_id, month))}
    categories = []
    for category in spending.keys() | category_targets.keys():
        amount = spending.get(category, 0)
        budget = category_targets.get(category)
        categories.append({"name": category, "spent": amount, "target": budget,
                           "over": max(amount - budget, 0) if budget is not None else 0})
    categories.sort(key=lambda row: (-row["over"], -row["spent"], row["name"].casefold(), row["name"]))
    return {"month": month, "previous_month": prior_month.isoformat()[:7] if prior_month else None,
            "spent": spent, "previous_spent": previous_spent,
            "change": spent - previous_spent if previous_spent is not None else None,
            "target": target[0] if target else None, "categories": categories}
