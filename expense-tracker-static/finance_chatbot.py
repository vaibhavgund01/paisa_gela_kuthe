import json
import logging
import math
import os
import re
import threading
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from google import genai


LOGGER = logging.getLogger(__name__)
TIMEZONE_NAME = os.getenv("APP_TIMEZONE", "Asia/Kolkata")
TIMEZONE = ZoneInfo(TIMEZONE_NAME)
EXPENSE_CATEGORIES = ["Food", "Transport", "Rent", "Utilities", "Shopping", "Other"]
INCOME_CATEGORIES = ["Salary", "Freelance", "Business", "Investment", "Gift", "Other"]
TRANSACTION_TABLES = {"expense": "expenses", "income": "incomes"}
PENDING_ACTIONS = {}
ACTION_LOCK = threading.RLock()
REQUEST_TIMES = {}
RATE_LOCK = threading.Lock()
CHAT_HISTORY = {}
HISTORY_LOCK = threading.Lock()
ACTION_TTL_SECONDS = 300
MAX_MESSAGE_LENGTH = 2000

INTENT_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["create", "update", "delete", "query", "unclear"]},
        "transaction_type": {"type": ["string", "null"], "enum": ["expense", "income", None]},
        "amount": {"type": ["number", "null"]},
        "description": {"type": ["string", "null"]},
        "category": {"type": ["string", "null"]},
        "date": {"type": ["string", "null"]},
        "target_type": {"type": ["string", "null"], "enum": ["expense", "income", None]},
        "target_category": {"type": ["string", "null"]},
        "target_date": {"type": ["string", "null"]},
        "target_amount": {"type": ["number", "null"]},
        "target_last": {"type": "boolean"},
        "new_amount": {"type": ["number", "null"]},
        "new_description": {"type": ["string", "null"]},
        "new_category": {"type": ["string", "null"]},
        "new_date": {"type": ["string", "null"]},
        "query_type": {
            "type": "string",
            "enum": [
                "current_balance", "total_income", "total_expense", "period_summary",
                "expenses", "incomes", "last_transactions", "highest_category",
                "monthly_comparison", "insights", "monthly_report",
            ],
        },
        "period_start": {"type": ["string", "null"]},
        "period_end": {"type": ["string", "null"]},
    },
    "required": [
        "kind", "transaction_type", "amount", "description", "category", "date",
        "target_type", "target_category", "target_date", "target_amount",
        "target_last",
        "new_amount", "new_description", "new_category", "new_date", "query_type",
        "period_start", "period_end",
    ],
    "additionalProperties": False,
}


def local_today():
    return datetime.now(TIMEZONE).date()


def _validate_iso_date(value):
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _shift_month(value, delta):
    month_index = value.year * 12 + value.month - 1 + delta
    year, month_zero = divmod(month_index, 12)
    return date(year, month_zero + 1, 1)


def _explicit_date_range(message, today):
    match = re.search(
        r"\b(?:from\s+)?(\d{1,2})\s+([a-z]{3,9})\s+(20\d{2})?\s+"
        r"(?:to|through|until|-)\s+(\d{1,2})\s+([a-z]{3,9})\s+(20\d{2})?\b",
        message,
        re.IGNORECASE,
    )
    if match:
        month_lookup = {name.lower(): number for number, name in enumerate(
            ["", "January", "February", "March", "April", "May", "June", "July",
             "August", "September", "October", "November", "December"]
        ) if name}

        def month_number(name):
            return next(
                (number for month, number in month_lookup.items()
                 if month.startswith(name.lower()) or name.lower().startswith(month[:3])),
                None,
            )

        first_month = month_number(match.group(2))
        last_month = month_number(match.group(5))
        if first_month and last_month:
            year_one = int(match.group(3) or match.group(6) or today.year)
            year_two = int(match.group(6) or match.group(3) or year_one)
            try:
                return date(year_one, first_month, int(match.group(1))), date(
                    year_two, last_month, int(match.group(4))
                )
            except ValueError:
                return None

    match = re.search(
        r"\b(?:from\s+)?(\d{1,2})\s+([a-z]{3,9})\s+"
        r"(?:to|through|until|-)\s+(\d{1,2})(?:\s+([a-z]{3,9}))?"
        r"(?:\s+(20\d{2}))?\b",
        message,
        re.IGNORECASE,
    )
    if not match:
        return None
    months = {
        "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
        "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    }

    def month_number(name):
        return next((number for prefix, number in months.items()
                     if name.lower().startswith(prefix)), None)

    first_month = month_number(match.group(2))
    last_month = month_number(match.group(4) or match.group(2))
    if not first_month or not last_month:
        return None
    year = int(match.group(5) or today.year)
    try:
        return date(year, first_month, int(match.group(1))), date(
            year, last_month, int(match.group(3))
        )
    except ValueError:
        return None


def resolve_period(message, intent=None, today=None):
    today = today or local_today()
    lowered = message.lower()
    explicit = _explicit_date_range(lowered, today)
    if explicit:
        return explicit
    if "today" in lowered:
        return today, today
    if "yesterday" in lowered:
        yesterday = today - timedelta(days=1)
        return yesterday, yesterday
    if "last 7 days" in lowered or "past 7 days" in lowered:
        return today - timedelta(days=6), today
    if "last week" in lowered:
        week_start = today - timedelta(days=today.weekday() + 7)
        return week_start, week_start + timedelta(days=6)
    if "this week" in lowered:
        week_start = today - timedelta(days=today.weekday())
        return week_start, today
    if "last month" in lowered:
        month_start = _shift_month(today.replace(day=1), -1)
        return month_start, today.replace(day=1) - timedelta(days=1)
    if "this month" in lowered or "monthly" in lowered:
        return today.replace(day=1), today
    if "this year" in lowered or "year to date" in lowered:
        return date(today.year, 1, 1), today

    month_match = re.search(
        r"\b(january|february|march|april|may|june|july|august|september|"
        r"october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|oct|nov|dec)"
        r"(?:\s+(20\d{2}))?\b",
        lowered,
    )
    if month_match:
        month_name = month_match.group(1)[:3]
        month = datetime.strptime(month_name, "%b").month
        year = int(month_match.group(2) or today.year)
        month_start = date(year, month, 1)
        return month_start, _shift_month(month_start, 1) - timedelta(days=1)

    start = _validate_iso_date((intent or {}).get("period_start"))
    end = _validate_iso_date((intent or {}).get("period_end"))
    if start and end and start <= end:
        return start, end
    return None, None


def _model_intent(message, prior_messages=None):
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Gemini is not configured. Add a replacement key to your local .env file.")
    model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
    client = genai.Client(api_key=api_key, http_options={"timeout": 20000})
    today = local_today().isoformat()
    instruction = (
        "Classify the user's finance message into the required JSON schema. "
        "Do not answer questions or invent financial facts. Extract a transaction "
        "or query intent only. Use ISO dates in Asia/Kolkata. For a new transaction, "
        "choose a category only from the provided lists; leave unknown values null. "
        "Use query_type for questions about stored records. For edits/deletes, fill "
        "target fields only when explicitly stated and populate only changed new_* fields. "
        "Set target_last=true only when the user explicitly refers to their last/most recent transaction. "
        "Use kind=unclear when intent is ambiguous. "
        f"Current local date: {today}. Expense categories: {EXPENSE_CATEGORIES}. "
        f"Income categories: {INCOME_CATEGORIES}."
    )
    prior_messages = prior_messages or []
    model_input = message
    if prior_messages:
        context = "\n".join(f"- {previous}" for previous in prior_messages[-4:])
        model_input = (
            f"Recent user messages for follow-up context only:\n{context}\n"
            f"Current user message to classify:\n{message}"
        )
    interaction = client.interactions.create(
        model=model,
        input=model_input,
        system_instruction=instruction,
        response_format={
            "type": "text",
            "mime_type": "application/json",
            "schema": INTENT_SCHEMA,
        },
        store=False,
        timeout=20,
    )
    output_text = getattr(interaction, "output_text", None)
    if not output_text:
        raise RuntimeError("Gemini returned no structured intent.")
    result = json.loads(output_text)
    if not isinstance(result, dict):
        raise RuntimeError("Gemini returned an invalid intent.")
    return result


def parse_intent(message, prior_messages=None):
    return _model_intent(message, prior_messages)


def recent_user_messages(session_id):
    with HISTORY_LOCK:
        return list(CHAT_HISTORY.get(session_id, []))


def remember_user_message(session_id, message):
    with HISTORY_LOCK:
        messages = CHAT_HISTORY.setdefault(session_id, [])
        messages.append(message[:MAX_MESSAGE_LENGTH])
        del messages[:-4]


def check_rate_limit(session_id, now=None):
    now = now or time.monotonic()
    with RATE_LOCK:
        recent = [stamp for stamp in REQUEST_TIMES.get(session_id, [])
                  if now - stamp < 60]
        if len(recent) >= 15:
            REQUEST_TIMES[session_id] = recent
            return False
        recent.append(now)
        REQUEST_TIMES[session_id] = recent
        return True


def _read_transactions(db, transaction_type=None, start=None, end=None, category=None):
    selected = [transaction_type] if transaction_type in TRANSACTION_TABLES else list(TRANSACTION_TABLES)
    records = []
    for kind in selected:
        table = TRANSACTION_TABLES[kind]
        conditions = []
        params = []
        if start:
            conditions.append("expense_date >= ?")
            params.append(start.isoformat())
        if end:
            conditions.append("expense_date <= ?")
            params.append(end.isoformat())
        if category:
            conditions.append("LOWER(category) = LOWER(?)")
            params.append(category)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        rows = db.execute(
            f"SELECT id, description, amount, expense_date, category, created_at "
            f"FROM {table}{where}",
            params,
        ).fetchall()
        records.extend(
            {
                **dict(row),
                "transaction_type": kind,
                "created_at": row["created_at"] if "created_at" in row.keys() else None,
            }
            for row in rows
        )
    records.sort(
        key=lambda row: (
            row.get("created_at") or row["expense_date"],
            row["id"],
            row["transaction_type"],
        ),
        reverse=True,
    )
    return records


def _format_money(amount):
    return f"₹{float(amount):,.2f}"


def _positive_amount(value):
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    return amount if math.isfinite(amount) and amount > 0 else None


def answer_query(db, message, intent):
    query_type = intent.get("query_type")
    start, end = resolve_period(message, intent)
    if not start and not end and query_type in {
        "total_income", "total_expense", "monthly_report", "monthly_comparison",
        "highest_category", "insights",
    }:
        start, end = resolve_period("this month")

    if query_type in ("current_balance", "monthly_report", "period_summary"):
        start_clause = " AND expense_date >= ?" if start else ""
        end_clause = " AND expense_date <= ?" if end else ""
        params = ([start.isoformat()] if start else []) + ([end.isoformat()] if end else [])
        expense_total = db.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM expenses WHERE 1=1"
            + start_clause + end_clause, params,
        ).fetchone()[0]
        income_total = db.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM incomes WHERE 1=1"
            + start_clause + end_clause, params,
        ).fetchone()[0]
        label = f"from {start:%d %b %Y} to {end:%d %b %Y}" if start and end else "overall"
        return (
            f"For {label}: income is {_format_money(income_total)}, expenses are "
            f"{_format_money(expense_total)}, and net cash flow is "
            f"{_format_money(income_total - expense_total)}."
        )

    if query_type in ("total_income", "total_expense"):
        kind = "income" if query_type == "total_income" else "expense"
        table = TRANSACTION_TABLES[kind]
        clauses = []
        params = []
        if start:
            clauses.append("expense_date >= ?")
            params.append(start.isoformat())
        if end:
            clauses.append("expense_date <= ?")
            params.append(end.isoformat())
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        total = db.execute(
            f"SELECT COALESCE(SUM(amount), 0) FROM {table}{where}", params
        ).fetchone()[0]
        label = f"from {start:%d %b %Y} to {end:%d %b %Y}" if start and end else "overall"
        return f"Your total {kind} {label} is {_format_money(total)}."

    if query_type in ("expenses", "incomes", "last_transactions"):
        kind = {"expenses": "expense", "incomes": "income"}.get(query_type)
        records = _read_transactions(db, kind, start, end)
        if query_type == "last_transactions":
            records = _read_transactions(db)[:10]
        if not records:
            return "There are no matching transactions in your database."
        return "Here are the matching transactions:\n" + "\n".join(
            f"- {row['expense_date']} · {row['transaction_type'].title()} · "
            f"{row['description']} ({row['category']}) · {_format_money(row['amount'])}"
            for row in records
        )

    if query_type == "highest_category":
        rows = db.execute(
            "SELECT category, SUM(amount) AS total FROM expenses "
            "WHERE expense_date >= ? AND expense_date <= ? GROUP BY category "
            "ORDER BY total DESC",
            (start.isoformat(), end.isoformat()),
        ).fetchall() if start and end else []
        if not rows:
            return "There are no expenses in that period to compare."
        highest = rows[0]
        return (
            f"Your highest expense category for {start:%B %Y} is {highest['category']} "
            f"at {_format_money(highest['total'])}."
        )

    if query_type == "monthly_comparison":
        today = local_today()
        this_start = today.replace(day=1)
        last_start = _shift_month(this_start, -1)
        last_end = this_start - timedelta(days=1)
        values = {}
        for label, table in (("income", "incomes"), ("expense", "expenses")):
            values[label] = []
            for from_day, to_day in ((last_start, last_end), (this_start, today)):
                amount = db.execute(
                    f"SELECT COALESCE(SUM(amount), 0) FROM {table} "
                    "WHERE expense_date >= ? AND expense_date <= ?",
                    (from_day.isoformat(), to_day.isoformat()),
                ).fetchone()[0]
                values[label].append(amount)
        return (
            f"Last month: income {_format_money(values['income'][0])}, expenses "
            f"{_format_money(values['expense'][0])}. This month so far: income "
            f"{_format_money(values['income'][1])}, expenses "
            f"{_format_money(values['expense'][1])}."
        )

    if query_type == "insights":
        if not start or not end:
            start, end = resolve_period("this month")
        categories = db.execute(
            "SELECT category, SUM(amount) AS total FROM expenses "
            "WHERE expense_date >= ? AND expense_date <= ? GROUP BY category "
            "ORDER BY total DESC",
            (start.isoformat(), end.isoformat()),
        ).fetchall()
        income = db.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM incomes WHERE expense_date >= ? AND expense_date <= ?",
            (start.isoformat(), end.isoformat()),
        ).fetchone()[0]
        expenses = db.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM expenses WHERE expense_date >= ? AND expense_date <= ?",
            (start.isoformat(), end.isoformat()),
        ).fetchone()[0]
        if not income and not expenses:
            return "I don't have transactions for this period yet, so I can't make a data-based suggestion."
        result = (
            f"This month your recorded income is {_format_money(income)} and expenses are "
            f"{_format_money(expenses)}. "
        )
        if categories:
            result += (
                f"{categories[0]['category']} is your largest spending category at "
                f"{_format_money(categories[0]['total'])}. "
            )
        previous_month_start = _shift_month(start, -1)
        comparison_end = min(
            _shift_month(previous_month_start, 1) - timedelta(days=1),
            previous_month_start + timedelta(days=(end - start).days),
        )
        previous_month_expenses = db.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM expenses "
            "WHERE expense_date >= ? AND expense_date <= ?",
            (previous_month_start.isoformat(), comparison_end.isoformat()),
        ).fetchone()[0]
        if previous_month_expenses:
            change = (expenses - previous_month_expenses) / previous_month_expenses * 100
            direction = "higher" if change > 0 else "lower"
            result += (
                f"Your spending is {abs(change):.0f}% {direction} than the same number "
                f"of days last month. "
            )
        cutoff = local_today() - timedelta(days=90)
        recent_expenses = db.execute(
            "SELECT id, description, amount, category FROM expenses "
            "WHERE expense_date >= ? AND expense_date <= ?",
            (cutoff.isoformat(), local_today().isoformat()),
        ).fetchall()
        category_baselines = {
            row["category"].casefold(): (float(row["total"]), row["count"])
            for row in db.execute(
                "SELECT category, SUM(amount) AS total, COUNT(*) AS count FROM expenses "
                "WHERE expense_date >= ? AND expense_date <= ? GROUP BY category",
                (cutoff.isoformat(), local_today().isoformat()),
            ).fetchall()
        }
        unusual = []
        for expense in recent_expenses:
            total, count = category_baselines[expense["category"].casefold()]
            if count >= 4 and float(expense["amount"]) > 2 * (
                (total - float(expense["amount"])) / (count - 1)
            ):
                unusual.append(expense)
        if unusual:
            expense = max(unusual, key=lambda row: float(row["amount"]))
            result += (
                f"One unusually high recent {expense['category']} expense stands out: "
                f"{expense['description']} at {_format_money(expense['amount'])}, more "
                "than twice the average of at least three other recent transactions "
                "in that category. "
            )
        else:
            result += "I didn't find a recent expense more than twice its category's average based on at least three comparable transactions. "
        if income > expenses:
            suggested = round(income * 0.2, 2)
            result += (
                f"Based on this month's recorded income, a possible 20% savings target "
                f"would be {_format_money(suggested)}; adjust it to fit your needs."
            )
        elif income:
            result += "Your recorded expenses are at or above income this month; review the largest categories before setting a savings target."
        return result

    return "I couldn't determine which finance report you want. Try asking about your balance, a date range, or your last transactions."


def _target_matches(intent, row, kind):
    target_type = intent.get("target_type")
    if target_type and target_type != kind:
        return False
    category = intent.get("target_category")
    if category and row["category"].casefold() != category.casefold():
        return False
    target_date = _validate_iso_date(intent.get("target_date"))
    if target_date and row["expense_date"] != target_date.isoformat():
        return False
    target_amount = intent.get("target_amount")
    if target_amount is not None and abs(float(row["amount"]) - float(target_amount)) > 0.005:
        return False
    return True


def _find_target(db, intent):
    records = _read_transactions(db)
    matches = [
        row for row in records
        if _target_matches(intent, row, row["transaction_type"])
    ]
    if intent.get("target_last"):
        return matches[:1]
    return matches


def build_preview(db, intent):
    kind = intent.get("transaction_type")
    if intent.get("kind") == "create":
        if kind not in TRANSACTION_TABLES:
            return {"reply": "Should I record this as income or an expense?"}
        categories = INCOME_CATEGORIES if kind == "income" else EXPENSE_CATEGORIES
        amount = intent.get("amount")
        amount_value = _positive_amount(amount)
        description = (intent.get("description") or "").strip()
        category = intent.get("category")
        raw_date = intent.get("date")
        transaction_date = (
            local_today() if raw_date in (None, "")
            else _validate_iso_date(raw_date)
        )
        if (
            amount_value is None or not description or category not in categories
            or transaction_date is None
        ):
            missing = []
            if amount_value is None:
                missing.append("a positive amount")
            if not description:
                missing.append("a description")
            if category not in categories:
                missing.append("a valid category")
            if transaction_date is None:
                missing.append("a valid date")
            return {"reply": "Please provide " + ", ".join(missing) + " before I prepare a confirmation."}
        details = {
            "transaction_type": kind,
            "amount": round(amount_value, 2),
            "description": description[:200],
            "category": category,
            "expense_date": transaction_date.isoformat(),
        }
        return {"action": "create", "details": details}

    matches = _find_target(db, intent)
    if len(matches) != 1:
        if not matches:
            return {"reply": "I couldn't find a matching transaction in your database. Try specifying the date, type, category, or amount."}
        options = "\n".join(
            f"- {row['expense_date']} · {row['transaction_type'].title()} · {row['description']} "
            f"({row['category']}) · {_format_money(row['amount'])}"
            for row in matches[:5]
        )
        return {"reply": "I found more than one possible transaction. Please be more specific:\n" + options}

    current = matches[0]
    details = {
        "transaction_type": current["transaction_type"],
        "id": current["id"],
        "amount": float(current["amount"]),
        "description": current["description"],
        "category": current["category"],
        "expense_date": current["expense_date"],
    }
    if intent.get("kind") == "delete":
        return {"action": "delete", "details": details}
    if intent.get("kind") == "update":
        if not any(
            intent.get(field) is not None
            for field in ("new_amount", "new_description", "new_category", "new_date")
        ):
            return {"reply": "What detail would you like to change: amount, description, category, or date?"}
        updated = dict(details)
        for field in ("amount", "description", "category", "expense_date"):
            new_value = intent.get({
                "amount": "new_amount",
                "description": "new_description",
                "category": "new_category",
                "expense_date": "new_date",
            }[field])
            if new_value is not None:
                updated[field] = new_value
        amount_value = _positive_amount(updated["amount"])
        categories = INCOME_CATEGORIES if current["transaction_type"] == "income" else EXPENSE_CATEGORIES
        parsed_date = _validate_iso_date(updated["expense_date"])
        if (
            not updated["description"]
            or not str(updated["description"]).strip()
            or amount_value is None
            or updated["category"] not in categories
            or parsed_date is None
        ):
            return {"reply": "I couldn't validate those revised details. Please specify a positive amount, valid category, description, and date."}
        updated["description"] = str(updated["description"]).strip()[:200]
        updated["amount"] = round(amount_value, 2)
        updated["expense_date"] = parsed_date.isoformat()
        return {"action": "update", "details": updated}
    return {"reply": "Tell me whether you want to add, change, delete, or ask about a transaction."}


def store_pending_action(session_id, action, details):
    token = os.urandom(32).hex()
    with ACTION_LOCK:
        now = time.monotonic()
        for old_token, old in list(PENDING_ACTIONS.items()):
            if old["expires_at"] <= now:
                del PENDING_ACTIONS[old_token]
        PENDING_ACTIONS[token] = {
            "session_id": session_id,
            "action": action,
            "details": details,
            "expires_at": now + ACTION_TTL_SECONDS,
        }
    return token


def execute_pending_action(db, session_id, token, choice, edited_details=None):
    with ACTION_LOCK:
        pending = PENDING_ACTIONS.get(token)
        if (
            not pending
            or pending["session_id"] != session_id
            or pending["expires_at"] <= time.monotonic()
        ):
            PENDING_ACTIONS.pop(token, None)
            return {"ok": False, "reply": "That confirmation expired or is no longer available. Please ask again."}
        del PENDING_ACTIONS[token]
        if choice == "cancel":
            return {"ok": True, "reply": "Cancelled. No changes were made."}
        if choice != "confirm":
            return {"ok": False, "reply": "Choose Confirm or Cancel."}

        action = pending["action"]
        details = dict(pending["details"])
        if edited_details:
            allowed = {"amount", "description", "category", "expense_date"}
            for key, value in edited_details.items():
                if key not in allowed:
                    return {"ok": False, "reply": "The edited confirmation contains unsupported fields."}
                details[key] = value
        kind = details.get("transaction_type")
        table = TRANSACTION_TABLES.get(kind)
        categories = INCOME_CATEGORIES if kind == "income" else EXPENSE_CATEGORIES
        try:
            if table is None:
                raise ValueError("Invalid transaction type.")
            if action in ("create", "update"):
                parsed_date = _validate_iso_date(details.get("expense_date"))
                amount = _positive_amount(details.get("amount"))
                description = str(details.get("description", "")).strip()
                category = details.get("category")
                if (
                    not parsed_date or amount is None or not description
                    or len(description) > 200 or category not in categories
                ):
                    raise ValueError("The transaction details are invalid.")
                details.update(
                    amount=round(amount, 2),
                    description=description,
                    expense_date=parsed_date.isoformat(),
                )

            db.execute("BEGIN IMMEDIATE")
            if action == "create":
                db.execute(
                    f"INSERT INTO {table} (description, amount, expense_date, category, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        details["description"], details["amount"], details["expense_date"],
                        details["category"], datetime.now(TIMEZONE).isoformat(timespec="seconds"),
                    ),
                )
            elif action == "update":
                cursor = db.execute(
                    f"UPDATE {table} SET description=?, amount=?, expense_date=?, category=? "
                    "WHERE id=?",
                    (
                        details["description"], details["amount"], details["expense_date"],
                        details["category"], details["id"],
                    ),
                )
                if cursor.rowcount != 1:
                    raise ValueError("The transaction no longer exists.")
            elif action == "delete":
                cursor = db.execute(f"DELETE FROM {table} WHERE id=?", (details["id"],))
                if cursor.rowcount != 1:
                    raise ValueError("The transaction no longer exists.")
            else:
                raise ValueError("Unsupported action.")
            db.commit()
        except (TypeError, ValueError) as error:
            db.rollback()
            return {"ok": False, "reply": str(error)}
        except Exception:
            db.rollback()
            LOGGER.exception("Finance chatbot transaction failed.")
            return {"ok": False, "reply": "I couldn't save that change because of a database error. Please try again."}

        if action == "create":
            return {
                "ok": True,
                "action": action,
                "transaction_type": kind,
                "reply": f"{kind.title()} added successfully.",
            }
        if action == "update":
            return {
                "ok": True,
                "action": action,
                "transaction_type": kind,
                "reply": f"{kind.title()} updated successfully.",
            }
        return {
            "ok": True,
            "action": action,
            "transaction_type": kind,
            "reply": f"{kind.title()} deleted successfully.",
        }
