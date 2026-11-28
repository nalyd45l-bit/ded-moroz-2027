"""Automatic AI provider adapter for Ded Moroz 2027.

OpenAI and Google Gemini are selected server-side with automatic failover.
Without either API key, the bot can use its safe local text templates.
"""
import asyncio
import base64
import json
import logging
import os
import io
import wave
import urllib.error
import urllib.request
from urllib.parse import quote, urlparse
import subprocess
import time
from typing import Optional

OPENAI_API_KEY = (
    os.getenv("OPENAI_API_KEY", "").strip()
    or os.getenv("CHATGPT_API_KEY", "").strip()
)
GEMINI_API_KEY = (
    os.getenv("GEMINI_API_KEY", "").strip()
    or os.getenv("GOOGLE_API_KEY", "").strip()
    or os.getenv("GOOGLE_GEMINI_API_KEY", "").strip()
    or os.getenv("GOOGLE_AI_STUDIO_API_KEY", "").strip()
    or os.getenv("GEMINI_API_TOKEN", "").strip()
)
OPENAI_TEXT_MODEL = os.getenv("OPENAI_TEXT_MODEL", "gpt-6.2-astra").strip()
OPENAI_IMAGE_MODEL = os.getenv("OPENAI_IMAGE_MODEL", "gpt-image-2.6-sunburst").strip()
OPENAI_REALTIME_MODEL = os.getenv("OPENAI_REALTIME_MODEL", "gpt-realtime-2.1-mini").strip()

GEMINI_TEXT_MODEL = os.getenv("GEMINI_TEXT_MODEL", "gemini-3.8-flash").strip()
GEMINI_IMAGE_MODEL = os.getenv("GEMINI_IMAGE_MODEL", "gemini-3-pro-image").strip()
GEMINI_VIDEO_MODEL = os.getenv("GEMINI_VIDEO_MODEL", "gemini-omni-1.2-flash").strip()
GEMINI_TTS_MODEL = os.getenv("GEMINI_TTS_MODEL", "gemini-3.8-flash-tts").strip()
GEMINI_TTS_FALLBACK_MODEL = os.getenv(
    "GEMINI_TTS_FALLBACK_MODEL", "gemini-3.8-flash-lite-tts"
).strip()
GEMINI_AUDIO_MODEL = os.getenv("GEMINI_AUDIO_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"

_TEXT_CLIENT = None
_IMAGE_CLIENT = None


def has_openai() -> bool:
    """Whether an OpenAI API key is configured."""
    return bool(OPENAI_API_KEY)


def has_gemini() -> bool:
    """Whether a Gemini API key is configured."""
    return bool(GEMINI_API_KEY)


def has_ai() -> bool:
    """True when at least one server-side AI API key is configured."""
    return has_openai() or has_gemini()

def configured_provider_names() -> list[str]:
    """Return configured provider labels only; never return API key values."""
    providers = []
    if has_openai():
        providers.append("OpenAI API")
    if has_gemini():
        providers.append("Google Gemini API")
    return providers


def _gemini_post(path: str, payload: dict, timeout: int = 100) -> dict:
    if not GEMINI_API_KEY:
        raise RuntimeError("No Google AI API key is configured")
    url = "https://generativelanguage.googleapis.com/v1beta/" + path.lstrip("/")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": GEMINI_API_KEY,
            "Api-Revision": "2026-05-20",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            details = json.loads(raw.decode("utf-8", errors="replace"))
            detail = details.get("error", {}).get("message") or str(details)
        except Exception:
            detail = raw.decode("utf-8", errors="replace")
        raise RuntimeError(f"Google AI API HTTP {exc.code}: {detail[:300]}") from exc
    except Exception as exc:
        raise RuntimeError(f"Google AI connection failed: {str(exc)[:250]}") from exc
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise RuntimeError("Google AI returned an unreadable response") from exc


def _gemini_interaction(payload: dict, timeout: int = 120) -> dict:
    return _gemini_post("interactions", payload, timeout=timeout)


def _interaction_text(response: dict) -> str:
    direct = response.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    chunks = []
    for step in response.get("steps", []) or []:
        if step.get("type") != "model_output":
            continue
        for item in step.get("content", []) or []:
            if item.get("type") == "text" and item.get("text"):
                chunks.append(item["text"])
    return "\n".join(chunks).strip()


def _interaction_media(response: dict, media_type: str) -> bytes:
    output = response.get(f"output_{media_type}") or {}
    encoded = output.get("data") if isinstance(output, dict) else None
    uri = output.get("uri") if isinstance(output, dict) else None
    if not encoded:
        for step in response.get("steps", []) or []:
            if step.get("type") != "model_output":
                continue
            for item in step.get("content", []) or []:
                if item.get("type") == media_type:
                    encoded = item.get("data") or encoded
                    uri = item.get("uri") or uri
    if encoded:
        try:
            if isinstance(encoded, str) and encoded.startswith("data:") and "," in encoded:
                encoded = encoded.split(",", 1)[1]
            return base64.b64decode(encoded)
        except Exception as exc:
            raise RuntimeError(f"Google AI returned invalid {media_type} data") from exc
    if uri:
        parsed = urlparse(uri)
        if parsed.scheme != "https" or parsed.hostname != "generativelanguage.googleapis.com":
            raise RuntimeError(f"Google AI returned an unexpected {media_type} download URL")
        request = urllib.request.Request(uri, headers={"x-goog-api-key": GEMINI_API_KEY})
        with urllib.request.urlopen(request, timeout=240) as download:
            return download.read()
    raise RuntimeError(f"Google AI returned no {media_type} data")


def _generate_gemini_text_sync(
    prompt: str,
    instructions: str,
) -> str:
    response = _gemini_post(
        f"models/{GEMINI_TEXT_MODEL}:generateContent",
        {
            "systemInstruction": {"parts": [{"text": instructions[:8000]}]},
            "contents": [{"role": "user", "parts": [{"text": prompt[:12000]}]}],
            "generationConfig": {"maxOutputTokens": 700},
        },
        timeout=180,
    )
    candidates = response.get("candidates") or []
    parts = (candidates[0].get("content") or {}).get("parts") or [] if candidates else []
    result = "\n".join(
        part.get("text", "") for part in parts if isinstance(part, dict) and part.get("text")
    ).strip()
    if not result:
        raise RuntimeError("Google AI returned an empty text response")
    return result


def _generate_gemini_image_sync(
    prompt: str,
    reference_image: Optional[bytes] = None,
) -> bytes:
    inputs = [{"type": "text", "text": prompt[:12000]}]
    if reference_image:
        inputs.append({
            "type": "image",
            "data": base64.b64encode(reference_image).decode("ascii"),
            "mime_type": "image/jpeg",
        })

    errors = []
    candidates = list(dict.fromkeys(
        model for model in (GEMINI_IMAGE_MODEL, "gemini-3.1-flash-image", "gemini-nano-banana-2.1")
        if model
    ))
    for model in candidates:
        try:
            response = _gemini_interaction({
                "model": model,
                "input": inputs,
            }, timeout=180)
            image = _interaction_media(response, "image")
            if not image:
                raise RuntimeError("Google AI returned an empty image")
            return image
        except Exception as exc:
            detail = str(exc)[:180]
            errors.append(f"{model}: {detail}")
            lowered = detail.lower()
            if any(term in lowered for term in (
                "429", "quota", "rate limit", "billing", "resource_exhausted",
                "payment required", "no credits",
            )):
                raise RuntimeError(f"Google image billing/quota error: {detail}") from exc
            logging.warning(
                "Google image model %s failed; trying compatible fallback: %s",
                model, detail,
            )
    raise RuntimeError("All Google image models failed: " + "; ".join(errors))



def _get_gemini_interaction(interaction_id: str, timeout: int = 300) -> dict:
    safe_id = quote(interaction_id, safe="")
    request = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/interactions/{safe_id}",
        headers={"x-goog-api-key": GEMINI_API_KEY},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _generate_gemini_video_sync(
    prompt: str,
    image_data: bytes,
    duration: str = "6s",
    resolution: str = "720p",
    aspect_ratio: str = "9:16",
) -> bytes:
    if not GEMINI_API_KEY:
        raise RuntimeError("Gemini API key is not configured")
    if image_data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime_type = "image/png"
    elif image_data.startswith(b"\xff\xd8"):
        mime_type = "image/jpeg"
    else:
        raise RuntimeError("Gemini video input image must be PNG or JPEG")
    image_b64 = base64.b64encode(image_data).decode("ascii")
    errors = []
    models = [GEMINI_VIDEO_MODEL, "gemini-omni-1.1-flash"]
    for model in dict.fromkeys(name for name in models if name):
        try:
            response = _gemini_interaction({
                "model": model,
                "input": [
                    {"type": "image", "data": image_b64, "mime_type": mime_type},
                    {"type": "text", "text": prompt[:5000]},
                ],
                "response_format": {
                    "type": "video",
                    "duration": duration,
                    "resolution": resolution,
                    "aspect_ratio": aspect_ratio,
                },
                "generation_config": {
                    "video_config": {"task": "image_to_video"},
                },
                "background": False,
                "store": True,
                "stream": False,
            }, timeout=300)
            status = str(response.get("status", "")).lower()
            interaction_id = response.get("id")
            deadline = time.monotonic() + 300
            while status in {"in_progress", "queued", "running"} and interaction_id:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Gemini video generation timed out")
                time.sleep(5)
                response = _get_gemini_interaction(str(interaction_id), timeout=45)
                status = str(response.get("status", "")).lower()
            if status == "failed":
                failure = response.get("error") or response.get("errors") or "unknown generation error"
                raise RuntimeError(str(failure)[:220])
            video_data = _interaction_media(response, "video")
            if not video_data:
                raise RuntimeError("Gemini returned an empty video")
            return video_data
        except Exception as exc:
            errors.append(f"{model}: {str(exc)[:180]}")
            logging.warning("Gemini video model %s failed: %s", model, str(exc)[:220])
    raise RuntimeError("; ".join(errors) or "Gemini video generation failed")


async def generate_video_from_image(
    prompt: str,
    image_data: bytes,
    duration: str = "6s",
    resolution: str = "720p",
    aspect_ratio: str = "9:16",
) -> bytes:
    """Generate a real moving clip with Gemini Omni Flash image-to-video."""
    return await asyncio.to_thread(
        _generate_gemini_video_sync,
        prompt,
        image_data,
        duration,
        resolution,
        aspect_ratio,
    )


def _wav_to_mp3(wav_bytes: bytes) -> bytes:
    import lameenc
    with wave.open(io.BytesIO(wav_bytes), "rb") as source:
        channels = source.getnchannels()
        sample_width = source.getsampwidth()
        sample_rate = source.getframerate()
        pcm = source.readframes(source.getnframes())
    if sample_width != 2 or channels not in (1, 2):
        raise RuntimeError("Google TTS returned an unsupported WAV format")
    encoder = lameenc.Encoder()
    encoder.set_bit_rate(96)
    encoder.set_in_sample_rate(sample_rate)
    encoder.set_channels(channels)
    encoder.set_quality(5)
    return encoder.encode(pcm) + encoder.flush()


_GEMINI_VOICES = {
    "Zephyr", "Puck", "Charon", "Kore", "Fenrir", "Leda", "Orus", "Aoede",
    "Callirrhoe", "Autonoe", "Enceladus", "Iapetus", "Umbriel", "Algieba",
    "Despina", "Erinome", "Algenib", "Rasalgethi", "Laomedeia", "Achernar",
    "Alnilam", "Schedar", "Gacrux", "Pulcherrima", "Achird",
    "Zubenelgenubi", "Vindemiatrix", "Sadachbia", "Sadaltager", "Sulafat",
}


def _generate_gemini_voice_sync(
    text: str,
    voice: str,
    instructions: str,
) -> bytes:
    # bot.py maps the character catalogue to OpenAI TTS voice IDs. Restore
    # their Gemini equivalents so the selected character remains recognisable
    # when Google is used as the primary or fallback speech provider.
    gemini_voice_aliases = {
        "cedar": "Charon", "echo": "Algenib", "sage": "Gacrux",
        "ash": "Fenrir", "verse": "Puck", "coral": "Aoede",
        "shimmer": "Leda", "marin": "Zephyr", "ballad": "Sadachbia",
    }
    selected_voice = voice if voice in _GEMINI_VOICES else gemini_voice_aliases.get(voice, "Charon")
    errors = []
    models = [GEMINI_TTS_MODEL, GEMINI_TTS_FALLBACK_MODEL]
    for model in dict.fromkeys(name for name in models if name):
        try:
            response = _gemini_interaction({
                "model": model,
                "input": [{
                    "type": "user_input",
                    "content": [{
                        "type": "text",
                        "text": (text or "")[:1800],
                        "annotations": [{
                            "type": "speech_metadata",
                            "style": (instructions or "Warm, clear, festive Russian storyteller voice.")[:700],
                        }],
                    }],
                }],
                "response_format": {
                    "type": "audio",
                    "mime_type": "audio/wav",
                    "sample_rate": 24000,
                },
                "generation_config": {
                    "speech_config": [{"voice": selected_voice}],
                },
            }, timeout=120)
            audio = _interaction_media(response, "audio")
            if audio.startswith(b"RIFF"):
                return _wav_to_mp3(audio)
            if audio.startswith(b"ID3") or (len(audio) > 2 and audio[0] == 0xFF and (audio[1] & 0xE0) == 0xE0):
                return audio
            raise RuntimeError("Google TTS returned an unknown audio format")
        except Exception as exc:
            errors.append(f"{model}: {str(exc)[:180]}")
            logging.warning("Google TTS model %s failed: %s", model, str(exc)[:200])
    raise RuntimeError("; ".join(errors) or "Google TTS is unavailable")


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
    errors = []
    if OPENAI_API_KEY:
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(_generate_text_sync, prompt, instructions, safety_identifier),
                timeout=80,
            )
            return result, OPENAI_TEXT_MODEL
        except Exception as exc:
            errors.append(f"OpenAI: {str(exc)[:180]}")
            logging.warning("Primary text generator failed; trying backup: %s", str(exc)[:220])
    if GEMINI_API_KEY:
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(_generate_gemini_text_sync, prompt, instructions),
                timeout=95,
            )
            return result, GEMINI_TEXT_MODEL
        except Exception as exc:
            errors.append(f"Google: {str(exc)[:180]}")
            logging.warning("Backup text generator failed: %s", str(exc)[:220])
    raise RuntimeError("All configured text generators failed: " + "; ".join(errors or ["no API key"]))


def _generate_image_sync(
    prompt: str,
    reference_image: Optional[bytes] = None,
    safety_identifier: Optional[str] = None,
) -> bytes:
    """Generate an image using the configured GPT Image model with safe model fallback.

    Images API safety_identifier is intentionally omitted for compatibility with
    the minimum supported SDK; the identifier is not required by the endpoint.
    """
    client = _client()
    errors = []
    candidates = list(dict.fromkeys(
        model for model in (OPENAI_IMAGE_MODEL, "gpt-image-2.5-flare", "gpt-image-2.6-flare")
        if model
    ))
    result = None
    for model in candidates:
        try:
            if reference_image:
                result = client.images.edit(
                    model=model,
                    image=("reference.jpg", reference_image, "image/jpeg"),
                    prompt=prompt[:12000],
                    size="1024x1536",
                    quality="high",
                    output_format="png",
                )
            else:
                result = client.images.generate(
                    model=model,
                    prompt=prompt[:12000],
                    size="1024x1536",
                    quality="high",
                    output_format="png",
                )
            break
        except Exception as exc:
            errors.append(f"{model}: {str(exc)[:160]}")
            message = str(exc).lower()
            if any(term in message for term in (
                "insufficient_quota", "no credits remaining", "billing",
                "rate_limit_exceeded",
            )):
                raise RuntimeError(f"OpenAI image billing/quota error: {str(exc)[:220]}") from exc
            logging.warning(
                "OpenAI image model %s failed; trying compatible fallback: %s",
                model, str(exc)[:180],
            )
    if result is None:
        raise RuntimeError("All OpenAI image models failed: " + "; ".join(errors))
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
    errors = []
    if OPENAI_API_KEY:
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(_generate_image_sync, prompt, reference_image, safety_identifier),
                timeout=150,
            )
        except Exception as exc:
            errors.append(f"OpenAI: {str(exc)[:180]}")
            logging.warning("Primary image generator failed; trying backup: %s", str(exc)[:220])
    if GEMINI_API_KEY:
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(_generate_gemini_image_sync, prompt, reference_image),
                timeout=190,
            )
        except Exception as exc:
            errors.append(f"Google: {str(exc)[:180]}")
            logging.warning("Backup image generator failed: %s", str(exc)[:220])
    raise RuntimeError("All configured image generators failed: " + "; ".join(errors or ["no API key"]))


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


async def _generate_openai_voice_mp3(
    text: str,
    voice: str,
    instructions: str,
    safety_identifier: Optional[str],
) -> bytes:
    """Prefer the stable Speech API; fall back to Realtime if it is unavailable."""
    errors = []
    speech_model = os.getenv("OPENAI_SPEECH_FALLBACK_MODEL", "gpt-4o-mini-tts").strip()
    if speech_model:
        def _speech_primary():
            allowed = {
                "alloy", "ash", "ballad", "coral", "echo", "fable",
                "onyx", "nova", "sage", "shimmer", "verse", "marin", "cedar",
            }
            selected_voice = voice if voice in allowed else "marin"
            params = {
                "model": speech_model,
                "voice": selected_voice,
                "input": (text or "")[:4096],
                "response_format": "mp3",
            }
            if instructions:
                params["instructions"] = instructions[:4096]
            request_options = {}
            if safety_identifier:
                request_options["extra_headers"] = {
                    "OpenAI-Safety-Identifier": safety_identifier[:128]
                }
            response = _client().audio.speech.create(**params, **request_options)
            audio_bytes = response.read()
            if not audio_bytes:
                raise RuntimeError("Speech API returned an empty audio file")
            return audio_bytes

        try:
            return await asyncio.wait_for(asyncio.to_thread(_speech_primary), timeout=90)
        except Exception as exc:
            errors.append(f"Speech API {speech_model}: {str(exc)[:150]}")
            logging.warning("OpenAI Speech API failed; trying Realtime: %s", str(exc)[:200])

    realtime_models = [
        OPENAI_REALTIME_MODEL,
        os.getenv("OPENAI_REALTIME_FALLBACK_MODEL", "gpt-realtime-2.1").strip(),
    ]
    for realtime_model in dict.fromkeys(model for model in realtime_models if model):
        try:
            audio_bytes = await _generate_voice_realtime_mp3(
                text, voice, instructions, safety_identifier, model=realtime_model,
            )
            if audio_bytes:
                return audio_bytes
            raise RuntimeError("Realtime API returned an empty audio file")
        except Exception as exc:
            errors.append(f"{realtime_model}: {str(exc)[:150]}")
            logging.warning("OpenAI realtime voice model %s failed: %s", realtime_model, str(exc)[:180])

    raise RuntimeError("; ".join(errors) or "OpenAI voice generation failed")

async def generate_voice_mp3(
    text: str,
    voice: str = "marin",
    instructions: str = "",
    safety_identifier: Optional[str] = None,
) -> bytes:
    """Generate speech automatically, falling back between OpenAI and Gemini."""
    errors = []
    if OPENAI_API_KEY:
        try:
            return await _generate_openai_voice_mp3(text, voice, instructions, safety_identifier)
        except Exception as exc:
            errors.append(f"OpenAI: {str(exc)[:180]}")
            logging.warning("Primary voice generator failed; trying backup: %s", str(exc)[:220])
    if GEMINI_API_KEY:
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(_generate_gemini_voice_sync, text, voice, instructions),
                timeout=130,
            )
        except Exception as exc:
            errors.append(f"Google: {str(exc)[:180]}")
            logging.warning("Backup voice generator failed: %s", str(exc)[:220])
    raise RuntimeError("All configured voice generators failed: " + "; ".join(errors or ["no API key"]))


def _normalize_audio_for_openai(
    audio_data: bytes,
    filename: str,
    content_type: str,
) -> tuple[bytes, str, str]:
    """Convert Telegram OGG/Opus voice notes to a broadly supported WAV file."""
    suffix = os.path.splitext(filename or "")[1].lower()
    if suffix not in {".ogg", ".oga", ".opus"} and content_type not in {"audio/ogg", "audio/opus"}:
        return audio_data, filename, content_type
    try:
        import imageio_ffmpeg
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        result = subprocess.run(
            [
                ffmpeg, "-hide_banner", "-loglevel", "error",
                "-i", "pipe:0", "-vn", "-ac", "1", "-ar", "24000",
                "-c:a", "pcm_s16le", "-f", "wav", "pipe:1",
            ],
            input=audio_data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=35,
            check=False,
        )
    except Exception as exc:
        raise RuntimeError(f"Could not convert Telegram OGG voice note: {str(exc)[:160]}") from exc
    if result.returncode != 0 or not result.stdout.startswith(b"RIFF"):
        detail = result.stderr.decode("utf-8", errors="replace")[-240:]
        raise RuntimeError("Could not decode Telegram OGG/Opus voice note: " + detail)
    return result.stdout, "telegram-voice.wav", "audio/wav"


async def transcribe_audio(
    audio_data: bytes,
    filename: str = "voice.ogg",
    content_type: str = "audio/ogg",
) -> tuple[str, str]:
    model = os.getenv("OPENAI_TRANSCRIBE_MODEL", "gpt-transcribe").strip() or "gpt-transcribe"
    if model in {"whisper-1", "gpt-4o-transcribe", "gpt-4o-mini-transcribe", "gpt-4o-transcribe-diarize"}:
        model = "gpt-transcribe"
    if not audio_data:
        raise RuntimeError("Telegram audio message was empty")
    if len(audio_data) > 25 * 1024 * 1024:
        raise RuntimeError("Audio exceeds the 25 MB transcription limit")

    safe_filename = os.path.basename(filename or "voice.ogg")
    if "." not in safe_filename:
        safe_filename += ".ogg"
    safe_content_type = content_type if content_type and content_type.startswith("audio/") else "audio/ogg"
    errors = []
    openai_audio = audio_data
    openai_filename = safe_filename
    openai_content_type = safe_content_type
    if OPENAI_API_KEY:
        try:
            openai_audio, openai_filename, openai_content_type = await asyncio.wait_for(
                asyncio.to_thread(
                    _normalize_audio_for_openai,
                    audio_data,
                    safe_filename,
                    safe_content_type,
                ),
                timeout=40,
            )
        except Exception as exc:
            errors.append(f"Audio conversion: {str(exc)[:140]}")
            logging.warning("Could not normalize Telegram audio for OpenAI: %s", str(exc)[:180])

    if OPENAI_API_KEY and openai_audio:
        def _openai_transcribe():
            result = _client().audio.transcriptions.create(
                model=model,
                file=(openai_filename, openai_audio, openai_content_type),
                languages=["ru"],
                prompt="Русская речь. Новогодняя тематика: Дед Мороз, Снегурочка, резиденция.",
            )
            return (getattr(result, "text", "") or "").strip()
        try:
            transcript = await asyncio.wait_for(asyncio.to_thread(_openai_transcribe), timeout=60)
            if transcript:
                return transcript, model
            raise RuntimeError("OpenAI returned an empty transcript")
        except Exception as exc:
            errors.append(f"OpenAI: {str(exc)[:160]}")
            logging.warning("Primary speech recognition failed; trying backup: %s", str(exc)[:200])

    if GEMINI_API_KEY:
        if len(audio_data) > 14 * 1024 * 1024:
            errors.append("Google inline audio limit: send a shorter recording")
        else:
            def _gemini_transcribe():
                response = _gemini_interaction({
                    "model": GEMINI_AUDIO_MODEL,
                    "input": [
                        {
                            "type": "text",
                            "text": (
                                "Точно распознай всю речь в аудиозаписи. Основной язык — русский. "
                                "Верни только дословную расшифровку сказанного, без пояснений, "
                                "заголовков и перевода. Если слышно несколько фраз, сохрани их порядок."
                            ),
                        },
                        {
                            "type": "audio",
                            "data": base64.b64encode(audio_data).decode("ascii"),
                            "mime_type": safe_content_type,
                        },
                    ],
                }, timeout=90)
                return _interaction_text(response)
            try:
                transcript = await asyncio.wait_for(asyncio.to_thread(_gemini_transcribe), timeout=100)
                if transcript:
                    return transcript, GEMINI_AUDIO_MODEL
                raise RuntimeError("Google AI returned an empty transcript")
            except Exception as exc:
                errors.append(f"Google: {str(exc)[:160]}")
                logging.warning("Backup speech recognition failed: %s", str(exc)[:200])

    raise RuntimeError("All configured speech recognizers failed: " + "; ".join(errors or ["no API key"]))



def _diagnostic_silent_wav() -> bytes:
    """Create a tiny, valid WAV file so STT can be tested independently of TTS."""
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\x00\x00" * 16000)
    return output.getvalue()


def _diagnostic_video_image() -> bytes:
    """Create a vertical 9:16 winter test image without consuming image API quota."""
    import struct
    import zlib

    width, height = 576, 1024
    rows = []
    for y in range(height):
        row = bytearray([0])
        for x in range(width):
            dx = x - width // 2
            dy = y - height // 2
            distance = abs(dx)
            snowflake = (
                (distance <= 3 and abs(dy) < 230)
                or (abs(dy) <= 3 and distance < 230)
                or (abs(distance - abs(dy)) <= 3 and distance < 170 and abs(dy) < 170)
            )
            glow = max(0, 34 - (abs(dx) + abs(dy)) // 20)
            if snowflake:
                row.extend((224, 245, 255))
            else:
                row.extend((5 + glow // 3, 24 + glow, 55 + glow * 2))
        rows.append(bytes(row))

    def png_chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    raw = b"".join(rows)
    return (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + png_chunk(b"IDAT", zlib.compress(raw, 6))
        + png_chunk(b"IEND", b"")
    )


async def diagnose_ai_providers() -> dict:
    """Run independent provider probes; one failed feature never skips another."""
    report = {}

    async def run_probe(label, operation, timeout=120):
        try:
            value = await asyncio.wait_for(operation, timeout=timeout)
            return {"ok": True, "detail": str(value)[:180]}
        except Exception as exc:
            logging.exception("AI diagnostic probe %s failed", label)
            return {"ok": False, "detail": f"{type(exc).__name__}: {str(exc)[:150]}"}

    diagnostic_audio = _diagnostic_silent_wav()
    diagnostic_image = _diagnostic_video_image()

    if OPENAI_API_KEY:
        openai_result = {}
        openai_result["text"] = await run_probe(
            "OpenAI text",
            asyncio.to_thread(
                _generate_text_sync,
                "Ответь одним словом: готово.",
                "Отвечай кратко и только по-русски.",
                None,
            ),
            timeout=90,
        )
        image_result = await run_probe(
            "OpenAI image",
            asyncio.to_thread(
                _generate_image_sync,
                "A simple elegant blue and silver snowflake on a clean white background, no text.",
                None,
                None,
            ),
            timeout=180,
        )
        openai_result["image"] = {
            "ok": image_result["ok"] and image_result["detail"] != "",
            "detail": "Image API вернул изображение." if image_result["ok"] else image_result["detail"],
        }
        openai_result["voice"] = await run_probe(
            "OpenAI TTS",
            _generate_openai_voice_mp3(
                "Проверка голосовой связи. Дед Мороз слышит тебя.",
                "marin",
                "Speak Russian clearly, warmly and naturally.",
                None,
            ),
            timeout=120,
        )

        def _openai_stt():
            result = _client().audio.transcriptions.create(
                model=os.getenv("OPENAI_TRANSCRIBE_MODEL", "gpt-transcribe").strip() or "gpt-transcribe",
                file=("diagnostic-silence.wav", diagnostic_audio, "audio/wav"),
                languages=["ru"],
                prompt="Это техническая проверка доступности распознавания речи.",
            )
            transcript = (getattr(result, "text", "") or "").strip()
            if transcript:
                return "API принял тестовый WAV. Ответ модели: " + transcript[:90]
            return "API принял тестовый WAV; в нём нет речи, поэтому пустая расшифровка ожидаема."

        openai_result["transcription"] = await run_probe(
            "OpenAI transcription",
            asyncio.to_thread(_openai_stt),
            timeout=90,
        )
        report["OpenAI"] = openai_result
    else:
        report["OpenAI"] = {"configured": False}

    if GEMINI_API_KEY:
        gemini_result = {}
        gemini_result["text"] = await run_probe(
            "Gemini text",
            asyncio.to_thread(
                _generate_gemini_text_sync,
                "Ответь одним словом: готово.",
                "Отвечай кратко и только по-русски.",
            ),
            timeout=190,
        )
        gemini_image = await run_probe(
            "Gemini image",
            asyncio.to_thread(
                _generate_gemini_image_sync,
                "A simple elegant blue and silver snowflake on a clean white background, no text.",
                None,
            ),
            timeout=220,
        )
        gemini_result["image"] = {
            "ok": gemini_image["ok"] and gemini_image["detail"] != "",
            "detail": "Image API вернул изображение." if gemini_image["ok"] else gemini_image["detail"],
        }
        gemini_result["video"] = await run_probe(
            "Gemini Omni video",
            asyncio.to_thread(
                _generate_gemini_video_sync,
                "Animate this blue and silver snowflake in a gentle elegant winter scene. "
                "Vertical 9:16, subtle motion, no text.",
                diagnostic_image,
                "5s",
                "360p",
                "9:16",
            ),
            timeout=660,
        )
        gemini_result["voice"] = await run_probe(
            "Gemini TTS",
            asyncio.to_thread(
                _generate_gemini_voice_sync,
                "Проверка голосовой связи. Дед Мороз слышит тебя.",
                "Charon",
                "Speak Russian clearly, warmly and naturally.",
            ),
            timeout=150,
        )

        def _gemini_stt():
            response = _gemini_interaction({
                "model": GEMINI_AUDIO_MODEL,
                "input": [
                    {
                        "type": "text",
                        "text": "Это техническая проверка доступности аудиовхода. Если речи нет, ответь коротко: речи нет.",
                    },
                    {
                        "type": "audio",
                        "data": base64.b64encode(diagnostic_audio).decode("ascii"),
                        "mime_type": "audio/wav",
                    },
                ],
            }, timeout=160)
            answer = _interaction_text(response)
            return (
                "Gemini API принял тестовый WAV; проверка подключения успешна. "
                + (("Ответ модели: " + answer[:80]) if answer else "Речи в тестовом файле нет.")
            )

        gemini_result["transcription"] = await run_probe(
            "Gemini audio input",
            asyncio.to_thread(_gemini_stt),
            timeout=180,
        )
        report["Gemini"] = gemini_result
    else:
        report["Gemini"] = {"configured": False}

    return report

def openai_image_model_name() -> str:
    return OPENAI_IMAGE_MODEL
