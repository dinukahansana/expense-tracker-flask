import csv
from contextlib import closing, redirect_stdout
from datetime import date
from io import BytesIO, StringIO
from pathlib import Path
import hashlib
import sqlite3
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from werkzeug.security import check_password_hash, generate_password_hash

from account_admin import run as admin_run
from app import APP_DIR, create_app, new_reset_token
from backup_db import backup_database
from db import connect, migrate
from recurring import generate_due
from restore_db import restore_database


PASSWORD = "StrongPassword123"
BANK_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "bank"


class FeatureTests(unittest.TestCase):
    def setUp(self):
        self.path = APP_DIR / f".test-feature-{uuid4().hex}.sqlite3"
        self.addCleanup(lambda: self.path.unlink(missing_ok=True))
        self.addCleanup(self.clean_backups)
        self.extra_test_stems = []
        migrate(self.path)
        self.app = create_app({"TESTING": True, "SECRET_KEY": "test-secret-key-of-at-least-32-characters",
                               "DATABASE": str(self.path)})
        self.client = self.app.test_client()
        with closing(connect(self.path)) as db:
            for name in ("alice", "bob"):
                cursor = db.execute("INSERT INTO users(username,password) VALUES (?,?)",
                                    (name, generate_password_hash(PASSWORD)))
                db.execute("INSERT INTO categories(user_id,name) VALUES (?, 'Food')", (cursor.lastrowid,))
                db.execute("INSERT INTO categories(user_id,name) VALUES (?, 'Travel')", (cursor.lastrowid,))
            db.commit()

    def clean_backups(self):
        for stem in [self.path.stem, *self.extra_test_stems]:
            for file in (APP_DIR / "backups").glob(stem + "-*"):
                if file.is_file():
                    file.unlink()

    def token(self):
        self.client.get("/login")
        with self.client.session_transaction() as session:
            return session["csrf_token"]

    def login(self, username="alice", password=PASSWORD):
        response = self.client.post("/login", data={"csrf_token": self.token(),
                                                     "username": username, "password": password})
        self.assertEqual(response.status_code, 302)
        return self.token()

    def test_account_settings_reset_token_and_session_invalidation(self):
        csrf = self.login()
        self.assertEqual(self.client.get("/settings").status_code, 200)
        self.assertEqual(self.client.post("/settings", data={"csrf_token": csrf,
            "current_password": "wrong", "new_password": "EvenStronger456",
            "confirm_password": "EvenStronger456"}).status_code, 400)
        good = self.client.post("/settings", data={"csrf_token": csrf,
            "current_password": PASSWORD, "new_password": "EvenStronger456",
            "confirm_password": "EvenStronger456"})
        self.assertEqual(good.status_code, 302)
        with closing(connect(self.path)) as db:
            self.assertTrue(check_password_hash(db.execute("SELECT password FROM users WHERE id=1").fetchone()[0],
                                                "EvenStronger456"))
        self.client.post("/logout", data={"csrf_token": csrf})
        self.login(password="EvenStronger456")
        self.client.post("/logout", data={"csrf_token": self.token()})
        output = StringIO()
        with redirect_stdout(output):
            admin_run(SimpleNamespace(db=str(self.path), command="reset-link", username="alice",
                                      base_url="http://127.0.0.1:5000"))
        raw_token = output.getvalue().split("/reset-password/")[1].strip()
        with closing(connect(self.path)) as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM account_tokens WHERE token_hash=?",
                                            (hashlib.sha256(raw_token.encode()).hexdigest(),)).fetchone())
        self.assertEqual(self.client.post(f"/reset-password/{raw_token}", data={
            "new_password": "AnotherPassword789", "confirm_password": "AnotherPassword789"}).status_code, 400)
        reset = self.client.post(f"/reset-password/{raw_token}", data={"csrf_token": self.token(),
            "new_password": "AnotherPassword789", "confirm_password": "AnotherPassword789"})
        self.assertEqual(reset.status_code, 302)
        self.assertEqual(self.client.get(f"/reset-password/{raw_token}").status_code, 400)
        self.login(password="AnotherPassword789")
        with closing(connect(self.path)) as db:
            db.execute("UPDATE account_tokens SET used_at=NULL,expires_at=? WHERE user_id=1", (int(time.time()) - 1,))
            db.commit()
        self.assertEqual(self.client.get(f"/reset-password/{raw_token}").status_code, 400)

    def test_dashboard_quick_add_preserves_invalid_values_and_shows_recent_categories(self):
        self.assertEqual(self.client.post("/").location, "/login")
        csrf = self.login()
        today = date.today().isoformat()
        dashboard = self.client.get("/").get_data(as_text=True)
        self.assertIn("Quick Add Expense", dashboard)
        self.assertIn(f'value="{today}"', dashboard)
        form = {"csrf_token": csrf, "name": "Quick bus fare", "category": "Travel",
                "amount": "45.25", "expense_date": today}
        self.assertEqual(self.client.post("/", data=dict(form, csrf_token="")).status_code, 400)
        invalid = self.client.post("/", data=dict(form, amount="0"))
        self.assertEqual(invalid.status_code, 400)
        self.assertIn('id="quick-add" open', invalid.get_data(as_text=True))
        self.assertIn('value="Quick bus fare"', invalid.get_data(as_text=True))
        saved = self.client.post("/", data=form)
        self.assertEqual(saved.location, "/")
        dashboard = self.client.get("/").get_data(as_text=True)
        self.assertRegex(dashboard, r'<optgroup label="Recently used">\s*<option value="Travel">')
        with closing(connect(self.path)) as db:
            entries = db.execute("SELECT user_id, name, category, amount_cents, expense_date FROM expenses").fetchall()
        self.assertEqual(list(map(tuple, entries)), [(1, "Quick bus fare", "Travel", 4525, today)])
        self.client.post("/logout", data={"csrf_token": csrf})
        self.login("bob")
        self.assertNotIn("Recently used", self.client.get("/").get_data(as_text=True))

    def test_new_pages_require_login_and_render(self):
        for path in ("/settings", "/categories/manage", "/recurring", "/import.csv"):
            self.assertEqual(self.client.get(path).status_code, 302)
        csrf = self.login()
        for path in ("/settings", "/categories/manage", "/recurring", "/import.csv"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, path)
            self.assertIn(csrf, response.get_data(as_text=True))
        self.assertEqual(self.client.post("/recurring/generate").status_code, 400)
        self.assertEqual(self.client.post("/recurring/generate", data={"csrf_token": csrf}).json,
                         {"created": 0})

    def test_password_change_rate_limit(self):
        csrf = self.login()
        bad = {"csrf_token": csrf, "current_password": "wrong",
               "new_password": "EvenStronger456", "confirm_password": "EvenStronger456"}
        for _ in range(5):
            self.assertEqual(self.client.post("/settings", data=bad).status_code, 400)
        good = dict(bad, current_password=PASSWORD)
        self.assertEqual(self.client.post("/settings", data=good).status_code, 429)
        with closing(connect(self.path)) as db:
            self.assertTrue(check_password_hash(db.execute("SELECT password FROM users WHERE id=1").fetchone()[0], PASSWORD))

    def test_password_change_revokes_only_that_accounts_reset_links(self):
        csrf = self.login()
        with closing(connect(self.path)) as db:
            alice = new_reset_token(db, 1)
            bob = new_reset_token(db, 2)
            db.commit()

        form = {"csrf_token": csrf, "current_password": PASSWORD,
                "new_password": "EvenStronger456", "confirm_password": "EvenStronger456"}
        self.assertEqual(self.client.post("/settings", data=dict(form, current_password="wrong")).status_code, 400)
        self.assertEqual(self.client.get(f"/reset-password/{alice}").status_code, 200)
        self.assertEqual(self.client.post("/settings", data=form).status_code, 302)
        self.assertEqual(self.client.get(f"/reset-password/{alice}").status_code, 400)
        self.assertEqual(self.client.get(f"/reset-password/{bob}").status_code, 200)

    def test_admin_recovery_and_orphan_assignment(self):
        with closing(connect(self.path)) as db:
            db.execute("""INSERT INTO expenses(name,category,amount_cents,user_id,legacy_user_id,created_at)
                VALUES ('Old lunch','Food',199,NULL,44,'2020-01-01')""")
            db.commit()
        output = StringIO()
        with redirect_stdout(output):
            admin_run(SimpleNamespace(db=str(self.path), command="list-orphans"))
        self.assertIn("Old lunch", output.getvalue())
        output = StringIO()
        with redirect_stdout(output):
            admin_run(SimpleNamespace(db=str(self.path), command="list-undated"))
        self.assertIn("owner unassigned", output.getvalue())
        with self.assertRaises(ValueError):
            admin_run(SimpleNamespace(db=str(self.path), command="assign-expense", verified=False,
                username="alice", expense_id=1, date="2025-01-01"))
        with redirect_stdout(StringIO()):
            admin_run(SimpleNamespace(db=str(self.path), command="assign-expense", verified=True,
                username="alice", expense_id=1, date="2025-01-01"))
        with closing(connect(self.path)) as db:
            row = db.execute("SELECT user_id,expense_date FROM expenses WHERE id=1").fetchone()
            self.assertEqual(tuple(row), (1, "2025-01-01"))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM legacy_assignment_audit").fetchone()[0], 1)
        self.login("bob")
        self.assertEqual(self.client.get("/").get_data(as_text=True).find("Old lunch"), -1)

    def test_category_merge_rename_and_safe_delete(self):
        csrf = self.login()
        self.client.post("/add", data={"csrf_token": csrf, "name": "Trip", "category": "Travel",
            "amount": "10.00", "expense_date": "2026-01-01"})
        self.client.post("/budget/category", data={"csrf_token": csrf, "month": "2026-01",
            "category": "Travel", "amount": "20.00"})
        self.client.post("/budget/category", data={"csrf_token": csrf, "month": "2026-01",
            "category": "Food", "amount": "30.00"})
        self.assertEqual(self.client.post("/categories/2/merge", data={"csrf_token": csrf,
            "target_id": 1}).status_code, 302)
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT category FROM expenses WHERE user_id=1").fetchone()[0], "Food")
            self.assertEqual(db.execute("SELECT amount_cents FROM category_budgets WHERE user_id=1").fetchone()[0], 5000)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM categories WHERE user_id=2").fetchone()[0], 2)
        self.assertEqual(self.client.post("/categories/1/rename", data={"csrf_token": csrf,
            "name": "Dining"}).status_code, 302)
        self.assertEqual(self.client.post("/categories/1/delete", data={"csrf_token": csrf}).status_code, 302)
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT name FROM categories WHERE id=1").fetchone()[0], "Dining")
            self.assertEqual(db.execute("SELECT category FROM category_budgets WHERE user_id=1").fetchone()[0], "Dining")
        self.assertEqual(self.client.post("/categories/3/delete", data={"csrf_token": csrf}).status_code, 404)

    def test_full_month_budget_and_category_alert_ignore_search_filter(self):
        csrf = self.login()
        self.client.post("/add", data={"csrf_token": csrf, "name": "Lunch", "category": "Food",
            "amount": "85.00", "expense_date": "2026-01-15"})
        self.client.post("/budget", data={"csrf_token": csrf, "month": "2026-01", "amount": "100.00"})
        self.client.post("/budget/category", data={"csrf_token": csrf, "month": "2026-01",
            "category": "Food", "amount": "100.00"})
        page = self.client.get("/?month=2026-01&search=Nothing").get_data(as_text=True)
        self.assertIn("No expenses found", page)
        self.assertIn("Spent: <strong>Rs. 85.00</strong> of Rs. 100.00", page)
        self.assertIn("You are close to your monthly target", page)
        self.assertIn("Food target is nearly used", page)
        self.assertEqual(self.client.post("/budget/category/reset", data={"csrf_token": csrf,
            "month": "2026-01", "category": "Food"}).status_code, 302)
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM category_budgets WHERE user_id=1").fetchone()[0], 0)

    def test_budget_month_includes_expenses_entered_before_targets(self):
        csrf = self.login()
        expenses = [("November groceries", "Food", "1250", "2026-11-02"),
                    ("December groceries", "Food", "3000", "2026-12-11"),
                    ("December travel", "Travel", "5000", "2026-12-01")]
        for name, category, amount, expense_date in expenses:
            response = self.client.post("/add", data={"csrf_token": csrf, "name": name, "category": category,
                                                     "amount": amount, "expense_date": expense_date})
            self.assertEqual(response.status_code, 302)

        for month, spent, food in [("2026-12", "8,000.00", "3,000.00"), ("2026-11", "1,250.00", "1,250.00")]:
            target = {"csrf_token": csrf, "month": month}
            self.client.post("/budget", data=dict(target, amount="50000"))
            page = self.client.post("/budget/category", data=dict(target, category="Food", amount="5000"),
                                    follow_redirects=True).get_data(as_text=True)
            panel = page.split('id="budget-panel">', 1)[1]
            self.assertIn(f'name="month" class="form-input" value="{month}"', panel)
            self.assertIn(f"Spent: <strong>Rs. {spent}</strong> of Rs. 50,000.00", panel)
            self.assertIn(f"Rs. {food} of Rs. 5,000.00", panel)

    def test_generate_due_feedback_shows_next_unrecorded_date(self):
        csrf = self.login()
        with closing(connect(self.path)) as db:
            db.executemany("""INSERT INTO recurring_rules
                (user_id,name,category,amount_cents,day_of_month,start_month,generate_from_month,end_month,active,created_at)
                VALUES (?,'Electricity','Food',200000,?,?,?,?,?,'2026-12-11')""",
                [(1, 31, "2026-12", "2026-12", "2027-01", 1),
                 (1, 12, "2026-12", "2026-12", None, 0),
                 (2, 12, "2026-12", "2026-12", None, 1)])
            db.commit()
        with patch("app.date") as clock:
            def generate_on(day):
                clock.today.return_value = day
                return self.client.post("/recurring/generate", data={"csrf_token": csrf, "show_feedback": "1"},
                                        follow_redirects=True).get_data(as_text=True)

            self.assertIn("No bills are due yet. Next due date: December 31, 2026.", generate_on(date(2026, 12, 11)))
            self.assertIn("Created 1 expense for a due bill.", generate_on(date(2026, 12, 31)))
            self.assertIn("No bills are due yet. Next due date: January 31, 2027.", generate_on(date(2026, 12, 31)))
            self.assertIn("Created 1 expense for a due bill.", generate_on(date(2027, 1, 31)))
            self.assertIn("No future bills are scheduled.", generate_on(date(2027, 2, 1)))

    def test_recurring_due_idempotent_month_end_and_owner(self):
        csrf = self.login()
        month = date.today().strftime("%Y-%m")
        start = "2026-01"
        form = {"csrf_token": csrf, "name": "Internet", "category": "Food", "amount": "19.99",
                "day_of_month": "31", "start_month": start, "end_month": "2026-03"}
        self.assertEqual(self.client.post("/recurring", data=form).status_code, 302)
        with closing(connect(self.path)) as db:
            self.assertEqual(generate_due(db, 1, date(2026, 2, 28)), 2)
            self.assertEqual(generate_due(db, 1, date(2026, 2, 28)), 0)
            self.assertEqual(db.execute("SELECT expense_date FROM expenses WHERE user_id=1 ORDER BY expense_date DESC LIMIT 1").fetchone()[0], "2026-02-28")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM expenses WHERE user_id=2").fetchone()[0], 0)
        self.assertEqual(self.client.post("/recurring/1/toggle", data={"csrf_token": csrf}).status_code, 302)
        with closing(connect(self.path)) as db:
            self.assertEqual(generate_due(db, 1, date(2026, 3, 31)), 0)
        self.assertEqual(self.client.post("/recurring/1/toggle", data={"csrf_token": csrf}).status_code, 302)
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT generate_from_month FROM recurring_rules WHERE id=1").fetchone()[0],
                             date.today().strftime("%Y-%m"))
            self.assertEqual(generate_due(db, 1, date(2026, 3, 31)), 0)
        self.assertEqual(self.client.post("/recurring/1/delete", data={"csrf_token": csrf}).status_code, 302)
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM expenses WHERE user_id=1").fetchone()[0], 2)
        self.client.post("/logout", data={"csrf_token": csrf})
        csrf = self.login("bob")
        self.assertEqual(self.client.post("/recurring/1/toggle", data={"csrf_token": csrf}).status_code, 404)

    def test_upcoming_bills_counts_only_unrecorded_occurrences_in_the_window(self):
        self.login()
        with closing(connect(self.path)) as db:
            rules = [
                (1, "Month-end bill", 10000, 31, "2026-01", "2026-01", None, 1),
                (1, "Last day of window", 2525, 15, "2026-03", "2026-03", None, 1),
                (1, "Outside window", 5000, 16, "2026-03", "2026-03", None, 1),
                (1, "Paused bill", 5000, 20, "2026-01", "2026-01", None, 0),
                (1, "Ended bill", 5000, 20, "2026-01", "2026-01", "2026-01", 1),
                (1, "Paused until April", 5000, 20, "2026-01", "2026-04", None, 1),
                (1, "Already generated", 5000, 14, "2026-02", "2026-02", "2026-02", 1),
                (2, "Other user's bill", 5000, 20, "2026-01", "2026-01", None, 1),
            ]
            db.executemany("""INSERT INTO recurring_rules
                (user_id,name,amount_cents,day_of_month,start_month,generate_from_month,end_month,active,category,created_at)
                VALUES (?,?,?,?,?,?,?,?,'Food','2026-01-01')""", rules)
            db.execute("""INSERT INTO recurring_occurrences (rule_id,occurrence_month,due_date)
                VALUES (7,'2026-02','2026-02-14')""")
            db.commit()
        with patch("app.date") as clock:
            clock.today.return_value = date(2026, 2, 14)
            response = self.client.get("/recurring")
        self.assertEqual(response.status_code, 200)
        upcoming = response.get_data(as_text=True).split('id="upcoming-bills">', 1)[1].split("</section>", 1)[0]
        self.assertIn("Scheduled total: Rs. 125.25", upcoming)
        self.assertIn("2026-02-28</td><td>Month-end bill", upcoming)
        self.assertIn("2026-03-15</td><td>Last day of window", upcoming)
        for rule in rules[2:]:
            self.assertNotIn(rule[1], upcoming)
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM expenses").fetchone()[0], 0)

    def test_monthly_review_compares_full_months_and_lists_category_overages(self):
        self.assertEqual(self.client.get("/review").location, "/login")
        self.login()
        with closing(connect(self.path)) as db:
            db.executemany("""INSERT INTO expenses (user_id,name,category,amount_cents,expense_date,created_at)
                VALUES (?,?,?,?,?,'2026-02-01')""",
                [(1, "Previous month", "Food", 10000, "2025-12-31"),
                 (1, "Groceries", "Food", 15000, "2026-01-01"),
                 (1, "Bus", "Travel", 4500, "2026-01-31"),
                 (1, "Next month", "Food", 5000, "2026-02-01"),
                 (1, "Undated", "Food", 9000, None),
                 (2, "Other user", "Food", 99900, "2026-01-10")])
            db.execute("INSERT INTO budgets VALUES (1,'2026-01',18000)")
            db.executemany("INSERT INTO category_budgets VALUES (1,'2026-01',?,?)",
                           [("Food", 12500), ("Travel", 4500), ("Shopping", 5000)])
            db.commit()
        with patch("app.date") as clock:
            clock.today.return_value = date(2026, 2, 11)
            clock.fromisoformat.side_effect = date.fromisoformat
            page = self.client.get("/review?search=none&category=Travel").get_data(as_text=True)
            self.assertIn('value="2026-01"', page)
            self.assertIn("Previous month · 2025-12", page)
            self.assertIn("Rs. 195.00", page)
            self.assertIn("Rs. 95.00 more", page)
            self.assertIn("Rs. 15.00 over budget", page)
            self.assertIn("Over by Rs. 25.00", page)
            self.assertIn("At target", page)
            self.assertIn("Within budget", page)
            self.assertIn("Shopping", page)
            self.assertIn("Rs. 145.00 less", self.client.get("/review?month=2026-02").get_data(as_text=True))
            self.assertEqual(self.client.get("/review?month=2026-03").status_code, 400)
            self.assertEqual(self.client.get("/review?month=bad").status_code, 400)

    def test_old_recurring_rule_catches_up_without_blocking_other_bills(self):
        csrf = self.login()
        today = date.today().replace(day=1)
        old_month = today.replace(year=today.year - 10).strftime("%Y-%m")
        form = {"csrf_token": csrf, "name": "Old bill", "category": "Food", "amount": "1.50",
                "day_of_month": "1", "start_month": old_month}
        self.assertEqual(self.client.post("/recurring", data=form).status_code, 302)
        self.assertEqual(self.client.post("/recurring", data=dict(form, name="New bill",
                         start_month=today.strftime("%Y-%m"))).status_code, 302)
        generated = self.client.post("/recurring/generate", data={"csrf_token": csrf})
        self.assertEqual(generated.json, {"created": 121})
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT expense_date FROM expenses WHERE name='New bill'").fetchone()[0],
                             today.isoformat())
            db.execute("DELETE FROM expenses WHERE id=(SELECT MIN(id) FROM expenses WHERE name='Old bill')")
            db.commit()
        self.assertEqual(self.client.post("/recurring/generate", data={"csrf_token": csrf}).json, {"created": 1})
        self.assertEqual(self.client.post("/recurring/generate", data={"csrf_token": csrf}).json, {"created": 0})

    def test_csv_roundtrip_rejects_duplicate_and_invalid(self):
        csrf = self.login()
        self.client.post("/add", data={"csrf_token": csrf, "name": "=SUM(1,2)",
            "category": "Food", "amount": "3.45", "expense_date": "2026-01-15"})
        exported = self.client.get("/export.csv").data
        self.assertEqual(list(csv.reader(StringIO(exported.decode())))[1][1], "'=SUM(1,2)")
        self.client.post("/logout", data={"csrf_token": csrf})
        csrf = self.login("bob")
        imported = self.client.post("/import.csv", data={"csrf_token": csrf,
            "file": (BytesIO(exported), "expenses.csv")}, content_type="multipart/form-data")
        self.assertEqual(imported.status_code, 302)
        duplicate = self.client.post("/import.csv", data={"csrf_token": csrf,
            "file": (BytesIO(exported), "expenses.csv")}, content_type="multipart/form-data")
        self.assertEqual(duplicate.status_code, 400)
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT name FROM expenses WHERE user_id=2").fetchone()[0], "=SUM(1,2)")
        bad = exported + b"2026-01-16,Bad,Food,3.456,2026-01-16T00:00:00+00:00\r\n"
        self.assertEqual(self.client.post("/import.csv", data={"csrf_token": csrf,
            "file": (BytesIO(bad), "expenses.csv")}, content_type="multipart/form-data").status_code, 400)
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM expenses WHERE user_id=2").fetchone()[0], 1)

    def test_bank_statement_preview_selection_and_import(self):
        path = "/import/bank"
        self.assertEqual(self.client.get(path).status_code, 302)
        csrf = self.login()
        self.assertIn('href="/import/bank"', self.client.get("/import.csv").get_data(as_text=True))
        import_page = self.client.get(path).get_data(as_text=True)
        self.assertIn("Amount or debit column", import_page)
        self.assertIn("Default category", import_page)
        self.client.post("/add", data={"csrf_token": csrf, "name": "Coffee Shop", "category": "Food",
                                      "amount": "375.00", "expense_date": "2026-11-01"})
        raw = (BANK_FIXTURES / "signed-amount.csv").read_bytes()
        mapping = {"date_column": "0", "description_column": "1", "amount_column": "3",
                   "date_format": "%d/%m/%Y", "expense_sign": "negative", "category": "Food"}

        def post(action, statement=raw, **fields):
            data = dict(mapping, csrf_token=csrf, action=action, separator="comma",
                        file=(BytesIO(statement), "bank.csv"))
            return self.client.post(path, data=dict(data, **fields))

        self.assertEqual(post("inspect").json["headers"], ["Posting date", "Narrative", "Balance", "Transaction"])
        preview = post("preview")
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.headers["Cache-Control"], "no-store")
        self.assertEqual(preview.json["skipped"], 1)
        self.assertEqual([(row["row"], row["amount"], row["duplicate"]) for row in preview.json["expenses"]],
                         [(2, "375.00", True), (3, "1,250.00", False), (4, "1,250.00", True)])
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM expenses").fetchone()[0], 1)
        token = preview.json["preview"]
        self.assertEqual(post("commit", preview=token, selected_rows="3", category="Travel").status_code, 400)
        self.assertEqual(post("commit", preview=token, selected_rows="5").status_code, 400)
        self.assertEqual(post("commit", preview=token, selected_rows="3", csrf_token="").status_code, 400)
        self.client.post("/logout", data={"csrf_token": csrf})
        csrf = self.login("bob")
        self.assertFalse(post("preview").json["expenses"][0]["duplicate"])
        self.assertEqual(post("commit", preview=token, selected_rows="3").status_code, 400)
        self.client.post("/logout", data={"csrf_token": csrf})
        csrf = self.login()
        token = post("preview").json["preview"]
        self.assertEqual(post("commit", preview=token, selected_rows="3",
                              category_overrides='{"2":"Travel"}').status_code, 400)
        self.assertEqual(post("commit", preview=token, selected_rows="3",
                              category_overrides='{"3":"Other account category"}').status_code, 400)
        self.assertEqual(post("commit", preview=token, selected_rows="3",
                              category_overrides='{"3":"Travel"}').json, {"redirect": "/"})
        self.assertEqual(post("commit", preview=token, selected_rows="3").status_code, 400)
        with closing(connect(self.path)) as db:
            stored = db.execute("SELECT user_id,name,amount_cents,expense_date,category FROM expenses ORDER BY id").fetchall()
            self.assertEqual(list(map(tuple, stored)), [(1, "Coffee Shop", 37500, "2026-11-01", "Food"),
                                                        (1, "Grocery", 125000, "2026-11-02", "Travel")])

    def test_bank_debit_column_and_duplicate_added_after_preview(self):
        csrf = self.login()
        statement = (BANK_FIXTURES / "debit-column.csv").read_bytes()

        def post(action, raw=statement, **fields):
            data = {"csrf_token": csrf, "action": action, "file": (BytesIO(raw), "bank.csv"),
                    "separator": "semicolon", "date_column": "0", "description_column": "1", "amount_column": "2",
                    "date_format": "%Y-%m-%d", "expense_sign": "positive", "category": "Travel"}
            return self.client.post("/import/bank", data=dict(data, **fields))

        invalid = post("preview", (BANK_FIXTURES / "invalid-amount.csv").read_bytes())
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("Row 2", invalid.json["error"])
        preview = post("preview").json
        self.assertEqual(preview["skipped"], 1)
        self.client.post("/add", data={"csrf_token": csrf, "name": "Bus fare", "category": "Travel",
                                      "amount": "42.15", "expense_date": "2026-11-01"})
        outdated = post("commit", preview=preview["preview"], selected_rows="2")
        self.assertEqual(outdated.status_code, 400)
        self.assertIn("New possible duplicates", outdated.json["error"])
        preview = post("preview").json
        self.assertTrue(preview["expenses"][0]["duplicate"])
        self.assertEqual(post("commit", preview=preview["preview"], selected_rows="2").status_code, 200)

    def test_verified_backup_restore_and_v2_upgrade(self):
        v2 = APP_DIR / f".test-v2-{uuid4().hex}.sqlite3"
        self.extra_test_stems.append(v2.stem)
        self.addCleanup(lambda: v2.unlink(missing_ok=True))
        with closing(sqlite3.connect(v2)) as db:
            db.execute("CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT, password TEXT)")
            db.execute("CREATE TABLE expenses(id INTEGER PRIMARY KEY, name TEXT, category TEXT, amount_cents INTEGER, user_id INTEGER, legacy_user_id INTEGER, expense_date TEXT, created_at TEXT)")
            db.execute("CREATE TABLE categories(id INTEGER PRIMARY KEY, user_id INTEGER, name TEXT)")
            db.execute("CREATE TABLE budgets(user_id INTEGER, month TEXT, amount_cents INTEGER)")
            db.execute("CREATE TABLE login_attempts(key TEXT, failures INTEGER, window_start INTEGER)")
            db.execute("INSERT INTO users VALUES (1,'alice','hash')")
            db.execute("INSERT INTO expenses VALUES (1,'Old','Food',1234,NULL,99,NULL,'2020-01-01')")
            db.execute("INSERT INTO categories VALUES (1,1,'Food')")
            db.execute("INSERT INTO budgets VALUES (1,'2026-01',5000)")
            db.execute("PRAGMA user_version=2")
            db.commit()
        report = migrate(v2)
        self.assertTrue(Path(report["backup"]).is_file())
        with closing(connect(v2)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 4)
            self.assertIn("email", {row[1] for row in db.execute("PRAGMA table_info(users)")})
            row = db.execute("SELECT user_id,amount_cents FROM expenses").fetchone()
            self.assertIsNone(row["user_id"])
            self.assertEqual(row["amount_cents"], 1234)
            self.assertEqual(db.execute("SELECT amount_cents FROM budgets").fetchone()[0], 5000)
        saved = backup_database(self.path)
        self.assertFalse(restore_database(saved, self.path)["applied"])
        with closing(connect(self.path)) as db:
            db.execute("INSERT INTO expenses(name,category,amount_cents,user_id,expense_date,created_at) VALUES ('New','Food',100,1,'2026-01-01','now')")
            db.commit()
        restored = restore_database(saved, self.path, apply=True)
        self.assertTrue(Path(restored["previous_backup"]).is_file())
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM expenses").fetchone()[0], 0)

    def test_v3_migration_preserves_accounts_and_expenses(self):
        with closing(connect(self.path)) as db:
            db.execute("INSERT INTO expenses(name,category,amount_cents,user_id,expense_date,created_at) "
                       "VALUES ('Lunch','Food',1234,1,'2026-10-01','now')")
            db.execute("DROP TABLE email_verification_tokens")
            db.execute("DROP TABLE auth_rate_limits")
            db.execute("DROP INDEX idx_users_email")
            db.execute("ALTER TABLE users DROP COLUMN email_verified_at")
            db.execute("ALTER TABLE users DROP COLUMN email")
            db.execute("PRAGMA user_version=3")
            db.commit()
        report = migrate(self.path)
        self.assertTrue(Path(report["backup"]).is_file())
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 4)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM users").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT amount_cents FROM expenses WHERE name='Lunch'").fetchone()[0], 1234)
            self.assertIsNone(db.execute("SELECT email FROM users WHERE username='alice'").fetchone()[0])
