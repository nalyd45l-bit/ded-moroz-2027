import asyncio
import io
import unittest
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import ai_provider


class AIDiagnosticFixtureTests(unittest.TestCase):
    def test_silent_wav_fixture_is_valid_pcm_audio(self):
        payload = ai_provider._diagnostic_silent_wav()
        with wave.open(io.BytesIO(payload), "rb") as audio:
            self.assertEqual(audio.getnchannels(), 1)
            self.assertEqual(audio.getsampwidth(), 2)
            self.assertEqual(audio.getframerate(), 16000)
            self.assertEqual(audio.getnframes(), 16000)

    def test_video_fixture_is_a_valid_vertical_png(self):
        payload = ai_provider._diagnostic_video_image()
        self.assertTrue(payload.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(payload[12:16], b"IHDR")
        width = int.from_bytes(payload[16:20], "big")
        height = int.from_bytes(payload[20:24], "big")
        self.assertEqual((width, height), (576, 1024))


class AIDiagnosticIndependenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_openai_transcription_is_checked_even_if_tts_fails(self):
        fake_client = SimpleNamespace(
            audio=SimpleNamespace(
                transcriptions=SimpleNamespace(
                    create=lambda **kwargs: SimpleNamespace(text="")
                )
            )
        )
        with patch.object(ai_provider, "OPENAI_API_KEY", "test-key"), \
             patch.object(ai_provider, "GEMINI_API_KEY", ""), \
             patch.object(ai_provider, "_generate_text_sync", side_effect=RuntimeError("text failed")), \
             patch.object(ai_provider, "_generate_image_sync", side_effect=RuntimeError("image failed")), \
             patch.object(ai_provider, "_generate_openai_voice_mp3", new=AsyncMock(
                 side_effect=RuntimeError("tts failed")
             )), \
             patch.object(ai_provider, "_client", return_value=fake_client):
            report = await ai_provider.diagnose_ai_providers()

        self.assertFalse(report["OpenAI"]["voice"]["ok"])
        self.assertFalse(report["OpenAI"]["image"]["ok"])
        self.assertTrue(report["OpenAI"]["transcription"]["ok"])
        self.assertIn("нет речи", report["OpenAI"]["transcription"]["detail"])

    async def test_gemini_video_and_audio_input_are_checked_even_if_image_fails(self):
        with patch.object(ai_provider, "OPENAI_API_KEY", ""), \
             patch.object(ai_provider, "GEMINI_API_KEY", "test-key"), \
             patch.object(ai_provider, "_generate_gemini_text_sync", side_effect=RuntimeError("text failed")), \
             patch.object(ai_provider, "_generate_gemini_image_sync", side_effect=RuntimeError("image failed")), \
             patch.object(ai_provider, "_generate_gemini_video_sync", return_value=b"video-bytes") as video, \
             patch.object(ai_provider, "_generate_gemini_voice_sync", side_effect=RuntimeError("tts failed")), \
             patch.object(ai_provider, "_gemini_interaction", return_value={"output_text": "речи нет"}):
            report = await ai_provider.diagnose_ai_providers()

        self.assertFalse(report["Gemini"]["image"]["ok"])
        self.assertFalse(report["Gemini"]["voice"]["ok"])
        self.assertTrue(report["Gemini"]["video"]["ok"])
        self.assertTrue(report["Gemini"]["transcription"]["ok"])
        self.assertTrue(video.called)


if __name__ == "__main__":
    unittest.main()
