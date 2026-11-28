import base64
import unittest
from unittest.mock import patch

import ai_provider


class GeminiVideoTests(unittest.TestCase):
    def setUp(self):
        self.png = b"\x89PNG\r\n\x1a\n" + b"fake-png-payload"
        self.mp4 = b"\x00\x00\x00\x18ftypisom" + b"fake-mp4-payload"

    @patch("ai_provider.GEMINI_API_KEY", "test-api-key")
    @patch("ai_provider.GEMINI_VIDEO_MODEL", "test-omni-model")
    @patch("ai_provider._gemini_interaction")
    def test_inline_video_data_is_decoded(self, interaction):
        interaction.return_value = {
            "status": "completed",
            "output_video": {"data": base64.b64encode(self.mp4).decode("ascii")},
        }
        result = ai_provider._generate_gemini_video_sync(
            "Animate this winter image.", self.png
        )
        self.assertEqual(result, self.mp4)
        self.assertEqual(interaction.call_count, 1)
        payload = interaction.call_args.args[0]
        self.assertEqual(payload["model"], "test-omni-model")
        self.assertEqual(payload["response_format"]["aspect_ratio"], "9:16")
        self.assertEqual(payload["generation_config"]["video_config"]["task"], "image_to_video")

    @patch("ai_provider.GEMINI_API_KEY", "test-api-key")
    @patch("ai_provider.GEMINI_VIDEO_MODEL", "test-omni-model")
    @patch("ai_provider._gemini_interaction")
    def test_falls_back_to_second_omni_model(self, interaction):
        interaction.side_effect = [
            RuntimeError("model not found"),
            {
                "status": "completed",
                "steps": [{
                    "type": "model_output",
                    "content": [{
                        "type": "video",
                        "data": base64.b64encode(self.mp4).decode("ascii"),
                    }],
                }],
            },
        ]
        result = ai_provider._generate_gemini_video_sync(
            "Animate this winter image.", self.png
        )
        self.assertEqual(result, self.mp4)
        self.assertEqual(interaction.call_count, 2)
        self.assertEqual(
            interaction.call_args_list[1].args[0]["model"],
            "gemini-omni-1.1-flash",
        )

    @patch("ai_provider.GEMINI_API_KEY", "")
    def test_video_generation_requires_gemini_key(self):
        with self.assertRaises(RuntimeError):
            ai_provider._generate_gemini_video_sync("Animate this.", self.png)


if __name__ == "__main__":
    unittest.main()
