import os
import json
import tempfile
import unittest
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch


_test_directory = tempfile.TemporaryDirectory()
os.environ["EXPENSE_TRACKER_DB"] = os.path.join(_test_directory.name, "test-expenses.db")
os.environ["EXPENSE_TRACKER_EXPENSES_CSV"] = os.path.join(_test_directory.name, "expenses.csv")
os.environ["EXPENSE_TRACKER_INCOMES_CSV"] = os.path.join(_test_directory.name, "incomes.csv")

import app
import finance_chatbot


class FinanceChatbotTests(unittest.TestCase):
    def setUp(self):
        finance_chatbot.PENDING_ACTIONS.clear()
        with app.get_db() as db:
            db.execute("DELETE FROM expenses")
            db.execute("DELETE FROM incomes")
        self.client = app.app.test_client()

    def _confirm(self, response, choice="confirm", details=None):
        result = response.get_json()
        return self.client.post(
            "/api/finance-chat/confirm",
            json={"token": result["token"], "choice": choice, "details": details},
        )

    def test_income_requires_confirmation_and_duplicate_confirm_is_rejected(self):
        intent = {
            "kind": "create",
            "transaction_type": "income",
            "amount": 15000,
            "description": "Monthly salary",
            "category": "Salary",
            "date": finance_chatbot.local_today().isoformat(),
        }
        with patch.object(finance_chatbot, "parse_intent", return_value=intent):
            preview = self.client.post("/api/finance-chat", json={"message": "I received salary"})
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.get_json()["action"], "create")
        with app.get_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM incomes").fetchone()[0], 0)

        confirmed = self._confirm(preview)
        self.assertTrue(confirmed.get_json()["ok"])
        duplicate = self._confirm(preview)
        self.assertFalse(duplicate.get_json()["ok"])
        with app.get_db() as db:
            row = db.execute("SELECT amount, category, created_at FROM incomes").fetchone()
            self.assertEqual(row["amount"], 15000)
            self.assertEqual(row["category"], "Salary")
            self.assertTrue(row["created_at"])

    def test_update_targets_most_recent_matching_expense_and_respects_edits(self):
        today = finance_chatbot.local_today().isoformat()
        with app.get_db() as db:
            db.execute(
                "INSERT INTO expenses (description, amount, expense_date, category, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                ("Lunch", 200, today, "Food", "2026-01-01T10:00:00+05:30"),
            )
        intent = {
            "kind": "update",
            "target_type": "expense",
            "target_category": "Food",
            "target_date": None,
            "target_amount": None,
            "target_last": True,
            "new_amount": 150,
        }
        with patch.object(finance_chatbot, "parse_intent", return_value=intent):
            preview = self.client.post("/api/finance-chat", json={"message": "Change my last food expense"})
        self.assertEqual(preview.get_json()["action"], "update")
        confirmed = self._confirm(
            preview,
            details={
                "amount": "125",
                "description": "Lunch",
                "category": "Food",
                "expense_date": today,
            },
        )
        self.assertTrue(confirmed.get_json()["ok"])
        with app.get_db() as db:
            self.assertEqual(db.execute("SELECT amount FROM expenses").fetchone()[0], 125)

    def test_cancel_does_not_create_transaction(self):
        intent = {
            "kind": "create",
            "transaction_type": "expense",
            "amount": 200,
            "description": "Lunch",
            "category": "Food",
            "date": finance_chatbot.local_today().isoformat(),
        }
        with patch.object(finance_chatbot, "parse_intent", return_value=intent):
            preview = self.client.post("/api/finance-chat", json={"message": "I spent 200 on lunch"})
        cancelled = self._confirm(preview, choice="cancel")
        self.assertTrue(cancelled.get_json()["ok"])
        with app.get_db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM expenses").fetchone()[0], 0)

    def test_delete_uses_confirmation_and_removes_only_selected_transaction(self):
        today = finance_chatbot.local_today().isoformat()
        with app.get_db() as db:
            for description, amount, created_at in (
                ("Lunch", 200, "2026-01-01T10:00:00+05:30"),
                ("Tea", 40, "2026-01-02T10:00:00+05:30"),
            ):
                db.execute(
                    "INSERT INTO expenses (description, amount, expense_date, category, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (description, amount, today, "Food", created_at),
                )
        intent = {
            "kind": "delete",
            "target_type": "expense",
            "target_category": "Food",
            "target_date": None,
            "target_amount": None,
            "target_last": True,
        }
        with patch.object(finance_chatbot, "parse_intent", return_value=intent):
            preview = self.client.post(
                "/api/finance-chat", json={"message": "Delete my last food expense"}
            )
        self.assertEqual(preview.get_json()["details"]["description"], "Tea")
        self.assertTrue(self._confirm(preview).get_json()["ok"])
        with app.get_db() as db:
            descriptions = [
                row["description"] for row in db.execute("SELECT description FROM expenses")
            ]
        self.assertEqual(descriptions, ["Lunch"])

    def test_expense_query_uses_database_totals_for_yesterday(self):
        yesterday = (finance_chatbot.local_today() - timedelta(days=1)).isoformat()
        with app.get_db() as db:
            db.execute(
                "INSERT INTO expenses (description, amount, expense_date, category, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                ("Groceries", 245.5, yesterday, "Food", yesterday + "T12:00:00"),
            )
        intent = {"kind": "query", "query_type": "total_expense"}
        with patch.object(finance_chatbot, "parse_intent", return_value=intent):
            response = self.client.post(
                "/api/finance-chat", json={"message": "How much did I spend yesterday?"}
            )
        self.assertIn("₹245.50", response.get_json()["reply"])

    def test_dashboard_contains_the_chat_launcher(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Paisa Gela Kuthe AI", response.data)

    def test_date_expressions_resolve_using_the_selected_local_day(self):
        fixed_today = date(2026, 1, 5)
        self.assertEqual(
            finance_chatbot.resolve_period("last 7 days", today=fixed_today),
            (date(2025, 12, 30), fixed_today),
        )
        self.assertEqual(
            finance_chatbot.resolve_period("expenses in December 2026", today=fixed_today),
            (date(2026, 12, 1), date(2026, 12, 31)),
        )
        self.assertEqual(
            finance_chatbot.resolve_period(
                "from 1 December to 15 December", today=fixed_today
            ),
            (date(2026, 12, 1), date(2026, 12, 15)),
        )

    def test_gemini_intent_uses_structured_output_without_a_live_request(self):
        expected = {"kind": "query", "query_type": "current_balance"}
        client = SimpleNamespace(
            interactions=SimpleNamespace(
                create=Mock(
                    return_value=SimpleNamespace(output_text=json.dumps(expected))
                )
            )
        )
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with patch.object(finance_chatbot.genai, "Client", return_value=client) as factory:
                result = finance_chatbot.parse_intent("What is my balance?", ["Check my balance"])
        self.assertEqual(result, expected)
        self.assertFalse(client.interactions.create.call_args.kwargs["store"])
        self.assertIn(
            "Recent user messages",
            client.interactions.create.call_args.kwargs["input"],
        )
        factory.assert_called_once()

    def test_cross_origin_request_is_rejected(self):
        response = self.client.post(
            "/api/finance-chat",
            json={"message": "What is my balance?"},
            headers={"Origin": "https://example.invalid"},
        )
        self.assertEqual(response.status_code, 403)

    def test_chat_explains_when_no_gemini_key_is_configured(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            response = self.client.post(
                "/api/finance-chat", json={"message": "What is my current balance?"}
            )
        self.assertEqual(response.status_code, 503)
        self.assertIn("replacement key", response.get_json()["error"])


if __name__ == "__main__":
    unittest.main()
