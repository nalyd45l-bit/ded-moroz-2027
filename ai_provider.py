"""AI provider adapter for Ded Moroz 2027.

OpenAI API is optional: without an API key the bot keeps working with safe local
templates, while AI images and generated audio remain disabled.
"""
import asyncio
import base64
import json
import logging
import os
from typing import Optional

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_TEXT_MODEL = os.getenv("OPENAI_TEXT_MODEL", "gpt-6.2-astra").strip()
OPENAI_IMAGE_MODEL = os.getenv("OPENAI_IMAGE_MODEL", "gpt-image-2.6-flare").strip()
OPENAI_REALTIME_MODEL = os.getenv("OPENAI_REALTIME_MODEL", "gpt-realtime-2.1-mini").strip()

_TEXT_CLIENT = None
_IMAGE_CLIENT = None


def has_openai() -> bool:
    return bool(OPENAI_API_KEY)


def _client():
    global _TEXT_CLIENT
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY is not configured")
    if _TEXT_CLIENT is None:
        from openai import OpenAI
        _TEXT_CLIENT = OpenAI(api_key=OPENAI_API_KEY, timeout=75.0, max_retries=1)
    return _TEXT_CLIENT


def _generate_text_sync(
    prompt: str,
    instructions: str,
    safety_identifier: Optional[str] = None,
) -> str:
    response = _client().responses.create(
        model=OPENAI_TEXT_MODEL,
        instructions=instructions[:8000],
        input=prompt[:12000],
        max_output_tokens=700,
        safety_identifier=safety_identifier,
    )
    text = (getattr(response, "output_text", None) or "").strip()
    if not text:
        raise RuntimeError("OpenAI returned an empty text response")
    moderation = _client().moderations.create(
        model="omni-moderation-latest",
        input=text,
    )
    results = getattr(moderation, "results", None) or []
    if results and getattr(results[0], "flagged", False):
        raise RuntimeError("Generated text did not pass the safety moderation check")
    return text


async def generate_text(
    prompt: str,
    instructions: str,
    safety_identifier: Optional[str] = None,
) -> tuple[str, str]:
    text = await asyncio.wait_for(
        asyncio.to_thread(_generate_text_sync, prompt, instructions, safety_identifier),
        timeout=80,
    )
    return text, OPENAI_TEXT_MODEL


def _generate_image_sync(
    prompt: str,
    reference_image: Optional[bytes] = None,
    safety_identifier: Optional[str] = None,
) -> bytes:
    client = _client()
    if reference_image:
        result = client.images.edit(
            model=OPENAI_IMAGE_MODEL,
            image=("reference.jpg", reference_image, "image/jpeg"),
            prompt=prompt[:12000],
            size="1024x1536",
            quality="medium",
            output_format="png",
            safety_identifier=safety_identifier,
        )
    else:
        result = client.images.generate(
            model=OPENAI_IMAGE_MODEL,
            prompt=prompt[:12000],
            size="1024x1536",
            quality="medium",
            output_format="png",
            safety_identifier=safety_identifier,
        )
    items = getattr(result, "data", None) or []
    encoded = getattr(items[0], "b64_json", None) if items else None
    if not encoded:
        raise RuntimeError("OpenAI image API returned no image bytes")
    return base64.b64decode(encoded)


async def generate_image(
    prompt: str,
    reference_image: Optional[bytes] = None,
    safety_identifier: Optional[str] = None,
) -> bytes:
    return await asyncio.wait_for(
        asyncio.to_thread(_generate_image_sync, prompt, reference_image, safety_identifier),
        timeout=150,
    )


def _pcm_to_mp3(pcm: bytes) -> bytes:
    import lameenc
    encoder = lameenc.Encoder()
    encoder.set_bit_rate(96)
    encoder.set_in_sample_rate(24000)
    encoder.set_channels(1)
    encoder.set_quality(5)
    return encoder.encode(pcm) + encoder.flush()


async def _generate_voice_realtime_mp3(
    text: str,
    voice: str = "marin",
    instructions: str = "",
    safety_identifier: Optional[str] = None,
    model: Optional[str] = None,
) -> bytes:
    """Create a short Russian voice note using the current Realtime audio API."""
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY is not configured")
    import websockets

    allowed = {"alloy", "ash", "ballad", "coral", "echo", "sage", "shimmer", "verse", "marin", "cedar"}
    voice = voice if voice in allowed else "marin"
    selected_model = model or OPENAI_REALTIME_MODEL
    uri = f"wss://api.openai.com/v1/realtime?model={selected_model}"
    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}"}
    if safety_identifier:
        headers["OpenAI-Safety-Identifier"] = safety_identifier[:128]
    audio = bytearray()

    async with websockets.connect(
        uri,
        additional_headers=headers,
        open_timeout=25,
        close_timeout=5,
        max_size=25_000_000,
    ) as ws:
        # Wait until the Realtime session is ready.
        while True:
            event = json.loads(await asyncio.wait_for(ws.recv(), timeout=25))
            if event.get("type") == "error":
                raise RuntimeError(event.get("error", {}).get("message", "Realtime session error"))
            if event.get("type") == "session.created":
                break

        await ws.send(json.dumps({
            "type": "session.update",
            "session": {
                "type": "realtime",
                "model": selected_model,
                "output_modalities": ["audio"],
                "audio": {
                    "output": {
                        "format": {"type": "audio/pcm", "rate": 24000},
                        "voice": voice,
                    }
                },
                "instructions": (
                    "Speak Russian naturally as a warm, kind, theatrical New Year storyteller. "
                    "Clear pronunciation, friendly smile in the voice, moderate pace. "
                    "This is an AI-generated fictional Santa-style character, not a real person. "
                    + (instructions or "")
                )[:3000],
            },
        }))

        while True:
            event = json.loads(await asyncio.wait_for(ws.recv(), timeout=25))
            if event.get("type") == "error":
                raise RuntimeError(event.get("error", {}).get("message", "Realtime configuration error"))
            if event.get("type") == "session.updated":
                break

        await ws.send(json.dumps({
            "type": "conversation.item.create",
            "item": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": text[:1800]}],
            },
        }))
        await ws.send(json.dumps({
            "type": "response.create",
            "response": {"output_modalities": ["audio"]},
        }))

        completed = False
        for _ in range(600):
            event = json.loads(await asyncio.wait_for(ws.recv(), timeout=35))
            kind = event.get("type")
            if kind == "response.output_audio.delta":
                audio.extend(base64.b64decode(event.get("delta", "")))
            elif kind == "error":
                raise RuntimeError(event.get("error", {}).get("message", "Realtime audio error"))
            elif kind == "response.done":
                response = event.get("response", {})
                if response.get("status") != "completed":
                    raise RuntimeError(f"Realtime audio ended with status {response.get('status')}")
                completed = True
                break

        if not completed or not audio:
            raise RuntimeError("Realtime API did not return a complete audio message")

    return await asyncio.to_thread(_pcm_to_mp3, bytes(audio))


async def generate_voice_mp3(
    text: str,
    voice: str = "marin",
    instructions: str = "",
    safety_identifier: Optional[str] = None,
) -> bytes:
    """Generate character audio; fall back to Speech API if Realtime is unavailable."""
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY is not configured")

    realtime_errors = []
    realtime_models = [
        OPENAI_REALTIME_MODEL,
        os.getenv("OPENAI_REALTIME_FALLBACK_MODEL", "gpt-realtime-2.1").strip(),
    ]
    for realtime_model in dict.fromkeys(model for model in realtime_models if model):
        try:
            return await _generate_voice_realtime_mp3(
                text,
                voice,
                instructions,
                safety_identifier,
                model=realtime_model,
            )
        except Exception as exc:
            realtime_errors.append(f"{realtime_model}: {str(exc)[:180]}")
            logging.warning(
                "Realtime voice model %s failed: %s",
                realtime_model,
                str(exc)[:220],
            )

    realtime_error = RuntimeError("; ".join(realtime_errors) or "No Realtime model configured")
    fallback_model = os.getenv(
        "OPENAI_SPEECH_FALLBACK_MODEL", "gpt-4o-mini-tts"
    ).strip()
    if not fallback_model:
        raise realtime_error

        def _speech_fallback():
            allowed = {
                "alloy", "ash", "ballad", "coral", "echo", "fable",
                "onyx", "nova", "sage", "shimmer", "verse", "marin", "cedar",
            }
            selected_voice = voice if voice in allowed else "marin"
            params = {
                "model": fallback_model,
                "voice": selected_voice,
                "input": (text or "")[:4096],
                "response_format": "mp3",
            }
            if instructions:
                params["instructions"] = instructions[:4096]
            if safety_identifier:
                params["extra_headers"] = {
                    "OpenAI-Safety-Identifier": safety_identifier[:128]
                }
            response = _client().audio.speech.create(**params)
            audio_bytes = response.read()
            if not audio_bytes:
                raise RuntimeError("Speech API returned an empty audio file")
            return audio_bytes

        try:
            audio_bytes = await asyncio.wait_for(
                asyncio.to_thread(_speech_fallback),
                timeout=80,
            )
            logging.warning(
                "Realtime TTS failed; Speech API fallback %s succeeded: %s",
                fallback_model,
                str(realtime_error)[:250],
            )
            return audio_bytes
        except Exception as fallback_error:
            raise RuntimeError(
                "Realtime voice generation failed: "
                + str(realtime_error)[:180]
                + "; Speech API fallback failed: "
                + str(fallback_error)[:180]
            ) from fallback_error


async def transcribe_audio(
    audio_data: bytes,
    filename: str = "voice.ogg",
    content_type: str = "audio/ogg",
) -> tuple[str, str]:
    model = os.getenv("OPENAI_TRANSCRIBE_MODEL", "gpt-transcribe").strip() or "gpt-transcribe"
    if model in {"whisper-1", "gpt-4o-transcribe", "gpt-4o-mini-transcribe", "gpt-4o-transcribe-diarize"}:
        # Migrate old Railway variables automatically before the February 2027 shutdown.
        model = "gpt-transcribe"
    if not audio_data:
        raise RuntimeError("Telegram audio message was empty")
    if len(audio_data) > 25 * 1024 * 1024:
        raise RuntimeError("Audio exceeds the 25 MB transcription limit")

    # Preserve the real extension and MIME type: Telegram voice notes are OGG,
    # while forwarded audio messages may be MP3, M4A, WAV, FLAC or WEBM.
    safe_filename = os.path.basename(filename or "voice.ogg")
    if "." not in safe_filename:
        safe_filename += ".ogg"
    safe_content_type = content_type if content_type and content_type.startswith("audio/") else "audio/ogg"

    def _sync():
        result = _client().audio.transcriptions.create(
            model=model,
            file=(safe_filename, audio_data, safe_content_type),
            languages=["ru"],
            prompt="Русская речь. Новогодняя тематика: Дед Мороз, Снегурочка, резиденция.",
        )
        return (getattr(result, "text", "") or "").strip()
    text = await asyncio.wait_for(asyncio.to_thread(_sync), timeout=55)
    if not text:
        raise RuntimeError("OpenAI returned an empty transcript")
    return text, model


def openai_image_model_name() -> str:
    return OPENAI_IMAGE_MODEL
