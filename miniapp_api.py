"""Authenticated Telegram Mini App API and static web host."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import subprocess
import tempfile
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl
from textwrap import wrap as wrap_text
from xml.sax.saxutils import escape as xml_escape

from aiohttp import web

import ai_provider
import bot as santa
import enhancements

WEBAPP_DIR = Path(__file__).resolve().parent / "webapp"
MAX_INIT_AGE_SECONDS = 24 * 60 * 60
MAX_AUDIO_BYTES = 20 * 1024 * 1024
MAX_IMAGE_PROMPT = 300
MAX_VIDEO_PROMPT = 220
_RATE_LIMITS: dict[int, deque] = defaultdict(deque)
_RATE_LIMIT = 30
_RATE_WINDOW_SECONDS = 60


def validate_telegram_init_data(init_data: str, bot_token: str, now: int | None = None) -> dict:
    """Verify Telegram Web App initData using the bot-token HMAC scheme."""
    if not init_data or not bot_token:
        raise ValueError("Открой приложение через Telegram.")
    pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=False))
    received_hash = pairs.pop("hash", "")
    if not received_hash or len(received_hash) != 64:
        raise ValueError("Не удалось подтвердить сессию Telegram.")
    check_string = "\n".join(f"{key}={value}" for key, value in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_hash, received_hash):
        raise ValueError("Проверка безопасности Telegram не пройдена.")
    try:
        auth_date = int(pairs.get("auth_date", "0"))
        user = json.loads(pairs["user"])
        user_id = int(user["id"])
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("Данные сессии Telegram неполные.") from exc
    current = int(now if now is not None else time.time())
    if auth_date <= 0 or auth_date > current + 60 or current - auth_date > MAX_INIT_AGE_SECONDS:
        raise ValueError("Срок действия сессии истёк. Закрой и заново открой приложение.")
    return {
        "id": user_id,
        "first_name": str(user.get("first_name", ""))[:80],
        "username": str(user.get("username", ""))[:64],
        "language_code": str(user.get("language_code", "ru"))[:12],
    }


def _rate_limit(user_id: int) -> None:
    now = time.monotonic()
    hits = _RATE_LIMITS[user_id]
    while hits and now - hits[0] > _RATE_WINDOW_SECONDS:
        hits.popleft()
    if len(hits) >= _RATE_LIMIT:
        raise web.HTTPTooManyRequests(text="Слишком много запросов. Подожди минуту.")
    hits.append(now)


async def _payload(request: web.Request) -> dict:
    try:
        data = await request.json()
    except Exception as exc:
        raise web.HTTPBadRequest(text="Ожидался JSON-запрос.") from exc
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(text="Неверный формат запроса.")
    return data


async def _user(request: web.Request, data: dict) -> dict:
    init_data = str(data.get("initData") or "")
    user = validate_telegram_init_data(init_data, santa.BOT_TOKEN)
    _rate_limit(user["id"])
    if santa.db is None:
        raise web.HTTPServiceUnavailable(text="База данных ещё запускается.")
    santa.register_user(user["id"], user["first_name"])
    return user


def _friendly_ai_error(exc: Exception, feature: str = "AI") -> str:
    """Turn provider quota/model errors into concise, actionable user messages."""
    raw = str(exc)
    lowered = raw.lower()
    if any(term in lowered for term in (
        "insufficient_quota", "no credits remaining", "billing",
        "exceeded your current quota",
    )):
        return (
            f"{feature}: у основного AI-сервиса закончился API-баланс. "
            "Попробуй позже или сообщи администратору резиденции."
        )
    if "429" in lowered or "rate limit" in lowered or "quota" in lowered:
        return (
            f"{feature}: у AI-сервиса закончился лимит запросов. "
            "Попробуй позже или сообщи администратору."
        )
    if "api key" in lowered or "unauthorized" in lowered or "401" in lowered:
        return f"{feature}: не удалось авторизовать AI-сервис. Администратору нужно проверить API-ключ."
    if "model" in lowered and ("not found" in lowered or "not supported" in lowered or "does not exist" in lowered):
        return f"{feature}: выбранная AI-модель недоступна для этого API-ключа."
    return f"{feature}: сейчас не удалось выполнить запрос. Попробуй ещё раз немного позже."


def _json_error(message: str, status: int = 400) -> web.Response:
    return web.json_response({"ok": False, "error": message}, status=status)


def _voice_details(user_id: int):
    voice_name = santa.get_user_voice(user_id)
    return voice_name, santa.VOICE_CATALOG.get(voice_name, santa.VOICE_CATALOG["Charon"])


async def _make_voice(user_id: int, text: str) -> str | None:
    if not ai_provider.has_ai():
        return None
    voice_name, details = _voice_details(user_id)
    audio = await santa.generate_voice_mp3(
        text[:1800],
        details["style"],
        voice_name,
        safety_identifier=santa.user_safety_identifier(user_id),
    )
    santa.record_media_generation(user_id, "voice", santa.TTS_MODEL)
    return base64.b64encode(audio).decode("ascii")


def _daily_state(user_id: int) -> dict:
    row = santa.db.execute(
        "SELECT enabled, voice_enabled FROM daily_subscriptions WHERE user_id=?",
        (user_id,),
    ).fetchone()
    return {
        "enabled": bool(row["enabled"]) if row else False,
        "voice_enabled": bool(row["voice_enabled"]) if row else False,
    }


def _profile(user_id: int) -> dict:
    prediction_count = santa.db.execute(
        "SELECT COUNT(*) AS n FROM prediction_history WHERE user_id=?",
        (user_id,),
    ).fetchone()["n"]
    return {
        "predictions": int(prediction_count),
        "predictions_today": santa.usage_today(user_id),
        "predictions_limit": santa.DAILY_FREE_LIMIT,
        "images_today": santa.media_usage_today(user_id, "image"),
        "images_limit": santa.IMAGE_DAILY_LIMIT,
        "voice_today": santa.media_usage_today(user_id, "voice"),
        "talk_today": santa.talk_count_today(user_id),
        "talk_limit": santa.TALK_DAILY_LIMIT,
        "referrals": santa.referral_count(user_id),
    }


async def health(request: web.Request) -> web.Response:
    return web.json_response({
        "ok": True,
        "service": "ded-moroz-miniapp",
        "webapp": WEBAPP_DIR.joinpath("index.html").is_file(),
    })


async def bootstrap(request: web.Request) -> web.Response:
    data = await _payload(request)
    try:
        user = await _user(request, data)
    except ValueError as exc:
        return _json_error(str(exc), 401)
    history = []
    for row in santa.get_prediction_history(user["id"], 6):
        history.append({
            "mode": row["mode"],
            "prediction": row["prediction"],
            "created_at": row["created_at"],
        })
    talk_history = santa.get_talk_history(user["id"], limit=8)
    voice_list = [
        {"id": key, "label": value["label"], "description": value["description"]}
        for key, value in santa.VOICE_CATALOG.items()
    ]
    try:
        ffmpeg_available = bool(__import__("imageio_ffmpeg").get_ffmpeg_exe())
    except Exception:
        ffmpeg_available = False
    contest_open = enhancements._contest_is_open(santa.db)
    return web.json_response({
        "ok": True,
        "user": {"first_name": user["first_name"]},
        "providers": {
            "openai": ai_provider.has_openai(),
            "gemini": ai_provider.has_gemini(),
            "text": ai_provider.has_ai(),
            "images": bool(santa.IMAGE_FEATURE_ENABLED and ai_provider.has_ai()),
            "voice": ai_provider.has_ai(),
            "video": bool(santa.IMAGE_FEATURE_ENABLED and ai_provider.has_ai() and ffmpeg_available),
        },
        "profile": _profile(user["id"]),
        "daily": _daily_state(user["id"]),
        "voice": santa.get_user_voice(user["id"]),
        "voices": voice_list,
        "letter_sent": santa.has_santa_letter(user["id"]),
        "history": history,
        "talk_history": talk_history,
        "parents": {
            "contest_open": contest_open,
            "rules_url": enhancements.CONTEST_RULES_URL,
            "organizer": enhancements.CONTEST_ORGANIZER,
            "delivery_area": enhancements.CONTEST_DELIVERY_AREA,
            "deadline": enhancements.CONTEST_DEADLINE,
        },
    })


async def predict(request: web.Request) -> web.Response:
    data = await _payload(request)
    try:
        user = await _user(request, data)
    except ValueError as exc:
        return _json_error(str(exc), 401)
    user_id = user["id"]
    topic = str(data.get("topic") or "").strip()[:MAX_IMAGE_PROMPT]
    mode_key = "child" if data.get("mode") == "child" else "adult"
    if not topic:
        return _json_error("Напиши тему или желание для предсказания.")
    if santa.usage_today(user_id) >= santa.DAILY_FREE_LIMIT:
        return _json_error("На сегодня предсказания закончились. Загляни завтра!", 429)
    last_time = santa.last_generation_at(user_id)
    remaining = santa.USER_COOLDOWN_SECONDS - (int(time.time()) - last_time)
    if last_time and remaining > 0:
        return _json_error(f"Подожди ещё {remaining} сек. — Дед Мороз готовит волшебство.", 429)
    if user_id in santa.active_users:
        return _json_error("Дед Мороз уже готовит ответ. Подожди немного.", 409)
    santa.active_users.add(user_id)
    try:
        mode = "Для ребёнка" if mode_key == "child" else "Для взрослого"
        result, model = await santa.generate_prediction({"mode": mode, "year": ""}, topic, user_id=user_id)
        santa.record_successful_generation(user_id, model)
        santa.save_last_prediction(user_id, "", mode, result, dream=topic, model=model)
        audio = None
        voice_error = ""
        if ai_provider.has_ai():
            try:
                audio = await _make_voice(user_id, result)
            except Exception as exc:
                logging.exception("Mini App prediction TTS failed for %s", user_id)
                voice_error = "Текст готов, но голос временно недоступен."
                santa.record_generation_error(user_id, exc, santa.TTS_MODEL)
        return web.json_response({
            "ok": True,
            "text": result,
            "model": model,
            "audio": audio,
            "voice_error": voice_error,
            "profile": _profile(user_id),
        })
    except Exception as exc:
        logging.exception("Mini App prediction failed for %s", user_id)
        return _json_error(_friendly_ai_error(exc, "Не получилось создать предсказание"), 502)
    finally:
        santa.active_users.discard(user_id)


async def chat(request: web.Request) -> web.Response:
    data = await _payload(request)
    try:
        user = await _user(request, data)
    except ValueError as exc:
        return _json_error(str(exc), 401)
    user_id = user["id"]
    text_value = str(data.get("text") or "").strip()
    transcript = ""
    if data.get("audio"):
        try:
            audio_data = base64.b64decode(str(data["audio"]), validate=True)
        except Exception:
            return _json_error("Не удалось прочитать аудиозапись.")
        if not audio_data or len(audio_data) > MAX_AUDIO_BYTES:
            return _json_error("Запись пустая или превышает 20 МБ.")
        mime = str(data.get("mimeType") or "audio/webm").split(";")[0][:80]
        ext = {"audio/ogg": ".ogg", "audio/webm": ".webm", "audio/mp4": ".m4a",
               "audio/mpeg": ".mp3", "audio/wav": ".wav"}.get(mime, ".webm")
        try:
            transcript, stt_model = await ai_provider.transcribe_audio(
                audio_data, "miniapp-voice" + ext, mime,
            )
            text_value = transcript
        except Exception as exc:
            logging.exception("Mini App speech transcription failed for %s", user_id)
            santa.record_generation_error(user_id, exc, "speech-to-text")
            return _json_error(
                _friendly_ai_error(exc, "Не удалось распознать голос"),
                502,
            )
    clean_text = santa.redact_sensitive_text(text_value)
    if not clean_text:
        return _json_error("Напиши сообщение или запиши голосовое.")
    if santa.talk_count_today(user_id) >= santa.TALK_DAILY_LIMIT:
        return _json_error("На сегодня лимит разговоров закончился. Продолжим завтра!", 429)
    if user_id in santa.active_users:
        return _json_error("Дед Мороз уже отвечает. Подожди немного.", 409)
    santa.active_users.add(user_id)
    try:
        santa.add_talk_message(user_id, "user", clean_text)
        reply, model = await santa.generate_santa_talk_reply(user_id, clean_text)
        santa.add_talk_message(user_id, "assistant", reply)
        audio = None
        voice_error = ""
        if ai_provider.has_ai():
            try:
                audio = await _make_voice(user_id, reply)
            except Exception as exc:
                logging.exception("Mini App chat TTS failed for %s", user_id)
                voice_error = "Ответ готов, но голос временно недоступен."
                santa.record_generation_error(user_id, exc, santa.TTS_MODEL)
        return web.json_response({
            "ok": True,
            "transcript": transcript or clean_text,
            "reply": reply,
            "model": model,
            "audio": audio,
            "voice_error": voice_error,
            "history": santa.get_talk_history(user_id, limit=8),
        })
    except Exception as exc:
        logging.exception("Mini App chat failed for %s", user_id)
        return _json_error(_friendly_ai_error(exc, "Не получилось продолжить разговор"), 502)
    finally:
        santa.active_users.discard(user_id)


def _offline_glass_postcard(greeting: str, style: str = "classic") -> bytes:
    """Create a polished personalised SVG card when external image APIs are unavailable."""
    palettes = {
        "classic": ("#dceeff", "#fff4e5", "#5c83b5", "#d9b979", "#3f5d80"),
        "premium": ("#d8e2f0", "#f7e9d8", "#344e70", "#c5a56c", "#30445f"),
        "cartoon": ("#d9f4ff", "#fff0f6", "#6d9fc6", "#e7a9c1", "#526f92"),
        "funny": ("#d9f0e5", "#fff0d6", "#477c69", "#e0a75c", "#426c5c"),
    }
    top, bottom, accent, gold, ink = palettes.get(style, palettes["classic"])
    lines = wrap_text(" ".join((greeting or "").split()), width=43, break_long_words=True)[:7]
    if not lines:
        lines = ["С Новым 2027 годом!", "Пусть сбываются мечты!"]
    line_markup = "\n".join(
        f'<text x="512" y="{960 + index * 34}" text-anchor="middle" '
        f'font-family="Georgia,serif" font-size="26" fill="{ink}">'
        f'{xml_escape(line)}</text>'
        for index, line in enumerate(lines)
    )
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" width="1024" height="1365" viewBox="0 0 1024 1365">
<defs>
  <linearGradient id="sky" x1="0" y1="0" x2="1" y2="1">
    <stop offset="0" stop-color="{top}"/><stop offset="1" stop-color="{bottom}"/>
  </linearGradient>
  <radialGradient id="glow"><stop offset="0" stop-color="#fff" stop-opacity=".95"/><stop offset="1" stop-color="#fff" stop-opacity="0"/></radialGradient>
  <linearGradient id="glass" x1="0" y1="0" x2="0.9" y2="1">
    <stop offset="0" stop-color="#fff" stop-opacity=".78"/><stop offset="1" stop-color="#fff" stop-opacity=".25"/>
  </linearGradient>
  <filter id="shadow" x="-30%" y="-30%" width="160%" height="160%">
    <feGaussianBlur stdDeviation="22"/>
  </filter>
</defs>
<rect width="1024" height="1365" fill="url(#sky)"/>
<circle cx="145" cy="170" r="220" fill="url(#glow)" opacity=".8"/>
<circle cx="910" cy="1040" r="260" fill="url(#glow)" opacity=".55"/>
<g fill="#fff" opacity=".72">
  <circle cx="145" cy="350" r="5"/><circle cx="845" cy="260" r="7"/><circle cx="905" cy="490" r="4"/>
  <circle cx="115" cy="810" r="6"/><circle cx="870" cy="780" r="5"/><circle cx="230" cy="1120" r="4"/>
  <circle cx="760" cy="1190" r="6"/><circle cx="520" cy="170" r="4"/><circle cx="700" cy="390" r="3"/>
</g>
<rect x="58" y="58" width="908" height="1249" rx="66" fill="#fff" opacity=".12" filter="url(#shadow)"/>
<rect x="60" y="60" width="904" height="1245" rx="62" fill="url(#glass)" stroke="#fff" stroke-opacity=".92" stroke-width="4"/>
<rect x="82" y="82" width="860" height="1201" rx="48" fill="none" stroke="#fff" stroke-opacity=".48" stroke-width="2"/>
<text x="512" y="205" text-anchor="middle" font-family="Arial,sans-serif" font-size="23" font-weight="700" letter-spacing="8" fill="{accent}">НОВОГОДНЯЯ РЕЗИДЕНЦИЯ</text>
<text x="512" y="282" text-anchor="middle" font-family="Georgia,serif" font-size="65" font-weight="700" fill="{ink}">С Новым 2027 годом!</text>
<path d="M512 340 L512 405 M478 374 L546 374 M488 350 L536 398 M536 350 L488 398" stroke="{gold}" stroke-width="5" stroke-linecap="round" opacity=".85"/>
<path d="M512 385 L402 570 H622 Z" fill="{accent}" opacity=".82"/>
<path d="M512 465 L365 690 H659 Z" fill="{accent}" opacity=".92"/>
<path d="M512 545 L332 790 H692 Z" fill="{accent}"/>
<path d="M512 760 L512 835" stroke="{gold}" stroke-width="25" stroke-linecap="round"/>
<g fill="{gold}" stroke="#fff" stroke-width="5">
  <circle cx="512" cy="515" r="16"/><circle cx="435" cy="656" r="15"/><circle cx="590" cy="686" r="15"/>
  <circle cx="388" cy="795" r="15"/><circle cx="637" cy="790" r="15"/><circle cx="512" cy="740" r="17"/>
</g>
<path d="M270 875 Q512 840 754 875" fill="none" stroke="#fff" stroke-opacity=".8" stroke-width="4"/>
<text x="512" y="930" text-anchor="middle" font-family="Arial,sans-serif" font-size="20" font-weight="800" letter-spacing="5" fill="{accent}">ТВОЁ ПОЗДРАВЛЕНИЕ</text>
{line_markup}
<text x="512" y="1195" text-anchor="middle" font-family="Georgia,serif" font-size="25" font-style="italic" fill="{ink}">С теплом, Дед Мороз и Снегурочка</text>
<text x="512" y="1245" text-anchor="middle" font-family="Arial,sans-serif" font-size="19" letter-spacing="7" fill="{accent}">✦ ❄ ✦ ❄ ✦</text>
</svg>'''
    return svg.encode("utf-8")


async def postcard(request: web.Request) -> web.Response:
    data = await _payload(request)
    try:
        user = await _user(request, data)
    except ValueError as exc:
        return _json_error(str(exc), 401)
    user_id = user["id"]
    if santa.media_usage_today(user_id, "image") >= santa.IMAGE_DAILY_LIMIT:
        return _json_error("На сегодня лимит открыток закончился. Загляни завтра!", 429)
    greeting = str(data.get("greeting") or "").strip()[:MAX_IMAGE_PROMPT]
    style = str(data.get("style") or "classic")
    if style not in santa.POSTCARD_STYLES:
        style = "classic"
    if not greeting:
        greeting = "С Новым годом! Пусть 2027 год принесёт радость, здоровье и чудеса."

    image_data = None
    mime_type = "image/png"
    model = santa.IMAGE_MODEL
    fallback = False
    if santa.IMAGE_FEATURE_ENABLED and ai_provider.has_ai():
        try:
            image_data = await santa.generate_postcard_image(
                greeting, style_key=style, reference_image=None,
                safety_identifier=santa.user_safety_identifier(user_id),
            )
            santa.record_media_generation(user_id, "image", model)
        except Exception as exc:
            logging.warning(
                "AI postcard unavailable for %s; creating offline glass card: %s",
                user_id, str(exc)[:240],
            )
            santa.record_generation_error(user_id, exc, model)
    if image_data is None:
        image_data = _offline_glass_postcard(greeting, style)
        mime_type = "image/svg+xml"
        model = "offline-glass-postcard"
        fallback = True
        santa.record_media_generation(user_id, "image", model)

    return web.json_response({
        "ok": True,
        "image": base64.b64encode(image_data).decode("ascii"),
        "mimeType": mime_type,
        "model": model,
        "fallback": fallback,
        "message": (
            "AI-генерация сейчас недоступна — создана резервная стеклянная открытка."
            if fallback else "Готово! AI-открытка создана."
        ),
        "profile": _profile(user_id),
    })


def _fun_text(kind: str) -> tuple[str, str]:
    if kind == "story":
        heroes = ["эльф Тимка", "оленёнок Руди", "снеговик Пухлик", "пингвин Филя",
                  "маленькая звёздочка", "зайчонок Снежок", "полярная сова Уля"]
        treasures = ["серебряную снежинку", "волшебный мандарин", "крошечный фонарик",
                     "звёздный колокольчик", "карту тайных тропинок"]
        endings = [
            "Вдруг находка помогла помирить двух друзей, которые давно не разговаривали.",
            "А самое главное чудо оказалось простым: рядом были друзья, готовые помочь.",
            "Снегурочка записала эту историю в большую книгу зимних чудес.",
        ]
        hero = __import__("random").choice(heroes)
        treasure = __import__("random").choice(treasures)
        ending = __import__("random").choice(endings)
        return (
            f"Однажды {hero} нашёл {treasure}. Он отправился через заснеженный лес, "
            f"чтобы узнать, кому принадлежит находка. По дороге он встретил новых друзей, "
            f"и вместе они разгадали маленькую загадку. {ending} "
            "С тех пор герой каждый день находил повод сделать кому-нибудь доброе дело.",
            "Сказка от Деда Мороза",
        )
    jokes = [
        "Почему олень не пользуется навигатором? Потому что он и так всегда знает, где север! 🦌",
        "Эльф сказал, что работает удалённо. Теперь он прячется в самой удалённой части мастерской. 😂",
        "Дед Мороз спросил снеговика, как дела. Тот ответил: «Пока держусь, но дедлайны тают!» ☃️",
        "Почему ёлка такая спокойная? У неё все проблемы уже украшены гирляндой. 🎄",
        "Олень купил умные часы, но они весь день показывали: «Пора жевать морковку».",
    ]
    return __import__("random").choice(jokes), "Шутка от Деда Мороза"


async def fun(request: web.Request) -> web.Response:
    data = await _payload(request)
    try:
        user = await _user(request, data)
    except ValueError as exc:
        return _json_error(str(exc), 401)
    kind = str(data.get("kind") or "story")
    if kind not in {"story", "joke"}:
        return _json_error("Неизвестный раздел.")
    text_value, title = _fun_text(kind)
    audio = None
    voice_error = ""
    if ai_provider.has_ai():
        try:
            audio = await _make_voice(user["id"], text_value)
        except Exception as exc:
            logging.exception("Mini App fun TTS failed for %s", user["id"])
            voice_error = "Текст готов, но голос временно недоступен."
            santa.record_generation_error(user["id"], exc, santa.TTS_MODEL)
    return web.json_response({"ok": True, "title": title, "text": text_value,
                              "audio": audio, "voice_error": voice_error})


async def invite(request: web.Request) -> web.Response:
    data = await _payload(request)
    try:
        user = await _user(request, data)
    except ValueError as exc:
        return _json_error(str(exc), 401)
    return web.json_response({
        "ok": True,
        "link": santa.share_link(user["id"]),
        "referrals": santa.referral_count(user["id"]),
        "text": "Попробуй новогоднее предсказание от Деда Мороза на 2027 год! 🎅✨",
    })


async def welcome_video(request: web.Request) -> web.Response:
    data = await _payload(request)
    try:
        user = await _user(request, data)
    except ValueError as exc:
        return _json_error(str(exc), 401)
    file_id = santa.get_bot_setting("welcome_video_file_id", "")
    if not file_id:
        return _json_error("Приветственное видео ещё не загрузил администратор.", 404)
    telegram_bot = request.app["telegram_bot"]
    try:
        telegram_file = await telegram_bot.get_file(file_id)
        downloaded = await telegram_bot.download_file(telegram_file.file_path)
        video_data = downloaded.read()
        if not video_data or len(video_data) > 20 * 1024 * 1024:
            return _json_error("Видео пустое или превышает 20 МБ.", 413)
        return web.json_response({
            "ok": True,
            "video": base64.b64encode(video_data).decode("ascii"),
            "mimeType": "video/mp4",
        })
    except Exception as exc:
        logging.exception("Mini App welcome video download failed for %s", user["id"])
        return _json_error("Не удалось загрузить приветственное видео. Попробуй позже.", 502)


async def chat_reset(request: web.Request) -> web.Response:
    data = await _payload(request)
    try:
        user = await _user(request, data)
    except ValueError as exc:
        return _json_error(str(exc), 401)
    santa.clear_talk_history(user["id"])
    return web.json_response({"ok": True, "history": []})


async def surprise(request: web.Request) -> web.Response:
    data = await _payload(request)
    try:
        user = await _user(request, data)
    except ValueError as exc:
        return _json_error(str(exc), 401)
    return web.json_response({"ok": True, "text": santa.get_daily_surprise(user["id"])})


async def letter(request: web.Request) -> web.Response:
    data = await _payload(request)
    try:
        user = await _user(request, data)
    except ValueError as exc:
        return _json_error(str(exc), 401)
    user_id = user["id"]
    if santa.has_santa_letter(user_id):
        return _json_error("Ты уже отправил своё единственное письмо Деду Морозу.", 409)
    letter_text = str(data.get("letter") or "").strip()
    if len(letter_text) < 12:
        return _json_error("Напиши хотя бы пару предложений.")
    if len(letter_text) > 1600:
        return _json_error("Письмо слишком длинное. Максимум — 1600 символов.")
    if re.search(r"(?:\+?\d[\d\s().-]{7,}\d|\b\d{5}\b)", letter_text):
        return _json_error("Удали из письма телефоны, адреса и почтовые индексы. Они не нужны.")
    if not santa.save_santa_letter_once(user_id, letter_text):
        return _json_error("Письмо с этого аккаунта уже зарегистрировано.", 409)
    try:
        reply, model = await santa.generate_santa_letter_reply("", letter_text)
        santa.update_santa_letter_reply(user_id, reply, "replied")
        audio = None
        try:
            audio = await _make_voice(user_id, reply)
        except Exception as exc:
            logging.warning("Letter TTS failed for %s: %s", user_id, str(exc)[:180])
        return web.json_response({"ok": True, "reply": reply, "model": model, "audio": audio})
    except Exception:
        logging.exception("Mini App letter reply failed for %s", user_id)
        santa.update_santa_letter_reply(user_id, "", "received")
        return _json_error("Письмо сохранено, но ответ задержался. Повторно отправлять его не нужно.", 502)


async def voice(request: web.Request) -> web.Response:
    data = await _payload(request)
    try:
        user = await _user(request, data)
    except ValueError as exc:
        return _json_error(str(exc), 401)
    user_id = user["id"]
    voice_name = str(data.get("voice") or "")
    if voice_name not in santa.VOICE_CATALOG:
        return _json_error("Выбери голос из списка.")
    santa.set_user_voice(user_id, voice_name)
    if not data.get("preview"):
        return web.json_response({"ok": True, "voice": voice_name})
    if santa.voice_preview_usage_today(user_id) >= santa.VOICE_PREVIEW_DAILY_LIMIT:
        return _json_error("На сегодня лимит пробных прослушиваний закончился. Завтра можно снова!", 429)
    if not ai_provider.has_ai():
        return _json_error("Для пробы голоса нужен подключённый OpenAI или Gemini API.", 503)
    details = santa.VOICE_CATALOG[voice_name]
    try:
        audio = await santa.generate_voice_mp3(
            "Хо-хо-хо! Здравствуй! Я Дед Мороз. Рад видеть тебя в моей резиденции!",
            details["style"],
            voice_name,
            safety_identifier=santa.user_safety_identifier(user_id),
        )
        santa.record_voice_preview(user_id)
        return web.json_response({"ok": True, "voice": voice_name,
                                  "audio": base64.b64encode(audio).decode("ascii")})
    except Exception as exc:
        logging.exception("Mini App voice preview failed for %s", user_id)
        santa.record_generation_error(user_id, exc, santa.TTS_MODEL)
        return _json_error("Не удалось создать пробу голоса. Проверь настройки TTS API.", 502)


async def daily(request: web.Request) -> web.Response:
    data = await _payload(request)
    try:
        user = await _user(request, data)
    except ValueError as exc:
        return _json_error(str(exc), 401)
    enabled = bool(data.get("enabled"))
    voice_enabled = bool(data.get("voice_enabled")) and enabled
    enhancements._ensure_schema(santa.db)
    santa.db.execute(
        """INSERT INTO daily_subscriptions(user_id,enabled,voice_enabled,updated_at)
           VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
           enabled=excluded.enabled,voice_enabled=excluded.voice_enabled,updated_at=excluded.updated_at""",
        (user["id"], int(enabled), int(voice_enabled), enhancements._local_iso(enhancements._now())),
    )
    santa.db.commit()
    return web.json_response({"ok": True, "daily": _daily_state(user["id"])})


async def parents(request: web.Request) -> web.Response:
    data = await _payload(request)
    try:
        user = await _user(request, data)
    except ValueError as exc:
        return _json_error(str(exc), 401)
    if not enhancements._contest_is_open(santa.db):
        return _json_error("Приём заявок сейчас закрыт. Следи за объявлениями резиденции.", 403)
    if not bool(data.get("adult_confirmed")):
        return _json_error("Подтверди, что тебе исполнилось 18 лет и ты родитель или опекун.")
    city = str(data.get("city") or "").strip()[:80]
    letter_text = str(data.get("letter") or "").strip()
    if len(city) < 2:
        return _json_error("Укажи только город, без адреса.")
    if len(letter_text) < 12 or len(letter_text) > 1600:
        return _json_error("Письмо должно содержать от 12 до 1600 символов.")
    first_line = letter_text.splitlines()[0].strip()
    if not re.match(r"^подарок\s*:\s*\S.{1,100}$", first_line, re.I):
        return _json_error("Начни письмо с отдельной строки «Подарок: велосипед», затем напиши письмо.")
    if re.search(r"(?:\+?\d[\d\s().-]{7,}\d|\b\d{5}\b)", letter_text):
        return _json_error("Удали телефоны, домашние адреса и почтовые индексы.")
    try:
        cursor = santa.db.execute(
            """INSERT INTO parent_entries
               (user_id,username,first_name,city,wish,letter,created_at,adult_confirmed,status)
               VALUES(?,?,?,?,?,?,?,1,'eligible')""",
            (user["id"], "", "", city, enhancements._extract_wish(letter_text),
             letter_text, enhancements._local_iso(enhancements._now())),
        )
        santa.db.commit()
        entry_id = cursor.lastrowid
    except Exception as exc:
        if "UNIQUE" in str(exc).upper():
            return _json_error("Заявка с этого Telegram-аккаунта уже зарегистрирована.", 409)
        logging.exception("Mini App parent entry insert failed")
        return _json_error("Не удалось сохранить заявку. Попробуй позже.", 500)
    synced = await enhancements._sync_entry(santa.db, entry_id)
    return web.json_response({
        "ok": True,
        "synced": synced,
        "message": (
            "Заявка зарегистрирована и передана организатору."
            if synced else
            "Заявка сохранена в резервной очереди. Синхронизация с Google Таблицей будет повторена."
        ),
    })


def _video_usage(user_id: int) -> int:
    today = datetime.now(timezone.utc).date().isoformat()
    row = santa.db.execute(
        "SELECT videos FROM miniapp_usage WHERE user_id=? AND usage_date=?",
        (user_id, today),
    ).fetchone()
    return int(row["videos"]) if row else 0


def _render_video_bytes(image_data: bytes, audio_data: bytes) -> bytes:
    """Render a portrait MP4 greeting from an AI image and generated voice."""
    import imageio_ffmpeg

    image_ext = ".png" if image_data.startswith(b"\x89PNG\r\n\x1a\n") else ".jpg"
    audio_ext = ".wav" if audio_data.startswith(b"RIFF") else ".mp3"
    with tempfile.TemporaryDirectory(prefix="dedmoroz-video-") as temp_dir:
        root = Path(temp_dir)
        image_path = root / ("scene" + image_ext)
        audio_path = root / ("voice" + audio_ext)
        output_path = root / "greeting.mp4"
        image_path.write_bytes(image_data)
        audio_path.write_bytes(audio_data)
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        command = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-loop", "1", "-framerate", "30", "-i", str(image_path),
            "-i", str(audio_path),
            "-filter_complex",
            "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920,zoompan=z='min(zoom+0.00035,1.06)':d=450:"
            "s=1080x1920:fps=30,format=yuv420p[v]",
            "-map", "[v]", "-map", "1:a:0", "-t", "15", "-shortest",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
            str(output_path),
        ]
        completed = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=90, check=False,
        )
        if completed.returncode != 0 or not output_path.is_file():
            detail = completed.stderr.decode("utf-8", errors="replace")[-800:]
            raise RuntimeError("FFmpeg video render failed: " + detail)
        video_data = output_path.read_bytes()
    if not video_data or len(video_data) > 18 * 1024 * 1024:
        raise RuntimeError("Rendered video is empty or too large")
    return video_data


def _merge_video_audio(video_data: bytes, audio_data: bytes) -> bytes:
    """Replace generated-video audio with the selected Santa voice track."""
    with tempfile.TemporaryDirectory(prefix="dedmoroz-ai-video-") as temp_dir:
        root = Path(temp_dir)
        video_path = root / "ai-video.mp4"
        audio_path = root / ("voice.wav" if audio_data.startswith(b"RIFF") else "voice.mp3")
        output_path = root / "greeting.mp4"
        video_path.write_bytes(video_data)
        audio_path.write_bytes(audio_data)
        import imageio_ffmpeg
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        command = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-stream_loop", "-1", "-i", str(video_path),
            "-i", str(audio_path),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "27",
            "-c:a", "aac", "-b:a", "128k", "-shortest", "-t", "15",
            "-movflags", "+faststart", str(output_path),
        ]
        completed = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=90, check=False,
        )
        if completed.returncode != 0 or not output_path.is_file():
            detail = completed.stderr.decode("utf-8", errors="replace")[-800:]
            raise RuntimeError("Could not add Santa voice to AI video: " + detail)
        result = output_path.read_bytes()
    if not result or len(result) > 18 * 1024 * 1024:
        raise RuntimeError("AI video output is empty or too large")
    return result


async def video(request: web.Request) -> web.Response:
    data = await _payload(request)
    try:
        user = await _user(request, data)
    except ValueError as exc:
        return _json_error(str(exc), 401)
    user_id = user["id"]
    if not ai_provider.has_ai() or not santa.IMAGE_FEATURE_ENABLED:
        return _json_error("Для видеопоздравления нужны рабочие Image и Voice API.", 503)
    if _video_usage(user_id) >= 1:
        return _json_error("На сегодня доступно одно видеопоздравление. Загляни завтра!", 429)
    if santa.media_usage_today(user_id, "image") >= santa.IMAGE_DAILY_LIMIT:
        return _json_error("Сначала освободи дневной лимит открыток — видео тоже создаёт изображение.", 429)
    message = santa.redact_sensitive_text(str(data.get("message") or ""))
    if len(message) < 4:
        return _json_error("Напиши короткое пожелание для видеопоздравления.")
    voice_name, details = _voice_details(user_id)
    visual_prompt = (
        "Create a premium vertical 9:16 New Year video greeting background. "
        "A beautiful welcoming fairytale winter scene with a kind fictional Santa Claus "
        "and Snow Maiden, warm glowing windows, snow-covered fir trees, soft golden lights, "
        "sparkling snow, cinematic gentle lighting, elegant festive composition. "
        "No text, no watermark, no logos, no real person likeness. "
        "Greeting theme: " + message[:MAX_VIDEO_PROMPT]
    )
    spoken = ("Хо-хо-хо! " + message[:120] +
              " Пусть 2027 год будет счастливым. С Новым годом!")
    try:
        image_task = ai_provider.generate_image(
            visual_prompt, reference_image=None,
            safety_identifier=santa.user_safety_identifier(user_id),
        )
        audio_task = santa.generate_voice_mp3(
            spoken, details["style"], voice_name,
            safety_identifier=santa.user_safety_identifier(user_id),
        )
        image_data, audio_data = await asyncio.gather(image_task, audio_task)
        video_mode = "animated-image"
        video_data = None
        if ai_provider.has_gemini():
            try:
                motion_prompt = (
                    "Create a beautiful 6-second vertical 9:16 cinematic New Year greeting video "
                    "from this reference image. Add gentle natural motion: softly falling snow, "
                    "twinkling warm lights, subtle movement in the winter scene and a slow cinematic "
                    "camera push-in. Keep the friendly fictional Santa and Snow Maiden consistent. "
                    "No text, no subtitles, no logos, no watermark, no spoken audio."
                )
                generated_video = await ai_provider.generate_video_from_image(
                    motion_prompt, image_data, duration="6s",
                    resolution="720p", aspect_ratio="9:16",
                )
                video_data = await asyncio.to_thread(
                    _merge_video_audio, generated_video, audio_data,
                )
                video_mode = "gemini-ai-video"
            except Exception as exc:
                logging.warning(
                    "Gemini Omni video unavailable; using animated-image fallback: %s",
                    str(exc)[:220],
                )
        if video_data is None:
            video_data = await asyncio.to_thread(_render_video_bytes, image_data, audio_data)
        today = datetime.now(timezone.utc).date().isoformat()
        santa.db.execute(
            "INSERT INTO miniapp_usage(user_id,usage_date,videos) VALUES(?,?,1) "
            "ON CONFLICT(user_id,usage_date) DO UPDATE SET videos=videos+1",
            (user_id, today),
        )
        santa.db.commit()
        santa.record_media_generation(user_id, "image", santa.IMAGE_MODEL)
        santa.record_media_generation(user_id, "voice", santa.TTS_MODEL)
        return web.json_response({
            "ok": True,
            "video": base64.b64encode(video_data).decode("ascii"),
            "mimeType": "video/mp4",
            "mode": video_mode,
            "message": (
                "Готово! Создано настоящее AI-видео." if video_mode == "gemini-ai-video"
                else "Готово! Создана видеооткрытка с плавным движением и голосом."
            ),
        })
    except Exception as exc:
        logging.exception("Mini App video greeting failed for %s", user_id)
        santa.record_generation_error(user_id, exc, "video-greeting")
        return _json_error("Не удалось собрать видео. Проверь доступность Image API, Voice API и видеокодера.", 502)


async def index_page(request: web.Request) -> web.Response:
    """Always serve the Mini App entry point at the public root URL."""
    index_file = WEBAPP_DIR / "index.html"
    if not index_file.is_file():
        raise web.HTTPNotFound(text="Mini App entry point is missing.")
    response = web.FileResponse(index_file)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


async def favicon(request: web.Request) -> web.Response:
    return web.Response(status=204)


def create_app(telegram_bot) -> web.Application:
    """Build the HTTP app with an explicit index route and authenticated API."""
    app = web.Application(client_max_size=32 * 1024 * 1024)
    app["telegram_bot"] = telegram_bot
    app.router.add_get("/", index_page)
    app.router.add_get("/index.html", index_page)
    app.router.add_get("/favicon.ico", favicon)
    app.router.add_get("/healthz", health)
    app.router.add_post("/api/bootstrap", bootstrap)
    app.router.add_post("/api/predict", predict)
    app.router.add_post("/api/chat", chat)
    app.router.add_post("/api/postcard", postcard)
    app.router.add_post("/api/fun", fun)
    app.router.add_post("/api/surprise", surprise)
    app.router.add_post("/api/invite", invite)
    app.router.add_post("/api/welcome-video", welcome_video)
    app.router.add_post("/api/chat-reset", chat_reset)
    app.router.add_post("/api/letter", letter)
    app.router.add_post("/api/voice", voice)
    app.router.add_post("/api/daily", daily)
    app.router.add_post("/api/parents", parents)
    app.router.add_post("/api/video", video)
    return app


async def start_server(telegram_bot):
    """Serve the Mini App and its authenticated API from the same Railway origin."""
    if santa.db is None:
        raise RuntimeError("Initialize the bot database before starting the Mini App server.")
    enhancements._ensure_schema(santa.db)
    santa.db.execute("""
        CREATE TABLE IF NOT EXISTS miniapp_usage (
            user_id INTEGER NOT NULL,
            usage_date TEXT NOT NULL,
            videos INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(user_id, usage_date)
        )
    """)
    santa.db.commit()

    app = create_app(telegram_bot)

    runner = web.AppRunner(app, access_log=logging.getLogger("aiohttp.access"))
    await runner.setup()
    port = int(os.getenv("PORT", "8080"))
    site = web.TCPSite(runner, host="0.0.0.0", port=port)
    await site.start()
    logging.info("Mini App web server listening on 0.0.0.0:%s", port)
    return runner
