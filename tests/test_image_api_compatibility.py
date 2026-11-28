import base64
import unittest
from types import SimpleNamespace
from unittest.mock import patch, Mock

import ai_provider
from miniapp_api import _friendly_ai_error


class OpenAIImageCompatibilityTests(unittest.TestCase):
    @patch("ai_provider.OPENAI_IMAGE_MODEL", "gpt-image-2.6-flare")
    @patch("ai_provider._client")
    def test_images_api_call_omits_unsupported_safety_identifier(self, client_factory):
        image = b"\x89PNG\r\n\x1a\nsample-image"
        fake_client = Mock()
        fake_client.images.generate.return_value = SimpleNamespace(
            data=[SimpleNamespace(b64_json=base64.b64encode(image).decode("ascii"))]
        )
        client_factory.return_value = fake_client

        result = ai_provider._generate_image_sync(
            "A beautiful snowy New Year postcard.", safety_identifier="hashed-user"
        )

        self.assertEqual(result, image)
        kwargs = fake_client.images.generate.call_args.kwargs
        self.assertNotIn("safety_identifier", kwargs)
        self.assertEqual(kwargs["model"], "gpt-image-2.6-flare")

    @patch("ai_provider.OPENAI_IMAGE_MODEL", "invalid-model")
    @patch("ai_provider._client")
    def test_invalid_model_falls_back_to_supported_image_model(self, client_factory):
        image = b"\x89PNG\r\n\x1a\nsample-image"
        fake_client = Mock()
        fake_client.images.generate.side_effect = [
            RuntimeError("model not found"),
            SimpleNamespace(data=[SimpleNamespace(
                b64_json=base64.b64encode(image).decode("ascii")
            )]),
        ]
        client_factory.return_value = fake_client

        result = ai_provider._generate_image_sync("Snowy postcard.")
        self.assertEqual(result, image)
        self.assertEqual(fake_client.images.generate.call_count, 2)
        self.assertEqual(
            fake_client.images.generate.call_args_list[1].kwargs["model"],
            "gpt-image-2.5-flare",
        )

    @patch("ai_provider.OPENAI_IMAGE_MODEL", "gpt-image-2.6-flare")
    @patch("ai_provider._client")
    def test_billing_error_does_not_make_wasted_model_fallback_calls(self, client_factory):
        fake_client = Mock()
        fake_client.images.generate.side_effect = RuntimeError(
            "Error 429: You have no credits remaining. Add credits to continue."
        )
        client_factory.return_value = fake_client
        with self.assertRaisesRegex(RuntimeError, "billing/quota"):
            ai_provider._generate_image_sync("Snowy postcard.")
        self.assertEqual(fake_client.images.generate.call_count, 1)


class FriendlyProviderErrorTests(unittest.TestCase):
    def test_openai_billing_error_is_actionable(self):
        message = _friendly_ai_error(
            RuntimeError("insufficient_quota: no credits remaining"), "Открытка"
        )
        self.assertIn("закончился API-баланс", message)

    def test_google_rate_limit_is_actionable(self):
        message = _friendly_ai_error(
            RuntimeError("HTTP 429: rate limit exceeded"), "Голос"
        )
        self.assertIn("закончился лимит запросов", message)


if __name__ == "__main__":
    unittest.main()
