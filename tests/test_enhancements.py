import sqlite3
import unittest
from datetime import date

from enhancements import _ensure_schema, _extract_wish, _fallback_daily_message


class EnhancementSmokeTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute(
            "CREATE TABLE bot_settings (setting_key TEXT PRIMARY KEY, setting_value TEXT NOT NULL)"
        )
        _ensure_schema(self.db)

    def tearDown(self):
        self.db.close()

    def test_parent_contest_tables_are_created(self):
        names = {
            row["name"]
            for row in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        self.assertIn("parent_entries", names)
        self.assertIn("contest_draws", names)
        self.assertIn("daily_subscriptions", names)
        self.assertIn("daily_deliveries", names)

    def test_wish_is_extracted_from_first_line(self):
        self.assertEqual(
            _extract_wish("Подарок: велосипед\n\nЗдравствуйте, Дед Мороз!"),
            "велосипед",
        )

    def test_wish_fallback_keeps_first_line(self):
        self.assertEqual(
            _extract_wish("Хочу конструктор\nПисьмо ниже"),
            "конструктор",
        )

    def test_daily_fallback_is_nonempty_and_repeatable_per_date(self):
        day = date(2026, 12, 1)
        first = _fallback_daily_message(day)
        second = _fallback_daily_message(day)
        self.assertTrue(first)
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
