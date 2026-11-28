import base64
import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

import miniapp_api
import bot as santa


class MiniAppRootRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_root_serves_application_html_not_directory_listing(self):
        async with TestClient(TestServer(miniapp_api.create_app(None))) as client:
            response = await client.get("/")
            body = await response.text()
            self.assertEqual(response.status, 200)
            self.assertIn("text/html", response.headers.get("Content-Type", ""))
            self.assertIn("Резиденция Деда Мороза", body)
            self.assertNotIn("Index of /", body)
            self.assertIn("no-store", response.headers.get("Cache-Control", ""))

    async def test_index_html_alias_and_favicon_are_handled(self):
        async with TestClient(TestServer(miniapp_api.create_app(None))) as client:
            index = await client.get("/index.html")
            favicon = await client.get("/favicon.ico")
            self.assertEqual(index.status, 200)
            self.assertIn("<!doctype html>", (await index.text()).lower())
            self.assertEqual(favicon.status, 204)


class MiniAppAIPostcardTests(unittest.IsolatedAsyncioTestCase):
    async def test_postcard_does_not_substitute_a_fake_image_when_ai_is_disabled(self):
        payload = {"greeting": "С Новым годом!", "style": "classic"}
        with patch("miniapp_api._payload", new=AsyncMock(return_value=payload)), \
             patch("miniapp_api._user", new=AsyncMock(return_value={"id": 123})), \
             patch.object(santa, "media_usage_today", return_value=0), \
             patch.object(santa, "IMAGE_DAILY_LIMIT", 3), \
             patch.object(santa, "IMAGE_FEATURE_ENABLED", False), \
             patch("miniapp_api.ai_provider.has_ai", return_value=False), \
             patch.object(santa, "record_media_generation") as record:
            response = await miniapp_api.postcard(object())

        data = json.loads(response.text)
        self.assertEqual(response.status, 503)
        self.assertFalse(data["ok"])
        self.assertNotIn("image", data)
        record.assert_not_called()

    async def test_postcard_returns_real_ai_png_and_records_usage_on_success(self):
        png = b"\x89PNG\r\n\x1a\nreal-ai-image"
        payload = {"greeting": "Пусть мечты сбываются!", "style": "premium"}
        with patch("miniapp_api._payload", new=AsyncMock(return_value=payload)), \
             patch("miniapp_api._user", new=AsyncMock(return_value={"id": 123})), \
             patch.object(santa, "media_usage_today", return_value=0), \
             patch.object(santa, "IMAGE_DAILY_LIMIT", 3), \
             patch.object(santa, "IMAGE_FEATURE_ENABLED", True), \
             patch("miniapp_api.ai_provider.has_ai", return_value=True), \
             patch.object(santa, "generate_postcard_image", new=AsyncMock(return_value=png)), \
             patch.object(santa, "record_media_generation") as record, \
             patch("miniapp_api._profile", return_value={}):
            response = await miniapp_api.postcard(object())

        data = json.loads(response.text)
        self.assertEqual(response.status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["mimeType"], "image/png")
        self.assertEqual(base64.b64decode(data["image"]), png)
        self.assertEqual(data["message"], "Готово! Изображение создано нейросетью.")
        record.assert_called_once_with(123, "image", santa.IMAGE_MODEL)

    async def test_postcard_reports_provider_quota_error_without_fallback(self):
        payload = {"greeting": "Счастья в новом году!", "style": "classic"}
        with patch("miniapp_api._payload", new=AsyncMock(return_value=payload)), \
             patch("miniapp_api._user", new=AsyncMock(return_value={"id": 123})), \
             patch.object(santa, "media_usage_today", return_value=0), \
             patch.object(santa, "IMAGE_DAILY_LIMIT", 3), \
             patch.object(santa, "IMAGE_FEATURE_ENABLED", True), \
             patch("miniapp_api.ai_provider.has_ai", return_value=True), \
             patch.object(santa, "generate_postcard_image", new=AsyncMock(
                 side_effect=RuntimeError("OpenAI image billing/quota error: no credits remaining")
             )), \
             patch.object(santa, "record_generation_error") as record_error, \
             patch.object(santa, "record_media_generation") as record_usage:
            response = await miniapp_api.postcard(object())

        data = json.loads(response.text)
        self.assertEqual(response.status, 503)
        self.assertFalse(data["ok"])
        self.assertNotIn("image", data)
        self.assertIn("API-баланс", data["error"])
        record_error.assert_called_once()
        record_usage.assert_not_called()


class MiniAppChatRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_voice_transcription_does_not_store_a_ghost_message(self):
        payload = {
            "audio": base64.b64encode(b"recorded voice bytes").decode("ascii"),
            "mimeType": "audio/webm",
        }
        with patch("miniapp_api._payload", new=AsyncMock(return_value=payload)), \
             patch("miniapp_api._user", new=AsyncMock(return_value={"id": 123})), \
             patch("miniapp_api.ai_provider.transcribe_audio", new=AsyncMock(
                 side_effect=RuntimeError("OpenAI no credits remaining")
             )), \
             patch.object(santa, "record_generation_error"), \
             patch.object(santa, "add_talk_message") as add_message:
            response = await miniapp_api.chat(object())

        data = json.loads(response.text)
        self.assertEqual(response.status, 502)
        self.assertFalse(data["ok"])
        self.assertIn("баланс", data["error"])
        add_message.assert_not_called()

    async def test_failed_text_reply_does_not_store_half_a_chat_turn(self):
        payload = {"text": "Привет, Дедушка!"}
        with patch("miniapp_api._payload", new=AsyncMock(return_value=payload)), \
             patch("miniapp_api._user", new=AsyncMock(return_value={"id": 123})), \
             patch.object(santa, "talk_count_today", return_value=0), \
             patch.object(santa, "active_users", set()), \
             patch.object(santa, "generate_santa_talk_reply", new=AsyncMock(
                 side_effect=RuntimeError("test provider failure")
             )), \
             patch.object(santa, "add_talk_message") as add_message:
            response = await miniapp_api.chat(object())

        data = json.loads(response.text)
        self.assertEqual(response.status, 502)
        self.assertFalse(data["ok"])
        add_message.assert_not_called()

    async def test_successful_text_chat_persists_both_messages(self):
        payload = {"text": "Привет!"}
        with patch("miniapp_api._payload", new=AsyncMock(return_value=payload)), \
             patch("miniapp_api._user", new=AsyncMock(return_value={"id": 123})), \
             patch.object(santa, "talk_count_today", return_value=0), \
             patch.object(santa, "active_users", set()), \
             patch.object(santa, "generate_santa_talk_reply", new=AsyncMock(
                 return_value=("Хо-хо-хо! Рад тебя слышать!", "test-model")
             )), \
             patch.object(santa, "add_talk_message") as add_message, \
             patch.object(santa, "get_talk_history", return_value=[]), \
             patch("miniapp_api.ai_provider.has_ai", return_value=False):
            response = await miniapp_api.chat(object())

        data = json.loads(response.text)
        self.assertEqual(response.status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["reply"], "Хо-хо-хо! Рад тебя слышать!")
        self.assertEqual(add_message.call_count, 2)


class MiniAppFrontendRegressionTests(unittest.TestCase):
    def test_failed_voice_bubble_is_removed_and_no_fake_media_fallback_remains(self):
        html = (Path(__file__).resolve().parents[1] / "webapp" / "index.html").read_text(encoding="utf-8")
        self.assertIn("if(userBubble)userBubble.remove();", html)
        self.assertIn("localRecognitionDone", html)
        self.assertNotIn("createOfflineGreetingVideo", html)
        self.assertNotIn("резервную открытку без AI", html)


if __name__ == "__main__":
    unittest.main()
