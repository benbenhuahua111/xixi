"""Regression tests for the entries view. Run with python -m unittest discover -s tests."""
import os
import unittest
from datetime import date
from unittest.mock import patch

# Configure SQLAlchemy before importing the application, even on a configured host.
with patch.dict(os.environ, DATABASE_URL="sqlite:///:memory:", PYTHON_DOTENV_DISABLED="1"):
    from app import Entry, User, app, db


class EntriesTest(unittest.TestCase):
    def setUp(self):
        self.assertEqual(app.config["SQLALCHEMY_DATABASE_URI"], "sqlite:///:memory:")
        app.config.update(TESTING=True, SECRET_KEY="local-fixtures-only")
        with app.app_context():
            self.assertEqual(db.engine.url.database, ":memory:")
            db.create_all()
            db.session.add_all([
                User(id=1, email="one@example.invalid", password_hash="unused"),
                User(id=2, email="two@example.invalid", password_hash="unused"),
            ])
            for i in range(1, 22):
                db.session.add(Entry(
                    user_id=1, date=date(2025, 11, 8), direction="收入",
                    amount=2, net_cny=2, note=f"fixture-{i:02d}",
                ))
            db.session.add(Entry(
                user_id=1, date=date(2025, 11, 7), direction="支出",
                amount=3, net_cny=-3, note="other-day",
            ))
            db.session.add(Entry(
                user_id=2, date=date(2025, 11, 9), direction="收入",
                amount=8, net_cny=8, note="other-user",
            ))
            db.session.commit()
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session["_user_id"] = "1"

    def tearDown(self):
        with app.app_context():
            db.session.remove()
            db.engine.dispose()

    def page(self, **params):
        response = self.client.get("/entries", query_string=params)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_order_isolation_and_per_page_sum(self):
        first = self.page()
        self.assertLess(first.index("fixture-21"), first.index("fixture-02"))
        self.assertNotIn("fixture-01", first)
        self.assertNotIn("other-user", first)
        self.assertIn("40.00 CNY", first)
        last = self.page(page=2)
        self.assertIn("fixture-01", last)
        self.assertIn("other-day", last)
        self.assertNotIn("fixture-02", last)
        self.assertIn("-1.00 CNY", last)

    def test_filters_survive_pagination(self):
        filters = dict(kw="fixture", dir="收入", start_date="2025-11-08", end_date="2025-11-08")
        first = self.page(**filters)
        self.assertIn("page=2", first)
        self.assertIn("kw=fixture", first)
        last = self.page(page=2, **filters)
        self.assertIn("fixture-01", last)
        self.assertNotIn("other-day", last)
        self.assertIn("2.00 CNY", last)

    def test_empty_and_invalid_pages(self):
        self.assertNotIn("fixture-", self.page(kw="not-found"))
        self.assertNotIn("fixture-", self.page(page=42))
        self.assertIn("fixture-21", self.page(page="bad"))
