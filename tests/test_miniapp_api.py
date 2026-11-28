import hashlib
import hmac
import json
import unittest
from urllib.parse import urlencode

from miniapp_api import MAX_INIT_AGE_SECONDS, validate_telegram_init_data


class TelegramInitDataTests(unittest.TestCase):
    def make_init_data(self, token, user_id=12345, auth_date=None):
        import time
        timestamp = int(time.time()) if auth_date is None else int(auth_date)
        values = {
            "auth_date": str(timestamp),
            "user": json.dumps(
                {"id": user_id, "first_name": "Test", "username": "test_user"},
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            "query_id": "AAExampleQueryId",
            "signature": "telegram-third-party-signature-field",
        }
        check_string = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
        secret_key = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
        values["hash"] = hmac.new(
            secret_key, check_string.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        return urlencode(values)

    def test_valid_init_data_returns_verified_user(self):
        token = "123456:example-test-token"
        init_data = self.make_init_data(token, user_id=987654)
        user = validate_telegram_init_data(init_data, token)
        self.assertEqual(user["id"], 987654)
        self.assertEqual(user["first_name"], "Test")
        self.assertEqual(user["username"], "test_user")

    def test_optional_signature_field_is_included_in_bot_hmac(self):
        token = "123456:example-test-token"
        init_data = self.make_init_data(token)
        user = validate_telegram_init_data(init_data, token)
        self.assertEqual(user["id"], 12345)

    def test_tampered_user_data_is_rejected(self):
        token = "123456:example-test-token"
        init_data = self.make_init_data(token).replace("Test", "Hacker")
        with self.assertRaises(ValueError):
            validate_telegram_init_data(init_data, token)

    def test_wrong_bot_token_is_rejected(self):
        init_data = self.make_init_data("123456:correct-token")
        with self.assertRaises(ValueError):
            validate_telegram_init_data(init_data, "123456:wrong-token")

    def test_expired_init_data_is_rejected(self):
        import time
        token = "123456:example-test-token"
        expired = int(time.time()) - MAX_INIT_AGE_SECONDS - 10
        init_data = self.make_init_data(token, auth_date=expired)
        with self.assertRaises(ValueError):
            validate_telegram_init_data(init_data, token)

    def test_future_auth_date_is_rejected(self):
        import time
        token = "123456:example-test-token"
        future = int(time.time()) + 600
        init_data = self.make_init_data(token, auth_date=future)
        with self.assertRaises(ValueError):
            validate_telegram_init_data(init_data, token)

    def test_missing_hash_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_telegram_init_data("user=%7B%22id%22%3A1%7D", "token")


if __name__ == "__main__":
    unittest.main()
