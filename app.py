"""Expense Tracker Flask application. Run setup_db.py before starting."""

import csv
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from functools import wraps
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time
from urllib.parse import urlsplit

from flask import (Flask, abort, flash, g, redirect, render_template, request,
                   Response, jsonify, session, url_for)
from email_validator import EmailNotValidError, validate_email
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.exceptions import HTTPException, SecurityError
from werkzeug.security import check_password_hash, generate_password_hash

from bank_csv import DATE_FORMATS, DELIMITERS, MAX_BYTES, map_expenses, possible_duplicates, read_statement
from db import DEFAULT_CATEGORIES, SCHEMA_VERSION, connect
from email_delivery import EmailDeliveryError, send_email
from expense_amounts import parse_amount
from monthly_review import category_spending, monthly_review
from recurring import generate_due, next_due_date, upcoming_bills


APP_DIR = Path(__file__).resolve().parent
SORTS = {
    "date_desc": "expense_date DESC, id DESC",
    "date_asc": "expense_date ASC, id ASC",
    "amount_desc": "amount_cents DESC, id DESC",
    "amount_asc": "amount_cents ASC, id ASC",
    "name": "name COLLATE NOCASE ASC, id DESC",
}
PAGE_SIZE = 20


def _saved_windows_secret_key():
    """Read a persisted user variable when an already-open terminal has stale env."""
    if os.name != "nt":
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as user_env:
            value, _ = winreg.QueryValueEx(user_env, "FLASK_SECRET_KEY")
        return value if isinstance(value, str) else None
    except OSError:
        return None


def configured_secret_key():
    return os.environ.get("FLASK_SECRET_KEY") or _saved_windows_secret_key()


def money(cents):
    return f"{cents // 100:,}.{cents % 100:02d}"


def budget_tone_for(spent, target):
    if spent * 100 >= target * 80:
        return "high"
    if spent * 100 >= target * 50:
        return "mid"
    return "low"


def static_version(filename):
    return (APP_DIR / "static" / filename).stat().st_mtime_ns


def valid_date(raw):
    try:
        value = date.fromisoformat(raw)
        if value.isoformat() != raw:
            raise ValueError
        return value
    except (TypeError, ValueError) as exc:
        raise ValueError("Enter a valid expense date.") from exc


def valid_month(raw):
    try:
        value = date.fromisoformat(raw + "-01")
        if value.isoformat()[:7] != raw:
            raise ValueError
        return value
    except (TypeError, ValueError) as exc:
        raise ValueError("Enter a valid month.") from exc


def password_error(password):
    if not 12 <= len(password) <= 128:
        return "Password must be 12 to 128 characters."
    if not any(c.isalpha() for c in password) or not any(c.isdigit() for c in password):
        return "Password must contain a letter and a number."
    return None


def get_db():
    if "db" not in g:
        g.db = connect(g.app_db_path)
    return g.db


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("login"))
        user = get_db().execute("SELECT auth_version FROM users WHERE id=?", (session["user_id"],)).fetchone()
        if user is None or session.get("auth_version", 0) != user["auth_version"]:
            session.clear()
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


def categories_for(user_id):
    return [row[0] for row in get_db().execute(
        "SELECT name FROM categories WHERE user_id=? ORDER BY name COLLATE NOCASE", (user_id,))]


def valid_category_name(name):
    return 1 <= len(name) <= 40 and all(ord(c) >= 32 for c in name)


def expense_form_data(user_id):
    values = {key: request.form.get(key, "").strip() for key in
              ("name", "category", "amount", "expense_date")}
    errors = {}
    if not values["name"] or len(values["name"]) > 120:
        errors["name"] = "Enter a name of 1 to 120 characters."
    if values["category"] not in categories_for(user_id):
        errors["category"] = "Choose one of your categories."
    try:
        cents = parse_amount(values["amount"])
    except ValueError as exc:
        errors["amount"] = str(exc)
        cents = None
    try:
        valid_date(values["expense_date"])
    except ValueError as exc:
        errors["expense_date"] = str(exc)
    return values, errors, cents


def insert_expense(user_id, values, cents):
    db = get_db()
    db.execute("""INSERT INTO expenses (name, category, amount_cents, user_id, expense_date, created_at)
        VALUES (?, ?, ?, ?, ?, ?)""", (values["name"], values["category"], cents, user_id,
        values["expense_date"], datetime.now(timezone.utc).isoformat(timespec="seconds")))
    db.commit()


def filters_from_request(user_id):
    values = {key: request.args.get(key, "").strip() for key in
              ("search", "category", "month", "date_from", "date_to", "sort")}
    if len(values["search"]) > 120:
        abort(400, "Search is too long.")
    if values["category"] and values["category"] not in categories_for(user_id):
        abort(400, "Unknown category.")
    if values["month"]:
        try:
            valid_month(values["month"])
        except ValueError:
            abort(400, "Invalid month.")
    for key in ("date_from", "date_to"):
        if values[key]:
            try:
                valid_date(values[key])
            except ValueError:
                abort(400, "Invalid date range.")
    if values["date_from"] and values["date_to"] and values["date_from"] > values["date_to"]:
        abort(400, "Start date must precede end date.")
    values["sort"] = values["sort"] if values["sort"] in SORTS else "date_desc"
    where = ["user_id = ?"]
    params = [user_id]
    if values["search"]:
        where.append("name LIKE ? ESCAPE '\\'")
        escaped = values["search"].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params.append(f"%{escaped}%")
    if values["category"]:
        where.append("category = ?")
        params.append(values["category"])
    if values["month"]:
        where.append("substr(expense_date, 1, 7) = ?")
        params.append(values["month"])
    if values["date_from"]:
        where.append("expense_date >= ?")
        params.append(values["date_from"])
    if values["date_to"]:
        where.append("expense_date <= ?")
        params.append(values["date_to"])
    return values, " AND ".join(where), params


def expense_or_404(expense_id, user_id):
    row = get_db().execute("SELECT * FROM expenses WHERE id=? AND user_id=?",
                           (expense_id, user_id)).fetchone()
    if row is None:
        abort(404)
    return row


def _login_key(username):
    ip = request.remote_addr or "unknown"
    return hashlib.sha256(f"{ip}|{username.casefold()}".encode()).hexdigest()


def normalized_email(raw):
    try:
        return validate_email((raw or "").strip(), check_deliverability=False).normalized
    except EmailNotValidError as exc:
        raise ValueError("Enter a valid email address.") from exc


def rate_limit(action, identity, maximum, seconds):
    """Count requests across sessions without trusting client-supplied IP headers."""
    now = int(time.time())
    key = hashlib.sha256(f"{action}|{request.remote_addr or 'unknown'}|{identity}".encode()).hexdigest()
    db = get_db()
    db.execute("DELETE FROM auth_rate_limits WHERE window_start < ?", (now - 86400,))
    row = db.execute("SELECT attempts,window_start FROM auth_rate_limits WHERE key=?", (key,)).fetchone()
    if row and row["window_start"] > now - seconds and row["attempts"] >= maximum:
        abort(429, "Too many requests. Please try again later.")
    attempts = row["attempts"] + 1 if row and row["window_start"] > now - seconds else 1
    start = row["window_start"] if row and row["window_start"] > now - seconds else now
    db.execute("""INSERT INTO auth_rate_limits(key,attempts,window_start) VALUES (?,?,?)
        ON CONFLICT(key) DO UPDATE SET attempts=excluded.attempts,
        window_start=excluded.window_start""", (key, attempts, start))
    db.commit()


def new_email_token(db, user_id, email):
    now = int(time.time())
    token = secrets.token_urlsafe(32)
    db.execute("UPDATE email_verification_tokens SET used_at=? WHERE user_id=? AND used_at IS NULL",
               (now, user_id))
    db.execute("""INSERT INTO email_verification_tokens
        (token_hash,user_id,target_email,expires_at) VALUES (?,?,?,?)""",
        (hashlib.sha256(token.encode()).hexdigest(), user_id, email, now + 86400))
    return token


def revoke_reset_tokens(db, user_id, now):
    db.execute("UPDATE account_tokens SET used_at=? WHERE user_id=? AND used_at IS NULL", (now, user_id))


def new_reset_token(db, user_id):
    now = int(time.time())
    token = secrets.token_urlsafe(32)
    revoke_reset_tokens(db, user_id, now)
    db.execute("""INSERT INTO account_tokens(token_hash,user_id,purpose,expires_at)
        VALUES (?,?,'password_reset',?)""",
        (hashlib.sha256(token.encode()).hexdigest(), user_id, now + 900))
    return token


def send_account_email(app, recipient, subject, message):
    send_email(app.config["EMAIL_PROVIDER"], app.config["EMAIL_API_KEY"],
               app.config["EMAIL_FROM"], recipient, subject, message)


def create_app(test_config=None):
    app = Flask(__name__)
    trusted_hosts = [host.strip().lower() for host in os.environ.get("EXPENSE_TRUSTED_HOSTS", "").split(",")
                     if host.strip()]
    email_provider = os.environ.get("EXPENSE_EMAIL_PROVIDER", "").strip().lower()
    email_key = os.environ.get("EXPENSE_EMAIL_API_KEY", "").strip()
    email_from = os.environ.get("EXPENSE_EMAIL_FROM", "").strip()
    public_base = os.environ.get("EXPENSE_PUBLIC_BASE_URL", "").strip().rstrip("/")
    email_parts = (email_provider, email_key, email_from, public_base)
    if any(email_parts) and not all(email_parts):
        raise RuntimeError("Set EXPENSE_EMAIL_PROVIDER, EXPENSE_EMAIL_API_KEY, "
                           "EXPENSE_EMAIL_FROM, and EXPENSE_PUBLIC_BASE_URL together.")
    if email_provider:
        if email_provider not in {"brevo", "resend"}:
            raise RuntimeError("EXPENSE_EMAIL_PROVIDER must be brevo or resend.")
        try:
            normalized_email(email_from)
        except ValueError as exc:
            raise RuntimeError("EXPENSE_EMAIL_FROM must be a valid verified sender address.") from exc
        parsed = urlsplit(public_base)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path or parsed.query or parsed.fragment):
            raise RuntimeError("EXPENSE_PUBLIC_BASE_URL must be an HTTPS origin without a path.")
        if trusted_hosts and parsed.hostname.lower() not in {host.lower() for host in trusted_hosts}:
            raise RuntimeError("EXPENSE_PUBLIC_BASE_URL must match EXPENSE_TRUSTED_HOSTS.")
    app.config.update(
        SECRET_KEY=configured_secret_key(),
        DATABASE=os.environ.get("EXPENSE_DB_PATH", str(APP_DIR / "expenses.db")),
        REGISTRATION_ENABLED=os.environ.get("EXPENSE_ALLOW_REGISTRATION", "1") == "1",
        EMAIL_ENABLED=bool(email_provider),
        EMAIL_PROVIDER=email_provider,
        EMAIL_API_KEY=email_key,
        EMAIL_FROM=email_from,
        PUBLIC_BASE_URL=public_base,
        TRUSTED_HOSTS=trusted_hosts or None,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("FLASK_COOKIE_SECURE") == "1",
        PERMANENT_SESSION_LIFETIME=timedelta(days=30),
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,
        TEMPLATES_AUTO_RELOAD=True,
    )
    if test_config:
        app.config.update(test_config)
    secret = app.config["SECRET_KEY"]
    if not secret or len(secret) < 32:
        raise RuntimeError("Set FLASK_SECRET_KEY to a random value of at least 32 characters.")
    db_path = Path(app.config["DATABASE"])
    db_path = (db_path if db_path.is_absolute() else APP_DIR / db_path).resolve()
    if not db_path.exists():
        raise RuntimeError(f"Database missing: {db_path}. Run python setup_db.py first.")
    with closing(connect(db_path)) as db:
        if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise RuntimeError("Database migration required. Run python setup_db.py first.")

    @app.before_request
    def before_request():
        g.app_db_path = db_path
        if request.endpoint == "register" and not app.config["REGISTRATION_ENABLED"]:
            abort(404)
        protected = {"index", "add", "edit", "delete", "add_category", "manage_categories", "rename_category", "merge_category", "delete_category", "budget", "reset_budget", "category_budget", "reset_category_budget", "export_csv", "import_csv", "import_bank_csv", "logout", "settings", "settings_email", "recurring", "edit_recurring", "toggle_recurring", "delete_recurring", "generate_recurring"}
        if request.endpoint in protected and "user_id" not in session:
            return redirect(url_for("login"))
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            submitted = request.form.get("csrf_token", "")
            stored = session.get("csrf_token", "")
            if not stored or not secrets.compare_digest(submitted, stored):
                abort(400, "Invalid CSRF token. Refresh the page and try again.")

    @app.teardown_appcontext
    def close_db(_error):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    @app.context_processor
    def template_helpers():
        return {"csrf_token": csrf_token, "money": money,
                "static_version": static_version,
                "registration_enabled": app.config["REGISTRATION_ENABLED"],
                "email_enabled": app.config["EMAIL_ENABLED"]}

    @app.after_request
    def security_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        if request.endpoint in {"password_reset", "verify_email"}:
            response.headers["Referrer-Policy"] = "no-referrer"
        if request.endpoint in {"password_reset", "verify_email", "import_bank_csv"}:
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.route("/", methods=["GET", "POST"])
    @login_required
    def index():
        user_id = session["user_id"]
        quick_values = {"expense_date": date.today().isoformat()}
        quick_errors = {}
        if request.method == "POST":
            quick_values, quick_errors, cents = expense_form_data(user_id)
            if not quick_errors:
                insert_expense(user_id, quick_values, cents)
                flash("Expense added.", "success")
                return redirect(url_for("index"))

        values, where, params = filters_from_request(user_id)
        db = get_db()
        categories = categories_for(user_id)
        recent_categories = [row[0] for row in db.execute("""SELECT c.name
            FROM categories c JOIN expenses e ON e.user_id=c.user_id AND e.category=c.name
            WHERE c.user_id=? GROUP BY c.name ORDER BY MAX(e.id) DESC LIMIT 3""", (user_id,))]
        summary = db.execute(f"""SELECT COUNT(*) AS count, COALESCE(SUM(amount_cents),0) AS total,
            COALESCE(MAX(amount_cents),0) AS highest, COUNT(DISTINCT category) AS category_count
            FROM expenses WHERE {where}""", params).fetchone()
        category_rows = db.execute(f"""SELECT category, SUM(amount_cents) AS cents
            FROM expenses WHERE {where} GROUP BY category ORDER BY cents DESC""", params).fetchall()
        trend_rows = db.execute(f"""SELECT COALESCE(substr(expense_date,1,7),'Undated') AS month,
            SUM(amount_cents) AS cents FROM expenses WHERE {where}
            GROUP BY month ORDER BY month""", params).fetchall()
        try:
            page = max(1, int(request.args.get("page", "1")))
        except ValueError:
            abort(400, "Invalid page.")
        page_count = max(1, (summary["count"] + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(page, page_count)
        expenses = db.execute(f"""SELECT * FROM expenses WHERE {where}
            ORDER BY {SORTS[values['sort']]} LIMIT ? OFFSET ?""",
            [*params, PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()
        budget_start = valid_month(values["month"]) if values["month"] else date.today().replace(day=1)
        budget_month = budget_start.isoformat()[:7]
        budget_row = db.execute("SELECT amount_cents FROM budgets WHERE user_id=? AND month=?",
                                (user_id, budget_month)).fetchone()
        spending_by_category = category_spending(db, user_id, budget_start)
        budget_spent = sum(spending_by_category.values())
        budget_tone = budget_tone_for(budget_spent, budget_row["amount_cents"]) if budget_row else None
        category_targets = []
        for row in db.execute("""SELECT category,amount_cents FROM category_budgets
            WHERE user_id=? AND month=? ORDER BY category COLLATE NOCASE""", (user_id, budget_month)):
            spent = spending_by_category.get(row["category"], 0)
            category_targets.append({"category": row["category"], "amount": row["amount_cents"],
                                     "spent": spent, "tone": budget_tone_for(spent, row["amount_cents"])})
        period_parts = []
        if values["month"]:
            period_parts.append(values["month"])
        if values["date_from"] or values["date_to"]:
            period_parts.append(f"{values['date_from'] or 'Beginning'} to {values['date_to'] or 'Today'}")
        period = ", ".join(period_parts) or "All dates"
        return render_template("index.html", expenses=expenses, filters=values, period=period,
            categories=categories, recent_categories=recent_categories, quick_values=quick_values,
            quick_errors=quick_errors, total=summary["total"],
            expense_count=summary["count"], category_count=summary["category_count"],
            highest_expense=summary["highest"],
            labels=[r["category"] for r in category_rows],
            amounts=[r["cents"] / 100 for r in category_rows],
            trend_labels=[r["month"] for r in trend_rows],
            trend_amounts=[r["cents"] / 100 for r in trend_rows],
            page=page, page_count=page_count, budget_month=budget_month,
            budget_amount=budget_row[0] if budget_row else None, budget_spent=budget_spent,
            budget_tone=budget_tone, category_targets=category_targets), 400 if quick_errors else 200

    @app.errorhandler(HTTPException)
    def request_error(error):
        response = error.get_response()
        if (isinstance(error, SecurityError) or request.path.startswith("/static/")
                or (request.endpoint == "import_bank_csv" and request.method == "POST")):
            return response
        title, detail = {
            400: ("Check your request", error.description),
            403: ("Access unavailable", error.description),
            404: ("Page not found", "The page may have moved, or it may be unavailable to your account."),
            405: ("Action unavailable", "Open the page and try the action again."),
            413: ("File too large", "Choose a smaller file and try again."),
            429: ("Try again later", error.description),
            500: ("Something went wrong", "The page could not load. Please try again shortly."),
        }.get(error.code, (error.name, error.description))
        response.set_data(render_template("error.html", title=title, detail=detail))
        return response

    @app.get("/review")
    @login_required
    def review():
        current_month = date.today().replace(day=1)
        default = (current_month - timedelta(days=1)).replace(day=1)
        field = request.args.get("month", "")
        error = None
        summary = None
        try:
            month = valid_month(field) if field else default
            if month > current_month:
                raise ValueError("Choose the current month or an earlier month.")
        except ValueError as exc:
            error = str(exc)
        else:
            summary = monthly_review(get_db(), session["user_id"], month)
        return render_template("review.html", summary=summary, error=error,
                               selected_month=summary["month"] if summary else default.isoformat()[:7],
                               current_month=current_month.isoformat()[:7]), 400 if error else 200

    @app.route("/add", methods=["GET", "POST"])
    @login_required
    def add():
        user_id = session["user_id"]
        values = {"name": "", "category": "", "amount": "", "expense_date": date.today().isoformat()}
        errors = {}
        if request.method == "POST":
            values, errors, cents = expense_form_data(user_id)
            if not errors:
                insert_expense(user_id, values, cents)
                flash("Expense added.", "success")
                return redirect(url_for("index"))
        return render_template("add.html", values=values, errors=errors,
                               categories=categories_for(user_id)), 400 if errors else 200

    @app.route("/edit/<int:id>", methods=["GET", "POST"])
    @login_required
    def edit(id):
        user_id = session["user_id"]
        expense = expense_or_404(id, user_id)
        values = {"name": expense["name"], "category": expense["category"],
                  "amount": money(expense["amount_cents"]).replace(",", ""),
                  "expense_date": expense["expense_date"] or ""}
        errors = {}
        if request.method == "POST":
            values, errors, cents = expense_form_data(user_id)
            if not errors:
                db = get_db()
                db.execute("""UPDATE expenses SET name=?, category=?, amount_cents=?, expense_date=?
                    WHERE id=? AND user_id=?""",
                    (values["name"], values["category"], cents, values["expense_date"], id, user_id))
                db.commit()
                flash("Expense updated.", "success")
                return redirect(url_for("index"))
        return render_template("edit.html", values=values, errors=errors,
                               categories=categories_for(user_id)), 400 if errors else 200

    @app.post("/delete/<int:id>")
    @login_required
    def delete(id):
        expense_or_404(id, session["user_id"])
        db = get_db()
        db.execute("DELETE FROM expenses WHERE id=? AND user_id=?", (id, session["user_id"]))
        db.commit()
        flash("Expense deleted.", "success")
        return redirect(url_for("index"))

    @app.post("/categories")
    @login_required
    def add_category():
        name = request.form.get("name", "").strip()
        destination = "manage_categories" if request.form.get("return_to") == "manage" else "add"
        if not valid_category_name(name):
            flash("Category must be 1 to 40 printable characters.", "error")
            return redirect(url_for(destination))
        db = get_db()
        if db.execute("SELECT 1 FROM categories WHERE user_id=? AND name=? COLLATE NOCASE",
                      (session["user_id"], name)).fetchone():
            flash("Category already exists.", "error")
            return redirect(url_for(destination))
        db.execute("INSERT INTO categories(user_id,name) VALUES (?,?)", (session["user_id"], name))
        db.commit()
        flash("Category added.", "success")
        return redirect(url_for(destination))

    @app.get("/categories/manage")
    @login_required
    def manage_categories():
        rows = get_db().execute("""SELECT c.id,c.name,
            (SELECT COUNT(*) FROM expenses e WHERE e.user_id=c.user_id AND e.category=c.name) AS expense_count,
            (SELECT COUNT(*) FROM recurring_rules r WHERE r.user_id=c.user_id AND r.category=c.name) AS recurring_count,
            (SELECT COUNT(*) FROM category_budgets b WHERE b.user_id=c.user_id AND b.category=c.name) AS budget_count
            FROM categories c WHERE c.user_id=? ORDER BY c.name COLLATE NOCASE""",
            (session["user_id"],)).fetchall()
        return render_template("categories.html", categories=rows)

    @app.post("/categories/<int:category_id>/rename")
    @login_required
    def rename_category(category_id):
        user_id = session["user_id"]
        db = get_db()
        category = db.execute("SELECT name FROM categories WHERE id=? AND user_id=?",
                              (category_id, user_id)).fetchone()
        if category is None:
            abort(404)
        new_name = request.form.get("name", "").strip()
        if not valid_category_name(new_name):
            flash("Category must be 1 to 40 printable characters.", "error")
        elif db.execute("SELECT 1 FROM categories WHERE user_id=? AND name=? COLLATE NOCASE AND id<>?",
                        (user_id, new_name, category_id)).fetchone():
            flash("That category already exists. Use Merge to combine them.", "error")
        else:
            old_name = category["name"]
            db.execute("UPDATE expenses SET category=? WHERE user_id=? AND category=?",
                       (new_name, user_id, old_name))
            db.execute("UPDATE recurring_rules SET category=? WHERE user_id=? AND category=?",
                       (new_name, user_id, old_name))
            db.execute("UPDATE category_budgets SET category=? WHERE user_id=? AND category=?",
                       (new_name, user_id, old_name))
            db.execute("UPDATE categories SET name=? WHERE id=? AND user_id=?",
                       (new_name, category_id, user_id))
            db.commit()
            flash("Category renamed across expenses and budgets.", "success")
        return redirect(url_for("manage_categories"))

    @app.post("/categories/<int:category_id>/merge")
    @login_required
    def merge_category(category_id):
        user_id = session["user_id"]
        db = get_db()
        source = db.execute("SELECT name FROM categories WHERE id=? AND user_id=?",
                            (category_id, user_id)).fetchone()
        target_id = request.form.get("target_id", type=int)
        target = db.execute("SELECT name FROM categories WHERE id=? AND user_id=?",
                            (target_id, user_id)).fetchone()
        if source is None or target is None:
            abort(404)
        if category_id == target_id:
            flash("Choose a different category to merge into.", "error")
            return redirect(url_for("manage_categories"))
        old_name, new_name = source["name"], target["name"]
        db.execute("UPDATE expenses SET category=? WHERE user_id=? AND category=?",
                   (new_name, user_id, old_name))
        db.execute("UPDATE recurring_rules SET category=? WHERE user_id=? AND category=?",
                   (new_name, user_id, old_name))
        db.execute("""INSERT INTO category_budgets(user_id,month,category,amount_cents)
            SELECT user_id,month,?,amount_cents FROM category_budgets
            WHERE user_id=? AND category=?
            ON CONFLICT(user_id,month,category) DO UPDATE
            SET amount_cents=amount_cents+excluded.amount_cents""", (new_name, user_id, old_name))
        db.execute("DELETE FROM category_budgets WHERE user_id=? AND category=?", (user_id, old_name))
        db.execute("DELETE FROM categories WHERE id=? AND user_id=?", (category_id, user_id))
        db.commit()
        flash("Categories merged. Their monthly targets were combined.", "success")
        return redirect(url_for("manage_categories"))

    @app.post("/categories/<int:category_id>/delete")
    @login_required
    def delete_category(category_id):
        user_id = session["user_id"]
        db = get_db()
        category = db.execute("SELECT name FROM categories WHERE id=? AND user_id=?",
                              (category_id, user_id)).fetchone()
        if category is None:
            abort(404)
        name = category["name"]
        in_use = any(db.execute(f"SELECT 1 FROM {table} WHERE user_id=? AND category=? LIMIT 1",
                                (user_id, name)).fetchone()
                     for table in ("expenses", "recurring_rules", "category_budgets"))
        if in_use:
            flash("Category is in use. Merge it into another category first.", "error")
        elif db.execute("SELECT COUNT(*) FROM categories WHERE user_id=?", (user_id,)).fetchone()[0] <= 1:
            flash("Keep at least one category.", "error")
        else:
            db.execute("DELETE FROM categories WHERE id=? AND user_id=?", (category_id, user_id))
            db.commit()
            flash("Unused category removed.", "success")
        return redirect(url_for("manage_categories"))

    @app.post("/budget")
    @login_required
    def budget():
        month = request.form.get("month", "")
        return_filters = request.args.to_dict(flat=True)
        return_filters["month"] = month
        try:
            valid_month(month)
            cents = parse_amount(request.form.get("amount"))
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index", **request.args.to_dict(flat=True)))
        db = get_db()
        db.execute("""INSERT INTO budgets(user_id,month,amount_cents) VALUES (?,?,?)
            ON CONFLICT(user_id,month) DO UPDATE SET amount_cents=excluded.amount_cents""",
            (session["user_id"], month, cents))
        db.commit()
        flash("Monthly budget saved.", "success")
        return redirect(url_for("index", **return_filters))

    @app.post("/budget/reset")
    @login_required
    def reset_budget():
        month = request.form.get("month", "")
        try:
            valid_month(month)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index", **request.args.to_dict(flat=True)))
        db = get_db()
        db.execute("DELETE FROM budgets WHERE user_id=? AND month=?", (session["user_id"], month))
        db.commit()
        flash("Monthly target reset.", "success")
        return_filters = request.args.to_dict(flat=True)
        return_filters["month"] = month
        return redirect(url_for("index", **return_filters))

    @app.post("/budget/category")
    @login_required
    def category_budget():
        month = request.form.get("month", "")
        category = request.form.get("category", "")
        try:
            valid_month(month)
            cents = parse_amount(request.form.get("amount"))
            if category not in categories_for(session["user_id"]):
                raise ValueError("Choose one of your categories.")
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index", **request.args.to_dict(flat=True)))
        db = get_db()
        db.execute("""INSERT INTO category_budgets(user_id,month,category,amount_cents)
            VALUES (?,?,?,?) ON CONFLICT(user_id,month,category)
            DO UPDATE SET amount_cents=excluded.amount_cents""",
            (session["user_id"], month, category, cents))
        db.commit()
        flash("Category target saved.", "success")
        return_filters = request.args.to_dict(flat=True)
        return_filters["month"] = month
        return redirect(url_for("index", **return_filters))

    @app.post("/budget/category/reset")
    @login_required
    def reset_category_budget():
        month = request.form.get("month", "")
        try:
            valid_month(month)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index", **request.args.to_dict(flat=True)))
        db = get_db()
        db.execute("DELETE FROM category_budgets WHERE user_id=? AND month=? AND category=?",
                   (session["user_id"], month, request.form.get("category", "")))
        db.commit()
        flash("Category target reset.", "success")
        return_filters = request.args.to_dict(flat=True)
        return_filters["month"] = month
        return redirect(url_for("index", **return_filters))

    def recurring_values():
        values = {key: request.form.get(key, "").strip() for key in
                  ("name", "category", "amount", "day_of_month", "start_month", "end_month")}
        errors = []
        if not 1 <= len(values["name"]) <= 120:
            errors.append("Enter a name of 1 to 120 characters.")
        if values["category"] not in categories_for(session["user_id"]):
            errors.append("Choose one of your categories.")
        try:
            cents = parse_amount(values["amount"])
        except ValueError as exc:
            errors.append(str(exc))
            cents = None
        try:
            day = int(values["day_of_month"])
            if not 1 <= day <= 31:
                raise ValueError
        except (TypeError, ValueError):
            errors.append("Choose a day from 1 to 31.")
            day = None
        try:
            start = valid_month(values["start_month"])
            if start > date.today().replace(day=1) or start.year < date.today().year - 10:
                raise ValueError("Choose a start month within the last 10 years and no later than this month.")
            if values["end_month"]:
                valid_month(values["end_month"])
                if values["end_month"] < values["start_month"]:
                    raise ValueError("End month must be after the start month.")
        except ValueError as exc:
            errors.append(str(exc))
        return values, errors, cents, day

    @app.route("/recurring", methods=["GET", "POST"])
    @login_required
    def recurring():
        user_id = session["user_id"]
        today = date.today()
        values = {"name": "", "category": "", "amount": "", "day_of_month": "1",
                  "start_month": today.strftime("%Y-%m"), "end_month": ""}
        errors = []
        if request.method == "POST":
            values, errors, cents, day = recurring_values()
            if not errors:
                db = get_db()
                db.execute("""INSERT INTO recurring_rules
                    (user_id,name,category,amount_cents,day_of_month,start_month,
                     generate_from_month,end_month,created_at)
                    VALUES (?,?,?,?,?,?,?,?,?)""", (user_id, values["name"], values["category"],
                    cents, day, values["start_month"], values["start_month"],
                    values["end_month"] or None, datetime.now(timezone.utc).isoformat(timespec="seconds")))
                db.commit()
                flash("Recurring bill saved. Generate due bills to add expenses through today.", "success")
                return redirect(url_for("recurring"))
        db = get_db()
        rows = db.execute("SELECT * FROM recurring_rules WHERE user_id=? ORDER BY id DESC", (user_id,)).fetchall()
        upcoming_end, upcoming = upcoming_bills(db, user_id, today)
        return render_template("recurring.html", rules=rows, values=values, errors=errors,
                               categories=categories_for(user_id), upcoming=upcoming,
                               upcoming_start=today.isoformat(), upcoming_end=upcoming_end.isoformat(),
                               upcoming_total=sum(bill["amount_cents"] for bill in upcoming)), 400 if errors else 200

    @app.post("/recurring/<int:rule_id>/edit")
    @login_required
    def edit_recurring(rule_id):
        db = get_db()
        rule = db.execute("SELECT * FROM recurring_rules WHERE id=? AND user_id=?",
                          (rule_id, session["user_id"])).fetchone()
        if rule is None:
            abort(404)
        values, errors, cents, day = recurring_values()
        if errors:
            for error in errors:
                flash(error, "error")
        else:
            db.execute("""UPDATE recurring_rules SET name=?,category=?,amount_cents=?,day_of_month=?,
                start_month=?,end_month=? WHERE id=? AND user_id=?""", (values["name"],
                values["category"], cents, day, values["start_month"], values["end_month"] or None,
                rule_id, session["user_id"]))
            db.commit()
            flash("Rule updated. Existing expenses stay as recorded.", "success")
        return redirect(url_for("recurring"))

    @app.post("/recurring/<int:rule_id>/toggle")
    @login_required
    def toggle_recurring(rule_id):
        db = get_db()
        rule = db.execute("SELECT active FROM recurring_rules WHERE id=? AND user_id=?",
                          (rule_id, session["user_id"])).fetchone()
        if rule is None:
            abort(404)
        active = 0 if rule["active"] else 1
        if active:
            db.execute("""UPDATE recurring_rules SET active=1,generate_from_month=?
                WHERE id=? AND user_id=?""", (date.today().strftime("%Y-%m"), rule_id, session["user_id"]))
        else:
            db.execute("UPDATE recurring_rules SET active=0 WHERE id=? AND user_id=?",
                       (rule_id, session["user_id"]))
        db.commit()
        flash("Recurring rule resumed." if active else "Recurring rule paused.", "success")
        return redirect(url_for("recurring"))

    @app.post("/recurring/<int:rule_id>/delete")
    @login_required
    def delete_recurring(rule_id):
        db = get_db()
        removed = db.execute("DELETE FROM recurring_rules WHERE id=? AND user_id=?",
                             (rule_id, session["user_id"]))
        if removed.rowcount == 0:
            abort(404)
        db.commit()
        flash("Recurring rule removed. Existing expenses remain.", "success")
        return redirect(url_for("recurring"))

    @app.post("/recurring/generate")
    @login_required
    def generate_recurring():
        db = get_db()
        user_id = session["user_id"]
        today = date.today()
        show_feedback = request.form.get("show_feedback") == "1"
        try:
            count = generate_due(db, user_id, today=today)
        except ValueError as exc:
            if show_feedback:
                flash(str(exc), "error")
                return redirect(url_for("recurring"))
            return jsonify(error=str(exc)), 400
        if show_feedback:
            if count:
                message = "Created 1 expense for a due bill." if count == 1 else f"Created {count} expenses for due bills."
            else:
                next_due = next_due_date(db, user_id, today)
                message = "No bills are due yet."
                if next_due is not None:
                    message += f" Next due date: {next_due:%B} {next_due.day}, {next_due.year}."
                else:
                    message += " No future bills are scheduled."
            flash(message, "success" if count else "info")
            return redirect(url_for("recurring"))
        return jsonify(created=count)

    @app.get("/export.csv")
    @login_required
    def export_csv():
        values, where, params = filters_from_request(session["user_id"])
        rows = get_db().execute(f"""SELECT expense_date, name, category, amount_cents, created_at
            FROM expenses WHERE {where} ORDER BY {SORTS[values['sort']]}""", params)
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(["Date", "Name", "Category", "Amount", "Created at"])
        for row in rows:
            # Prevent spreadsheet applications from interpreting user text as formulas.
            safe = lambda text: "'" + text if text and text.lstrip().startswith(("=", "+", "-", "@", "'")) else text
            writer.writerow([row["expense_date"] or "", safe(row["name"]), safe(row["category"]),
                             money(row["amount_cents"]).replace(",", ""), row["created_at"]])
        return Response(output.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=expenses.csv"})

    @app.route("/import.csv", methods=["GET", "POST"])
    @login_required
    def import_csv():
        error = None
        if request.method == "POST":
            upload = request.files.get("file")
            if upload is None or not upload.filename:
                error = "Choose a CSV file exported from this app."
            else:
                raw = upload.stream.read(1_048_577)
                if len(raw) > 1_048_576:
                    error = "CSV file must be 1 MB or smaller."
                else:
                    digest = hashlib.sha256(raw).hexdigest()
                    db = get_db()
                    if db.execute("SELECT 1 FROM import_batches WHERE user_id=? AND sha256=?",
                                  (session["user_id"], digest)).fetchone():
                        error = "This exact CSV file was already imported to your account."
                    else:
                        try:
                            reader = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
                            if next(reader, None) != ["Date", "Name", "Category", "Amount", "Created at"]:
                                raise ValueError("Use a CSV exported from this app with its original headers.")
                            parsed = []
                            for number, row in enumerate(reader, 2):
                                if number > 2001:
                                    raise ValueError("Import at most 2,000 expenses at once.")
                                if len(row) != 5:
                                    raise ValueError(f"Row {number}: expected five columns.")
                                expense_date, name, category, amount, created_at = row
                                # Undo the spreadsheet-safe prefix applied by this app's exporter.
                                name = name[1:] if name.startswith("'") else name
                                category = category[1:] if category.startswith("'") else category
                                if expense_date:
                                    valid_date(expense_date)
                                if not 1 <= len(name.strip()) <= 120:
                                    raise ValueError(f"Row {number}: invalid expense name.")
                                if not valid_category_name(category):
                                    raise ValueError(f"Row {number}: invalid category.")
                                cents = parse_amount(amount)
                                if created_at:
                                    datetime.fromisoformat(created_at)
                                else:
                                    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                                parsed.append((name.strip(), category, cents, session["user_id"],
                                               expense_date or None, created_at))
                            if not parsed:
                                raise ValueError("The CSV contains no expenses.")
                            db.execute("BEGIN IMMEDIATE")
                            if db.execute("SELECT 1 FROM import_batches WHERE user_id=? AND sha256=?",
                                          (session["user_id"], digest)).fetchone():
                                raise ValueError("This exact CSV file was already imported to your account.")
                            for row in parsed:
                                category = db.execute("""SELECT name FROM categories WHERE user_id=?
                                    AND name=? COLLATE NOCASE""", (session["user_id"], row[1])).fetchone()
                                if category:
                                    row = (row[0], category["name"], *row[2:])
                                else:
                                    db.execute("INSERT INTO categories(user_id,name) VALUES (?,?)",
                                               (session["user_id"], row[1]))
                                db.execute("""INSERT INTO expenses
                                    (name,category,amount_cents,user_id,expense_date,created_at)
                                    VALUES (?,?,?,?,?,?)""", row)
                            db.execute("""INSERT INTO import_batches(user_id,sha256,imported_at,row_count)
                                VALUES (?,?,?,?)""", (session["user_id"], digest,
                                datetime.now(timezone.utc).isoformat(timespec="seconds"), len(parsed)))
                            db.commit()
                            flash(f"Imported {len(parsed)} expenses.", "success")
                            return redirect(url_for("index"))
                        except (UnicodeError, csv.Error, ValueError) as exc:
                            db.rollback()
                            error = str(exc)
        return render_template("import.html", error=error), 400 if error else 200

    @app.route("/import/bank", methods=["GET", "POST"])
    @login_required
    def import_bank_csv():
        user_id = session["user_id"]
        if request.method == "GET":
            return render_template("import_bank.html", categories=categories_for(user_id),
                                   date_formats=DATE_FORMATS, separators=DELIMITERS)

        form = request.form
        action = form.get("action")
        upload = request.files.get("file")
        if action not in {"inspect", "preview", "commit"} or not upload or not upload.filename:
            return jsonify(error="Choose a bank CSV to import."), 400

        db = get_db()
        try:
            raw = upload.stream.read(MAX_BYTES + 1)
            separator = form.get("separator", "")
            headers, rows = read_statement(raw, separator)
            digest = hashlib.sha256(raw).hexdigest()
            already_imported = "This exact CSV file was already imported to your account."
            if db.execute("SELECT 1 FROM import_batches WHERE user_id=? AND sha256=?",
                          (user_id, digest)).fetchone():
                raise ValueError(already_imported)
            if action == "inspect":
                return jsonify(headers=headers)

            columns = []
            for field in ("date_column", "description_column", "amount_column"):
                value = form.get(field, "")
                if not value.isascii() or not value.isdecimal() or len(value) > 2:
                    raise ValueError("Choose a column for date, description, and amount.")
                columns.append(int(value))
            date_format = form.get("date_format", "")
            expense_sign = form.get("expense_sign", "")
            expenses = map_expenses(headers, rows, columns, date_format, expense_sign)
            category = form.get("category", "")
            signer = URLSafeTimedSerializer(app.secret_key, salt="bank-import-preview")
            # The signature binds the reviewed mapping to this upload, account, and session.
            context = [digest, user_id, csrf_token(), separator, columns, date_format, expense_sign, category]

            if action == "preview":
                if category not in categories_for(user_id):
                    raise ValueError("Choose one of your categories.")
                duplicates = possible_duplicates(db, user_id, expenses)
                duplicate_rows = set(duplicates)
                return jsonify(preview=signer.dumps([context, duplicates]), skipped=len(rows) - len(expenses),
                               expenses=[{"row": expense.row, "date": expense.date, "name": expense.name,
                                          "amount": money(expense.cents), "duplicate": expense.row in duplicate_rows}
                                         for expense in expenses])

            try:
                reviewed_context, reviewed_duplicates = signer.loads(form.get("preview", ""), max_age=1800)
            except BadData as exc:
                raise ValueError("Preview the CSV again before importing.") from exc
            if reviewed_context != context:
                raise ValueError("The file or mapping changed. Preview the CSV again before importing.")
            selected = form.get("selected_rows", "").split(",")
            if len(selected) > len(expenses) or any(not row.isascii() or not row.isdecimal() or len(row) > 7
                                                   for row in selected):
                raise ValueError("Choose at least one row from the preview.")
            selected = {int(row) for row in selected}
            to_import = [expense for expense in expenses if expense.row in selected]
            if len(to_import) != len(selected):
                raise ValueError("Choose rows from the current preview.")
            try:
                overrides = json.loads(form.get("category_overrides", "{}"))
            except (ValueError, RecursionError) as exc:
                raise ValueError("Choose categories from the current preview.") from exc
            selected_ids = {str(row) for row in selected}
            if not isinstance(overrides, dict) or any(
                    row not in selected_ids or not isinstance(name, str)
                    for row, name in overrides.items()):
                raise ValueError("Choose categories for selected rows from the current preview.")

            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM import_batches WHERE user_id=? AND sha256=?",
                          (user_id, digest)).fetchone():
                raise ValueError(already_imported)
            allowed_categories = set(categories_for(user_id))
            if category not in allowed_categories or not set(overrides.values()) <= allowed_categories:
                raise ValueError("A category is unavailable. Refresh the import page and choose one of your categories.")
            new_duplicates = set(possible_duplicates(db, user_id, expenses)) - set(reviewed_duplicates)
            if new_duplicates & selected:
                raise ValueError("New possible duplicates appeared. Review the preview again before importing.")

            imported_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            db.executemany("""INSERT INTO expenses (user_id, name, category, amount_cents, expense_date, created_at)
                VALUES (?,?,?,?,?,?)""",
                [(user_id, expense.name, overrides.get(str(expense.row), category), expense.cents,
                  expense.date, imported_at) for expense in to_import])
            db.execute("""INSERT INTO import_batches(user_id,sha256,imported_at,row_count) VALUES (?,?,?,?)""",
                       (user_id, digest, imported_at, len(to_import)))
            db.commit()
            count = len(to_import)
            flash(f"Imported {count} bank {'expense' if count == 1 else 'expenses'}.", "success")
            return jsonify(redirect=url_for("index"))
        except ValueError as exc:
            db.rollback()
            return jsonify(error=str(exc)), 400

    @app.route("/register", methods=["GET", "POST"])
    def register():
        errors = {}
        username = ""
        email = ""
        if request.method == "POST":
            rate_limit("register", "", 5, 3600)
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            if app.config["EMAIL_ENABLED"]:
                email = request.form.get("email", "").strip()
                try:
                    email = normalized_email(email)
                except ValueError as exc:
                    errors["email"] = str(exc)
            if not 3 <= len(username) <= 50 or any(ord(c) < 32 for c in username):
                errors["username"] = "Username must be 3 to 50 printable characters."
            if problem := password_error(password):
                errors["password"] = problem
            if not errors:
                db = get_db()
                if db.execute("SELECT 1 FROM users WHERE username=? COLLATE NOCASE", (username,)).fetchone():
                    errors["username"] = "Username already exists."
                elif email and db.execute("SELECT 1 FROM users WHERE email=? COLLATE NOCASE", (email,)).fetchone():
                    errors["email"] = "Email address is already registered."
                else:
                    try:
                        cursor = db.execute("INSERT INTO users(username,password,email) VALUES (?,?,?)",
                                            (username, generate_password_hash(password), email or None))
                        for category in DEFAULT_CATEGORIES:
                            db.execute("INSERT INTO categories(user_id,name) VALUES (?,?)",
                                       (cursor.lastrowid, category))
                        token = new_email_token(db, cursor.lastrowid, email) if email else None
                        db.commit()
                        if token:
                            link = app.config["PUBLIC_BASE_URL"] + url_for("verify_email", token=token)
                            try:
                                send_account_email(app, email, "Verify your Expense Tracker email",
                                                   f"Open this link to verify your email. It expires in 24 hours:\n{link}")
                            except EmailDeliveryError:
                                app.logger.exception("Registration verification email failed")
                                flash("Account created, but the email could not be sent. Try the resend page shortly.", "error")
                                return redirect(url_for("resend_verification"))
                            flash("Account created. Check your email to verify it before signing in.", "success")
                        else:
                            flash("Account created. Please sign in.", "success")
                        return redirect(url_for("login"))
                    except sqlite3.IntegrityError:
                        db.rollback()
                        errors["username"] = "Username or email address is already registered."
                    except Exception:
                        db.rollback()
                        raise
        return render_template("register.html", errors=errors, username=username, email=email), 400 if errors else 200

    @app.route("/login", methods=["GET", "POST"])
    def login():
        error = None
        username = ""
        if request.method == "POST":
            rate_limit("login_ip", "", 30, 900)
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            key = _login_key(username)
            db = get_db()
            now = int(time.time())
            db.execute("DELETE FROM login_attempts WHERE window_start < ?", (now - 900,))
            attempt = db.execute("SELECT failures,window_start FROM login_attempts WHERE key=?", (key,)).fetchone()
            if attempt and attempt["window_start"] > now - 900 and attempt["failures"] >= 5:
                db.commit()
                return render_template("login.html", error="Too many attempts. Try again in 15 minutes.",
                                       username=username), 429
            user = db.execute("SELECT id,username,password,auth_version,email,email_verified_at FROM users WHERE username=?", (username,)).fetchone()
            if user and check_password_hash(user["password"], password):
                if user["email"] and user["email_verified_at"] is None:
                    return render_template("login.html", error="Verify your email before signing in. You can request another link below.", username=username), 403
                db.execute("DELETE FROM login_attempts WHERE key=?", (key,))
                db.commit()
                session.clear()
                session.permanent = bool(request.form.get("remember"))
                session["user_id"] = user["id"]
                session["username"] = user["username"]
                session["auth_version"] = user["auth_version"]
                return redirect(url_for("index"))
            failures = attempt["failures"] + 1 if attempt and attempt["window_start"] > now - 900 else 1
            db.execute("""INSERT INTO login_attempts(key,failures,window_start) VALUES (?,?,?)
                ON CONFLICT(key) DO UPDATE SET failures=excluded.failures,
                window_start=excluded.window_start""", (key, failures, now if failures == 1 else attempt["window_start"]))
            db.commit()
            error = "Invalid username or password."
        return render_template("login.html", error=error, username=username), 401 if error else 200

    @app.post("/logout")
    @login_required
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.route("/settings", methods=["GET", "POST"])
    @login_required
    def settings():
        error = None
        if request.method == "POST":
            db = get_db()
            now = int(time.time())
            attempt_key = "settings:" + _login_key(str(session["user_id"]))
            attempt = db.execute("SELECT failures,window_start FROM login_attempts WHERE key=?",
                                 (attempt_key,)).fetchone()
            if attempt and attempt["window_start"] > now - 900 and attempt["failures"] >= 5:
                return render_template("settings.html", error="Too many attempts. Try again in 15 minutes.", verified_email=current_email()), 429
            current = request.form.get("current_password", "")
            new = request.form.get("new_password", "")
            confirm = request.form.get("confirm_password", "")
            user = db.execute("SELECT password,auth_version FROM users WHERE id=?",
                              (session["user_id"],)).fetchone()
            if not check_password_hash(user["password"], current):
                failures = attempt["failures"] + 1 if attempt and attempt["window_start"] > now - 900 else 1
                db.execute("""INSERT INTO login_attempts(key,failures,window_start) VALUES (?,?,?)
                    ON CONFLICT(key) DO UPDATE SET failures=excluded.failures,
                    window_start=excluded.window_start""",
                    (attempt_key, failures, now if failures == 1 else attempt["window_start"]))
                db.commit()
                error = "Current password is incorrect."
            elif problem := password_error(new):
                error = problem
            elif new != confirm:
                error = "New passwords do not match."
            else:
                new_version = user["auth_version"] + 1
                updated = db.execute("""UPDATE users SET password=?,auth_version=?
                    WHERE id=? AND auth_version=?""",
                    (generate_password_hash(new), new_version, session["user_id"], user["auth_version"]))
                if updated.rowcount != 1:
                    db.rollback()
                    session.clear()
                    flash("Your credentials changed. Please sign in again.", "error")
                    return redirect(url_for("login"))
                revoke_reset_tokens(db, session["user_id"], now)
                db.execute("DELETE FROM login_attempts WHERE key=?", (attempt_key,))
                db.commit()
                session["auth_version"] = new_version
                flash("Password changed. Other sessions have been signed out.", "success")
                return redirect(url_for("settings"))
        return render_template("settings.html", error=error, verified_email=current_email()), 400 if error else 200

    def current_email():
        row = get_db().execute("SELECT email,email_verified_at FROM users WHERE id=?",
                               (session["user_id"],)).fetchone()
        return row["email"] if row["email_verified_at"] else None

    @app.post("/settings/email")
    @login_required
    def settings_email():
        if not app.config["EMAIL_ENABLED"]:
            abort(404)
        rate_limit("settings_email", str(session["user_id"]), 5, 3600)
        try:
            email = normalized_email(request.form.get("email", ""))
        except ValueError as exc:
            return render_template("settings.html", error=None, email_error=str(exc),
                                   verified_email=current_email()), 400
        db = get_db()
        user = db.execute("SELECT password FROM users WHERE id=?", (session["user_id"],)).fetchone()
        if not check_password_hash(user["password"], request.form.get("current_password", "")):
            return render_template("settings.html", error=None, email_error="Current password is incorrect.",
                                   verified_email=current_email()), 400
        owner = db.execute("SELECT id FROM users WHERE email=? COLLATE NOCASE", (email,)).fetchone()
        if owner and owner["id"] != session["user_id"]:
            return render_template("settings.html", error=None, email_error="Email address is already registered.",
                                   verified_email=current_email()), 400
        token = new_email_token(db, session["user_id"], email)
        db.commit()
        link = app.config["PUBLIC_BASE_URL"] + url_for("verify_email", token=token)
        try:
            send_account_email(app, email, "Verify your Expense Tracker email",
                               f"Open this link to verify your email. It expires in 24 hours:\n{link}")
        except EmailDeliveryError:
            app.logger.exception("Settings verification email failed")
            return render_template("settings.html", error=None,
                                   email_error="Email could not be sent. Please try again later.",
                                   verified_email=current_email()), 503
        flash("Check your new email for a verification link.", "success")
        return redirect(url_for("settings"))

    @app.route("/verify-email/<token>", methods=["GET", "POST"])
    def verify_email(token):
        now = int(time.time())
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        db = get_db()
        row = db.execute("""SELECT user_id,target_email FROM email_verification_tokens
            WHERE token_hash=? AND used_at IS NULL AND expires_at>?""", (token_hash, now)).fetchone()
        if row is None:
            return render_template("verify_email.html", invalid=True), 400
        if request.method == "POST":
            try:
                db.execute("BEGIN IMMEDIATE")
                result = db.execute("""UPDATE email_verification_tokens SET used_at=?
                    WHERE token_hash=? AND used_at IS NULL AND expires_at>?""", (now, token_hash, now))
                if result.rowcount != 1:
                    db.rollback()
                    return render_template("verify_email.html", invalid=True), 400
                db.execute("UPDATE users SET email=?,email_verified_at=? WHERE id=?",
                           (row["target_email"], now, row["user_id"]))
                db.execute("UPDATE email_verification_tokens SET used_at=? WHERE user_id=? AND used_at IS NULL",
                           (now, row["user_id"]))
                db.commit()
            except sqlite3.IntegrityError:
                db.rollback()
                return render_template("verify_email.html", invalid=True), 400
            flash("Email verified. You can sign in now.", "success")
            return redirect(url_for("login"))
        return render_template("verify_email.html", invalid=False, token=token)

    @app.route("/verify-email/resend", methods=["GET", "POST"])
    def resend_verification():
        if not app.config["EMAIL_ENABLED"]:
            abort(404)
        if request.method == "POST":
            rate_limit("verify_resend_ip", "", 5, 900)
            email = request.form.get("email", "").strip()
            try:
                email = normalized_email(email)
            except ValueError:
                email = ""
            if email:
                rate_limit("verify_resend_address", email.casefold(), 3, 3600)
                db = get_db()
                user = db.execute("SELECT id FROM users WHERE email=? COLLATE NOCASE AND email_verified_at IS NULL",
                                  (email,)).fetchone()
                if user:
                    token = new_email_token(db, user["id"], email)
                    db.commit()
                    link = app.config["PUBLIC_BASE_URL"] + url_for("verify_email", token=token)
                    try:
                        send_account_email(app, email, "Verify your Expense Tracker email",
                                           f"Open this link to verify your email. It expires in 24 hours:\n{link}")
                    except EmailDeliveryError:
                        app.logger.exception("Verification resend failed")
            flash("If this address has an unverified account, a new link has been sent.", "success")
            return redirect(url_for("login"))
        return render_template("resend_verification.html")

    @app.route("/reset-password/<token>", methods=["GET", "POST"])
    def password_reset(token):
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        now = int(time.time())
        db = get_db()
        row = db.execute("""SELECT user_id FROM account_tokens
            WHERE token_hash=? AND purpose='password_reset' AND used_at IS NULL AND expires_at>?""",
            (token_hash, now)).fetchone()
        if row is None:
            return render_template("reset_password.html", invalid=True, token=token), 400
        error = None
        if request.method == "POST":
            new = request.form.get("new_password", "")
            confirm = request.form.get("confirm_password", "")
            error = password_error(new)
            if not error and new != confirm:
                error = "New passwords do not match."
            if not error:
                db.execute("BEGIN IMMEDIATE")
                consumed = db.execute("""UPDATE account_tokens SET used_at=?
                    WHERE token_hash=? AND used_at IS NULL AND expires_at>?""",
                    (now, token_hash, now))
                if consumed.rowcount != 1:
                    db.rollback()
                    return render_template("reset_password.html", invalid=True, token=token), 400
                db.execute("UPDATE users SET password=?,auth_version=auth_version+1 WHERE id=?",
                           (generate_password_hash(new), row["user_id"]))
                revoke_reset_tokens(db, row["user_id"], now)
                db.commit()
                session.clear()
                flash("Password reset. Please sign in.", "success")
                return redirect(url_for("login"))
        return render_template("reset_password.html", invalid=False, token=token,
                               error=error), 400 if error else 200

    @app.route("/forgot-password", methods=["GET", "POST"])
    def forgot_password():
        if request.method == "POST":
            if not app.config["EMAIL_ENABLED"]:
                abort(403, "Self-service password reset is unavailable until verified email delivery is configured.")
            rate_limit("reset_ip", "", 5, 900)
            try:
                email = normalized_email(request.form.get("email", ""))
            except ValueError:
                email = ""
            if email:
                rate_limit("reset_address", email.casefold(), 3, 3600)
                db = get_db()
                user = db.execute("SELECT id FROM users WHERE email=? COLLATE NOCASE AND email_verified_at IS NOT NULL",
                                  (email,)).fetchone()
                if user:
                    token = new_reset_token(db, user["id"])
                    db.commit()
                    link = app.config["PUBLIC_BASE_URL"] + url_for("password_reset", token=token)
                    try:
                        send_account_email(app, email, "Reset your Expense Tracker password",
                                           f"Open this link to reset your password. It expires in 15 minutes:\n{link}")
                    except EmailDeliveryError:
                        app.logger.exception("Password reset email failed")
            flash("If this address has a verified account, a reset link has been sent.", "success")
            return redirect(url_for("login"))
        return render_template("forgot_password.html")

    return app


if __name__ == "__main__":
    create_app().run(debug=False)
