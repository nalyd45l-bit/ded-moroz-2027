import base64
import json
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import AsyncMock, MagicMock, patch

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


class MiniAppFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_offline_glass_postcard_is_valid_safe_svg(self):
        svg = miniapp_api._offline_glass_postcard(
            'С Новым годом! <script>alert("x")</script> & счастья!',
            "premium",
        )
        root = ET.fromstring(svg)
        self.assertTrue(root.tag.endswith("svg"))
        rendered_text = "".join(root.itertext())
        self.assertIn("<script>", rendered_text)
        self.assertIn("счастья!", rendered_text)
        self.assertNotIn("<script>", svg.decode("utf-8").replace("&lt;script&gt;", ""))

    async def test_postcard_route_returns_offline_card_when_ai_is_disabled(self):
        payload = {
            "greeting": "Пусть 2027 год будет счастливым!",
            "style": "classic",
        }
        with patch("miniapp_api._payload", new=AsyncMock(return_value=payload)), \
             patch("miniapp_api._user", new=AsyncMock(return_value={"id": 123})), \
             patch.object(santa, "media_usage_today", return_value=0), \
             patch.object(santa, "IMAGE_DAILY_LIMIT", 3), \
             patch.object(santa, "IMAGE_FEATURE_ENABLED", False), \
             patch.object(santa, "record_media_generation") as record, \
             patch("miniapp_api._profile", return_value={}):
            response = await miniapp_api.postcard(object())

        data = json.loads(response.text)
        self.assertEqual(response.status, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["fallback"])
        self.assertEqual(data["mimeType"], "image/svg+xml")
        self.assertIn("резервная", data["message"].lower())
        ET.fromstring(base64.b64decode(data["image"]))
        record.assert_called_once_with(123, "image", "offline-glass-postcard")


class MiniAppExceptionHandlingTests(unittest.IsolatedAsyncioTestCase):
    async def test_prediction_provider_exception_returns_actionable_json(self):
        with patch("miniapp_api._payload", new=AsyncMock(return_value={"topic": "мечта"})), \
             patch("miniapp_api._user", new=AsyncMock(return_value={"id": 123})), \
             patch.object(santa, "usage_today", return_value=0), \
             patch.object(santa, "last_generation_at", return_value=0), \
             patch.object(santa, "USER_COOLDOWN_SECONDS", 0), \
             patch.object(santa, "active_users", set()), \
             patch.object(santa, "generate_prediction", new=AsyncMock(side_effect=RuntimeError("test provider failure"))):
            response = await miniapp_api.predict(object())

        data = json.loads(response.text)
        self.assertEqual(response.status, 502)
        self.assertFalse(data["ok"])
        self.assertIn("предсказание", data["error"].lower())

    async def test_chat_provider_exception_returns_actionable_json(self):
        with patch("miniapp_api._payload", new=AsyncMock(return_value={"text": "Привет"})), \
             patch("miniapp_api._user", new=AsyncMock(return_value={"id": 123})), \
             patch.object(santa, "talk_count_today", return_value=0), \
             patch.object(santa, "active_users", set()), \
             patch.object(santa, "add_talk_message"), \
             patch.object(santa, "generate_santa_talk_reply", new=AsyncMock(side_effect=RuntimeError("test provider failure"))):
            response = await miniapp_api.chat(object())

        data = json.loads(response.text)
        self.assertEqual(response.status, 502)
        self.assertFalse(data["ok"])
        self.assertIn("разговор", data["error"].lower())


if __name__ == "__main__":
    unittest.main()
