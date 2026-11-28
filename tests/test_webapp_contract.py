import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "webapp" / "index.html").read_text(encoding="utf-8")
API = (ROOT / "miniapp_api.py").read_text(encoding="utf-8")


class MiniAppContractTests(unittest.TestCase):
    def test_menu_button_uses_authenticated_http_api_not_send_data(self):
        self.assertIn("tg.initData", HTML)
        self.assertIn('fetch("/api/"+path', HTML)
        self.assertNotIn("tg.sendData", HTML)

    def test_all_user_features_have_home_entries(self):
        for action in (
            "talk", "predict", "postcard", "video", "story", "joke",
            "surprise", "letter", "voices", "daily", "parents",
            "welcome", "invite",
        ):
            self.assertIn(f'data-open="{action}"', HTML)

    def test_api_exposes_every_mini_app_workflow(self):
        for route in (
            "/api/bootstrap", "/api/predict", "/api/chat", "/api/postcard",
            "/api/video", "/api/fun", "/api/surprise", "/api/letter",
            "/api/voice", "/api/daily", "/api/parents", "/api/invite",
            "/api/welcome-video", "/api/chat-reset",
        ):
            self.assertIn(route, API)

    def test_frontend_does_not_contain_provider_secrets(self):
        for secret_name in ("OPENAI_API_KEY", "GEMINI_API_KEY", "BOT_TOKEN"):
            self.assertNotIn(secret_name, HTML)

    def test_frontend_has_no_inline_script_parse_error_markers(self):
        scripts = re.findall(r"<script>(.*?)</script>", HTML, flags=re.DOTALL)
        self.assertTrue(scripts)
        self.assertTrue(all(script.strip() for script in scripts))


if __name__ == "__main__":
    unittest.main()
