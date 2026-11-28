import math
import struct
import unittest
import wave
import io
import zlib

from miniapp_api import _merge_video_audio, _render_video_bytes


def make_png(width=48, height=64):
    rows = []
    for y in range(height):
        row = bytearray([0])
        for x in range(width):
            row.extend((40 + x * 2, 110 + y, 190 + (x + y) % 50))
        rows.append(bytes(row))

    def chunk(kind, data):
        return (
            struct.pack(">I", len(data)) + kind + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    raw = b"".join(rows)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">2I5B", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def make_wav(duration=0.6):
    sample_rate = 24000
    frames = bytearray()
    for index in range(int(sample_rate * duration)):
        sample = int(7000 * math.sin(2 * math.pi * 440 * index / sample_rate))
        frames.extend(struct.pack("<h", sample))
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(bytes(frames))
    return output.getvalue()


class VideoGreetingRenderTests(unittest.TestCase):
    def test_ai_image_and_voice_are_rendered_to_playable_mp4(self):
        video = _render_video_bytes(make_png(), make_wav())
        self.assertGreater(len(video), 1000)
        self.assertIn(b"ftyp", video[:32])
        self.assertLess(len(video), 18 * 1024 * 1024)
        merged = _merge_video_audio(video, make_wav())
        self.assertGreater(len(merged), 1000)
        self.assertIn(b"ftyp", merged[:32])


if __name__ == "__main__":
    unittest.main()
