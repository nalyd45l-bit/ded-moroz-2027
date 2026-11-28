import tempfile
import unittest
from pathlib import Path

import bot


class PrivacyAndVoiceMailTests(unittest.TestCase):
    def setUp(self):
        if bot.db is not None:
            try:
                bot.db.close()
            except Exception:
                pass
        self.temp_dir = tempfile.TemporaryDirectory()
        bot.DB_PATH = Path(self.temp_dir.name) / "test.sqlite3"
        bot.init_db()

    def tearDown(self):
        if bot.db is not None:
            bot.db.close()
            bot.db = None
        self.temp_dir.cleanup()

    def test_registration_does_not_store_display_name(self):
        bot.register_user(10101, "Private Display Name")
        row = bot.db.execute(
            "SELECT first_name FROM users WHERE user_id=?", (10101,)
        ).fetchone()
        self.assertEqual(row["first_name"], "")

    def test_santa_letter_is_one_time_and_persistent(self):
        self.assertTrue(bot.save_santa_letter_once(20202, "Хочу, чтобы наступил Новый год."))
        self.assertTrue(bot.has_santa_letter(20202))
        self.assertFalse(bot.save_santa_letter_once(20202, "Это второе письмо."))
        bot.update_santa_letter_reply(20202, "Спасибо за письмо!", status="replied")
        row = bot.db.execute(
            "SELECT letter_text,reply_text FROM santa_letters WHERE user_id=?", (20202,)
        ).fetchone()
        self.assertEqual(row["letter_text"], "[answered and redacted]")
        self.assertEqual(row["reply_text"], "")
        bot.db.close()
        bot.init_db()
        self.assertTrue(bot.has_santa_letter(20202))

    def test_old_daily_letter_history_becomes_permanent_lock(self):
        bot.db.execute(
            "INSERT INTO letter_usage(user_id,usage_date,letters) VALUES(30303,'2026-11-01',1)"
        )
        bot.db.commit()
        bot.db.close()
        bot.init_db()
        self.assertTrue(bot.has_santa_letter(30303))

    def test_voice_chat_history_is_bounded(self):
        for index in range(20):
            bot.add_talk_message(40404, "user", f"message {index}")
        history = bot.get_talk_history(40404, limit=30)
        self.assertEqual(len(history), 16)
        self.assertEqual(history[0]["content"], "message 4")
        self.assertEqual(history[-1]["content"], "message 19")

    def test_voice_chat_can_be_cleared(self):
        bot.add_talk_message(50505, "user", "Привет, Дед Мороз!")
        bot.clear_talk_history(50505)
        self.assertEqual(bot.get_talk_history(50505), [])

    def test_daily_talk_quota_survives_history_pruning(self):
        for index in range(20):
            bot.add_talk_message(60606, "user", f"turn {index}")
            bot.add_talk_message(60606, "assistant", f"reply {index}")
        self.assertEqual(bot.talk_count_today(60606), 20)
        self.assertEqual(len(bot.get_talk_history(60606, limit=30)), 16)

    def test_obvious_contact_details_are_redacted(self):
        text = bot.redact_sensitive_text(
            "Моя почта test@example.com, телефон +49 123 456 7890."
        )
        self.assertNotIn("test@example.com", text)
        self.assertNotIn("+49 123 456 7890", text)
        self.assertIn("[email скрыт]", text)
        self.assertIn("[номер скрыт]", text)

    def test_safety_identifier_is_stable_and_does_not_expose_user_id(self):
        first = bot.user_safety_identifier(70707)
        second = bot.user_safety_identifier(70707)
        self.assertEqual(first, second)
        self.assertEqual(len(first), 64)
        self.assertNotIn("70707", first)


if __name__ == "__main__":
    unittest.main()
