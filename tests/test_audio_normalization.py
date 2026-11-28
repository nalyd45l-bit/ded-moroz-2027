import math
import struct
import subprocess
import unittest
import wave
import io

import imageio_ffmpeg

from ai_provider import _normalize_audio_for_openai


class TelegramOggNormalizationTests(unittest.TestCase):
    def make_wav(self):
        sample_rate = 24000
        frames = bytearray()
        for index in range(int(sample_rate * 0.35)):
            sample = int(9000 * math.sin(2 * math.pi * 440 * index / sample_rate))
            frames.extend(struct.pack("<h", sample))
        output = io.BytesIO()
        with wave.open(output, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(sample_rate)
            wav.writeframes(bytes(frames))
        return output.getvalue()

    def test_telegram_ogg_is_converted_to_openai_supported_wav(self):
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        source_wav = self.make_wav()
        ogg_bytes = None
        for codec in ("libopus", "libvorbis"):
            result = subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-loglevel", "error",
                    "-i", "pipe:0", "-c:a", codec, "-f", "ogg", "pipe:1",
                ],
                input=source_wav,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=20,
                check=False,
            )
            if result.returncode == 0 and result.stdout.startswith(b"OggS"):
                ogg_bytes = result.stdout
                break
        if not ogg_bytes:
            self.skipTest("Bundled FFmpeg has no OGG audio encoder for the smoke fixture")
        normalized, filename, content_type = _normalize_audio_for_openai(
            ogg_bytes, "telegram-voice.ogg", "audio/ogg"
        )
        self.assertTrue(normalized.startswith(b"RIFF"))
        self.assertEqual(filename, "telegram-voice.wav")
        self.assertEqual(content_type, "audio/wav")


if __name__ == "__main__":
    unittest.main()
