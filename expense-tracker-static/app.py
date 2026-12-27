import csv
import logging
import os
import secrets
from contextlib import contextmanager
from sqlite3 import connect
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
from flask import Flask, Response, flash, jsonify, redirect, render_template, request, session, url_for

load_dotenv(Path(__file__).with_name(".env"))

import finance_chatbot


app = Flask(__name__, template_folder=".")
app.secret_key = os.getenv("FLASK_SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    MAX_CONTENT_LENGTH=16 * 1024,
)
DATABASE = Path(os.getenv("EXPENSE_TRACKER_DB", Path(__file__).with_name("expenses.db")))
DATA_VIEW = Path(os.getenv("EXPENSE_TRACKER_EXPENSES_CSV", Path(__file__).with_name("expenses.csv")))
INCOME_DATA_VIEW = Path(os.getenv("EXPENSE_TRACKER_INCOMES_CSV", Path(__file__).with_name("incomes.csv")))
LOGGER = logging.getLogger(__name__)


@contextmanager
def get_db():
    db = connect(DATABASE)
    db.row_factory = __import__("sqlite3").Row
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def init_db():
    with get_db() as db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                description TEXT NOT NULL,
                amount REAL NOT NULL,
                expense_date TEXT NOT NULL,
                category TEXT NOT NULL
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS incomes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                description TEXT NOT NULL,
                amount REAL NOT NULL,
                expense_date TEXT NOT NULL,
                category TEXT NOT NULL
            )
            """
        )
        for table_name in ("expenses", "incomes"):
            columns = {
                row["name"] for row in db.execute(f"PRAGMA table_info({table_name})")
            }
            if "created_at" not in columns:
                db.execute(f"ALTER TABLE {table_name} ADD COLUMN created_at TEXT")
            db.execute(
                f"UPDATE {table_name} SET created_at = expense_date || 'T00:00:00' "
                "WHERE created_at IS NULL"
            )


def refresh_data_view(transaction_type="expense"):
    if transaction_type == "expense":
        table_name = "expenses"
        data_view = DATA_VIEW
    elif transaction_type == "income":
        table_name = "incomes"
        data_view = INCOME_DATA_VIEW
    else:
        raise ValueError("Unsupported transaction type.")

    with get_db() as db:
        rows = db.execute(
            f"SELECT id, expense_date, description, category, amount FROM {table_name} "
            "ORDER BY expense_date DESC, id DESC"
        ).fetchall()

    with data_view.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow(["ID", "Date", "Description", "Category", "Amount (INR)"])
        writer.writerows(
            (row["id"], row["expense_date"], row["description"], row["category"], f'{row["amount"]:.2f}')
            for row in rows
        )


init_db()
refresh_data_view()
refresh_data_view("income")


CATEGORIES = ["Food", "Transport", "Rent", "Utilities", "Shopping", "Other"]
INCOME_CATEGORIES = ["Salary", "Freelance", "Business", "Investment", "Gift", "Other"]
TRANSACTION_TABLES = {"expense": "expenses", "income": "incomes"}


@app.template_filter("display_transaction_date")
def display_transaction_date(value):
    return finance_chatbot._validate_iso_date(value).strftime("%d-%m-%Y")


def get_transaction_filters(start, end, category_filter, transaction_type):
    conditions = []
    parameters = []
    if start:
        conditions.append("expense_date = ?")
        parameters.append(start)
    if end:
        conditions.append("expense_date <= ?")
        parameters.append(end)
    if category_filter:
        if ":" in category_filter:
            category_type, category = category_filter.split(":", 1)
            if category_type != transaction_type:
                conditions.append("1 = 0")
            else:
                conditions.append("category = ?")
                parameters.append(category)
        else:
            conditions.append("category = ?")
            parameters.append(category_filter)
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    return where, parameters


@app.route("/", methods=["GET", "POST"])
def index():
    if request.method == "POST":
        transaction_type = request.form.get("type", "expense")
        categories = INCOME_CATEGORIES if transaction_type == "income" else CATEGORIES
        table_name = TRANSACTION_TABLES.get(transaction_type)
        description = request.form.get("description", "").strip()
        amount = request.form.get("amount", "").strip()
        expense_date = request.form.get("date", "").strip()
        category = request.form.get("category", "").strip()

        try:
            if table_name is None:
                raise ValueError
            amount_value = float(amount)
            if (
                not description
                or amount_value <= 0
                or not expense_date
                or category not in categories
            ):
                raise ValueError
        except ValueError:
            flash("Enter valid transaction details, amount, date, and category.", "error")
            return redirect(url_for("index"))

        with get_db() as db:
            db.execute(
                f"INSERT INTO {table_name} "
                "(description, amount, expense_date, category, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    description, amount_value, expense_date, category,
                    finance_chatbot.datetime.now(finance_chatbot.TIMEZONE).isoformat(timespec="seconds"),
                ),
            )
        refresh_data_view(transaction_type)
        if transaction_type == "income":
            flash("Income added successfully.", "income-added")
        else:
            flash("Expense added successfully.", "expense-added")
        return redirect(url_for("index"))

    start = request.args.get("start", "")
    end = request.args.get("end", "")
    category_filter = request.args.get("category", "")
    expense_where, expense_parameters = get_transaction_filters(
        start, end, category_filter, "expense"
    )
    income_where, income_parameters = get_transaction_filters(
        start, end, category_filter, "income"
    )
    with get_db() as db:
        expenses = db.execute(
            f"SELECT * FROM expenses {expense_where} ORDER BY expense_date DESC, id DESC",
            expense_parameters,
        ).fetchall()
        incomes = db.execute(
            f"SELECT * FROM incomes {income_where} ORDER BY expense_date DESC, id DESC",
            income_parameters,
        ).fetchall()
        expense_total = db.execute(
            f"SELECT COALESCE(SUM(amount), 0) AS total FROM expenses {expense_where}",
            expense_parameters,
        ).fetchone()["total"]
        income_total = db.execute(
            f"SELECT COALESCE(SUM(amount), 0) AS total FROM incomes {income_where}",
            income_parameters,
        ).fetchone()["total"]
        category_rows = db.execute(
            f"SELECT category, SUM(amount) AS total FROM expenses {expense_where} GROUP BY category",
            expense_parameters,
        ).fetchall()
        day_rows = db.execute(
            f"SELECT expense_date, SUM(amount) AS total FROM expenses {expense_where} "
            "GROUP BY expense_date ORDER BY expense_date",
            expense_parameters,
        ).fetchall()

    transactions = [
        {**dict(row), "transaction_type": "expense"}
        for row in expenses
    ] + [
        {**dict(row), "transaction_type": "income"}
        for row in incomes
    ]
    transactions.sort(
        key=lambda transaction: (transaction["expense_date"], transaction["id"]),
        reverse=True,
    )
    chart_categories = [row["category"] for row in category_rows]
    chart_category_totals = [row["total"] for row in category_rows]
    chart_days = [row["expense_date"] for row in day_rows]
    chart_day_totals = [row["total"] for row in day_rows]

    return render_template(
        "index.html",
        transactions=transactions,
        expense_total=expense_total,
        income_total=income_total,
        balance=income_total - expense_total,
        categories=CATEGORIES,
        income_categories=INCOME_CATEGORIES,
        start=start,
        end=end,
        selected_category=category_filter,
        filter_applied=any(
            name in request.args for name in ("start", "category", "end")
        ),
        chart_categories=chart_categories,
        chart_category_totals=chart_category_totals,
        chart_days=chart_days,
        chart_day_totals=chart_day_totals,
        today=finance_chatbot.local_today().isoformat(),
    )


@app.route("/transaction/<transaction_type>/<int:transaction_id>/edit", methods=["GET", "POST"])
def edit_transaction(transaction_type, transaction_id):
    table_name = TRANSACTION_TABLES.get(transaction_type)
    if table_name is None:
        return "Transaction type not found.", 404
    categories = INCOME_CATEGORIES if transaction_type == "income" else CATEGORIES
    label = "Income" if transaction_type == "income" else "Expense"

    with get_db() as db:
        transaction = db.execute(
            f"SELECT * FROM {table_name} WHERE id = ?", (transaction_id,)
        ).fetchone()
    if transaction is None:
        flash(f"{label} not found.", "error")
        return redirect(url_for("index"))

    if request.method == "POST":
        description = request.form.get("description", "").strip()
        amount = request.form.get("amount", "").strip()
        expense_date = request.form.get("date", "").strip()
        category = request.form.get("category", "").strip()
        try:
            amount_value = float(amount)
            if (
                not description
                or amount_value <= 0
                or not expense_date
                or category not in categories
            ):
                raise ValueError
        except ValueError:
            flash(f"Enter valid {label.lower()} details.", "error")
            return redirect(
                url_for(
                    "edit_transaction",
                    transaction_type=transaction_type,
                    transaction_id=transaction_id,
                )
            )

        with get_db() as db:
            db.execute(
                f"UPDATE {table_name} SET description=?, amount=?, expense_date=?, "
                "category=? WHERE id=?",
                (description, amount_value, expense_date, category, transaction_id),
            )
        refresh_data_view(transaction_type)
        flash(f"{label} updated successfully.", "success")
        return redirect(url_for("index"))

    return render_template(
        "edit.html",
        transaction=transaction,
        transaction_type=transaction_type,
        transaction_label=label,
        categories=categories,
        today=finance_chatbot.local_today().isoformat(),
    )


@app.route("/transaction/<transaction_type>/<int:transaction_id>/delete", methods=["POST"])
def delete_transaction(transaction_type, transaction_id):
    table_name = TRANSACTION_TABLES.get(transaction_type)
    if table_name is None:
        return "Transaction type not found.", 404
    label = "Income" if transaction_type == "income" else "Expense"

    with get_db() as db:
        db.execute(f"DELETE FROM {table_name} WHERE id = ?", (transaction_id,))
    refresh_data_view(transaction_type)
    flash(f"{label} deleted.", "success")
    return redirect(url_for("index"))


@app.route("/export")
def export_csv():
    transaction_type = request.args.get("type", "expense")
    table_name = TRANSACTION_TABLES.get(transaction_type)
    if table_name is None:
        return "Transaction type not found.", 404

    start = request.args.get("start", "")
    end = request.args.get("end", "")
    category = request.args.get("category", "")
    where, parameters = get_transaction_filters(
        start, end, category, transaction_type
    )

    with get_db() as db:
        rows = db.execute(
            f"SELECT expense_date, description, category, amount FROM {table_name} "
            f"{where} ORDER BY expense_date DESC",
            parameters,
        ).fetchall()

    csv_lines = ["Date,Description,Category,Amount"]
    for row in rows:
        values = [str(row["expense_date"]), row["description"], row["category"], f"{row['amount']:.2f}"]
        csv_lines.append(",".join(f'"{value.replace(chr(34), chr(34) * 2)}"' for value in values))

    return Response(
        "\n".join(csv_lines),
        mimetype="text/csv",
        headers={
            "Content-Disposition": (
                "attachment; filename=income.csv"
                if transaction_type == "income"
                else "attachment; filename=expenses.csv"
            )
        },
    )


def _chat_session_id():
    if "finance_chat_session" not in session:
        session["finance_chat_session"] = secrets.token_urlsafe(32)
    return session["finance_chat_session"]


def _same_origin_request():
    origin = request.headers.get("Origin")
    if not origin:
        return True
    return urlparse(origin).netloc == request.host


@app.route("/api/finance-chat", methods=["POST"])
def finance_chat():
    if not _same_origin_request():
        return jsonify({"error": "Cross-origin chat requests are not allowed."}), 403
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Send a JSON request."}), 400
    message = payload.get("message")
    if not isinstance(message, str) or not message.strip() or len(message) > finance_chatbot.MAX_MESSAGE_LENGTH:
        return jsonify({"error": f"Enter a message up to {finance_chatbot.MAX_MESSAGE_LENGTH} characters."}), 400

    session_id = _chat_session_id()
    if not finance_chatbot.check_rate_limit(session_id):
        return jsonify({"error": "You've sent several messages quickly. Please wait a minute and try again."}), 429

    try:
        clean_message = message.strip()
        intent = finance_chatbot.parse_intent(
            clean_message, finance_chatbot.recent_user_messages(session_id)
        )
        kind = intent.get("kind")
        if kind in ("create", "update", "delete"):
            with get_db() as db:
                preview = finance_chatbot.build_preview(db, intent)
            if preview.get("action"):
                preview["token"] = finance_chatbot.store_pending_action(
                    session_id, preview["action"], preview["details"]
                )
                preview["expires_in"] = finance_chatbot.ACTION_TTL_SECONDS
            else:
                preview["ok"] = True
            finance_chatbot.remember_user_message(session_id, clean_message)
            return jsonify(preview)

        if kind == "query":
            with get_db() as db:
                reply = finance_chatbot.answer_query(db, clean_message, intent)
            finance_chatbot.remember_user_message(session_id, clean_message)
            return jsonify({"reply": reply})
        reply = "I can help add or manage an income or expense, or answer questions about your records. What would you like to do?"
        finance_chatbot.remember_user_message(session_id, clean_message)
        return jsonify({"reply": reply})
    except RuntimeError as error:
        return jsonify({"error": str(error)}), 503
    except Exception:
        LOGGER.exception("Finance chatbot request failed.")
        return jsonify({
            "error": "I couldn't process that request right now. Check your Gemini setup or try again shortly."
        }), 502


@app.route("/api/finance-chat/confirm", methods=["POST"])
def confirm_finance_chat_action():
    if not _same_origin_request():
        return jsonify({"error": "Cross-origin chat requests are not allowed."}), 403
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Send a JSON request."}), 400
    token = payload.get("token")
    choice = payload.get("choice")
    if not isinstance(token, str) or len(token) != 64:
        return jsonify({"error": "This confirmation is invalid or expired."}), 400

    try:
        with get_db() as db:
            result = finance_chatbot.execute_pending_action(
                db,
                _chat_session_id(),
                token,
                choice,
                payload.get("details"),
            )
        if result.get("ok") and choice == "confirm":
            try:
                refresh_data_view(result["transaction_type"])
            except Exception:
                LOGGER.exception("Could not refresh the CSV snapshot after chatbot transaction.")
                result["reply"] += " The database was updated, but its CSV snapshot could not be refreshed."
            flash_category = (
                f"{result['transaction_type']}-added"
                if result.get("action") == "create"
                else "success"
            )
            flash(result["reply"], flash_category)
        return jsonify(result), 200 if result.get("ok") else 400
    except Exception:
        LOGGER.exception("Finance chatbot confirmation failed.")
        return jsonify({
            "ok": False,
            "reply": "I couldn't complete that confirmation because of a server error. Please check your transactions before retrying.",
        }), 500


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8000, debug=True)
