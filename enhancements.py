"""Extra features for Ded Moroz 2027: parent wish mail, Google Sheets sync and daily notes."""
import asyncio
import html
import json
import logging
import os
import random
import re
import secrets
import sqlite3
import time
from datetime import datetime, date, time as clock_time
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import quote

from aiogram import F
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    BufferedInputFile,
)

try:
    from ai_provider import (
        generate_text, generate_voice_mp3, transcribe_audio as provider_transcribe_audio,
        has_openai,
    )
except Exception:  # local templates remain available if the optional provider is unavailable
    generate_text = None
    generate_voice_mp3 = None
    provider_transcribe_audio = None
    def has_openai():
        return False

TZ_NAME = os.getenv("BOT_TIMEZONE", "Europe/Berlin")
TZ = ZoneInfo(TZ_NAME)
SHEET_ID = os.getenv("GOOGLE_SHEET_ID", "").strip() or "15TBgy-PU0Kh9B-hh1PN8oo3qrfM_gsIa5nLKDtRbuOU"
SHEET_HEADERS = [
    "Дата и время",
    "Ник Telegram",
    "Имя в Telegram",
    "Telegram ID",
    "Город",
    "Желаемый подарок (первая строка письма)",
    "Полное письмо Деду Морозу",
    "Подтверждение 18+ и согласие с правилами",
    "Статус заявки",
    "Статус синхронизации",
]
DAILY_MESSAGE_TIME = os.getenv("DAILY_MESSAGE_TIME", "10:00")
CONTEST_DEADLINE = os.getenv("CONTEST_DEADLINE", "2026-12-24T23:59:59")
CONTEST_DRAW_AT = os.getenv("CONTEST_DRAW_AT", "2026-12-25T10:00:00")
CONTEST_RULES_URL = os.getenv("CONTEST_RULES_URL", "").strip()
CONTEST_ORGANIZER = os.getenv("CONTEST_ORGANIZER", "").strip()
CONTEST_DELIVERY_AREA = os.getenv("CONTEST_DELIVERY_AREA", "").strip()
DAILY_VOICE_ENABLED = os.getenv("DAILY_VOICE_ENABLED", "true").lower() in {"1", "true", "yes", "on"}
DAILY_AUDIO_CACHE = {}
CONTEST_RULES_TEXT = (
    "Участие бесплатное, одна заявка от одного Telegram-аккаунта. "
    "Участник подтверждает, что ему исполнилось 18 лет и он является родителем или опекуном. "
    "В заявке указываются только город и письмо с желаемым подарком; домашний адрес, "
    "телефон, имя ребёнка, школа и другие данные ребёнка не нужны. "
    "После окончания срока приёма один победитель выбирается случайным образом среди "
    "допущенных заявок. Подарок выбирается по желанию из письма победителя; фиксированного "
    "денежного лимита в условиях акции нет. Если подарок нельзя законно приобрести или "
    "доставить в указанную территорию, организатор заранее согласует с победителем "
    "подходящую замену. Данные заявки используются только для проведения акции и связи "
    "с победителем в соответствии с опубликованной политикой конфиденциальности."
)


class ParentContestForm(StatesGroup):
    city = State()
    letter = State()


def _now():
    return datetime.now(TZ)


def _local_iso(value):
    return value.isoformat(timespec="seconds")


def _days_word(value):
    n = abs(int(value))
    if n % 10 == 1 and n % 100 != 11:
        return "день"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "дня"
    return "дней"


def _parse_local(value):
    return datetime.fromisoformat(value).replace(tzinfo=TZ)


def _setting(db, key, default=""):
    row = db.execute(
        "SELECT setting_value FROM bot_settings WHERE setting_key = ?", (key,)
    ).fetchone()
    return row["setting_value"] if row else default


def _set_setting(db, key, value):
    db.execute(
        """INSERT INTO bot_settings(setting_key, setting_value) VALUES(?, ?)
           ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value""",
        (key, str(value)),
    )
    db.commit()


def _ensure_schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS parent_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL UNIQUE,
            username TEXT NOT NULL DEFAULT '',
            first_name TEXT NOT NULL DEFAULT '',
            city TEXT NOT NULL,
            wish TEXT NOT NULL,
            letter TEXT NOT NULL,
            created_at TEXT NOT NULL,
            adult_confirmed INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'eligible',
            sheet_synced INTEGER NOT NULL DEFAULT 0,
            sheet_error TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS daily_subscriptions (
            user_id INTEGER PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 0,
            voice_enabled INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS daily_content (
            content_date TEXT PRIMARY KEY,
            message TEXT NOT NULL,
            created_at TEXT NOT NULL,
            provider TEXT NOT NULL DEFAULT 'local'
        );
        CREATE TABLE IF NOT EXISTS daily_deliveries (
            user_id INTEGER NOT NULL,
            delivery_date TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'sending',
            voice_sent INTEGER NOT NULL DEFAULT 0,
            error_text TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(user_id, delivery_date)
        );
        CREATE TABLE IF NOT EXISTS contest_draws (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            draw_date TEXT NOT NULL,
            winner_user_id INTEGER NOT NULL,
            winner_username TEXT NOT NULL DEFAULT '',
            city TEXT NOT NULL DEFAULT '',
            wish TEXT NOT NULL DEFAULT '',
            letter TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
    """)
    # Keep display names and usernames out of contest records; Telegram user_id is enough for delivery.
    db.execute("UPDATE parent_entries SET username='', first_name=''")
    db.execute("UPDATE contest_draws SET winner_username=''")
    db.commit()


def _service_session():
    raw = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if not raw or not SHEET_ID:
        return None
    if raw.startswith("@"):
        raw = Path(raw[1:]).read_text(encoding="utf-8")
    elif raw.startswith("/") and Path(raw).is_file():
        raw = Path(raw).read_text(encoding="utf-8")
    else:
        try:
            json.loads(raw)
        except json.JSONDecodeError:
            import base64
            raw = base64.b64decode(raw).decode("utf-8")
    from google.oauth2.service_account import Credentials
    from google.auth.transport.requests import AuthorizedSession
    info = json.loads(raw)
    credentials = Credentials.from_service_account_info(
        info,
        scopes=["https://www.googleapis.com/auth/spreadsheets"],
    )
    return AuthorizedSession(credentials)


def _sheet_range_url(a1_range):
    encoded = quote(a1_range, safe="!':")
    return f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET_ID}/values/{encoded}"


def _verify_google_sheet():
    if not SHEET_ID:
        raise RuntimeError("GOOGLE_SHEET_ID is missing")
    if not os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip():
        raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON is missing in Railway Variables")
    session = _service_session()
    if session is None:
        raise RuntimeError("Could not initialize Google Sheets service-account session")
    response = session.get(_sheet_range_url("'Заявки'!A1:J1"), timeout=20)
    response.raise_for_status()
    values = response.json().get("values", [])
    if not values or values[0][:len(SHEET_HEADERS)] != SHEET_HEADERS:
        actual = values[0] if values else []
        raise RuntimeError(
            "Лист «Заявки»: заголовки не совпадают с шаблоном. "
            f"Ожидалось: {SHEET_HEADERS}; найдено: {actual}"
        )
    return values[0]


def _append_sheet_row(sheet_name, values, dedupe_user_id=None):
    session = _service_session()
    if session is None:
        return False, "Google Sheets не настроен"
    if dedupe_user_id is not None and sheet_name == "Заявки":
        response = session.get(_sheet_range_url("'Заявки'!D2:D"), timeout=20)
        response.raise_for_status()
        existing = {
            str(row[0]).strip()
            for row in response.json().get("values", [])
            if row
        }
        if str(dedupe_user_id) in existing:
            return True, "already_present"
    url = _sheet_range_url(f"'{sheet_name}'!A:Z") + ":append"
    response = session.post(
        url,
        params={"valueInputOption": "USER_ENTERED", "insertDataOption": "INSERT_ROWS"},
        json={"majorDimension": "ROWS", "values": [values]},
        timeout=25,
    )
    response.raise_for_status()
    return True, response.json().get("updates", {}).get("updatedRange", "appended")


async def _sync_entry(db, entry_id):
    row = db.execute("SELECT * FROM parent_entries WHERE id = ?", (entry_id,)).fetchone()
    if not row or row["sheet_synced"]:
        return bool(row and row["sheet_synced"])
    values = [
        row["created_at"],
        ("@" + row["username"]) if row["username"] else "",
        row["first_name"],
        str(row["user_id"]),
        row["city"],
        row["wish"],
        row["letter"],
        "18+; родитель/опекун; правила приняты",
        "Допущена к розыгрышу" if row["status"] == "eligible" else row["status"],
        "Синхронизировано",
    ]
    try:
        ok, detail = await asyncio.to_thread(
            _append_sheet_row, "Заявки", values, row["user_id"]
        )
        if ok:
            db.execute(
                "UPDATE parent_entries SET sheet_synced=1, sheet_error='' WHERE id=?",
                (entry_id,),
            )
            db.commit()
            return True
        raise RuntimeError(detail)
    except Exception as exc:
        logging.warning("Google Sheets sync failed for parent entry %s: %s", entry_id, str(exc)[:300])
        db.execute(
            "UPDATE parent_entries SET sheet_error=? WHERE id=?",
            (str(exc)[:500], entry_id),
        )
        db.commit()
        return False


async def sync_pending_entries(db):
    rows = db.execute(
        "SELECT id FROM parent_entries WHERE sheet_synced=0 ORDER BY id LIMIT 50"
    ).fetchall()
    for row in rows:
        await _sync_entry(db, row["id"])


def _extract_wish(letter):
    first_line = (letter or "").strip().splitlines()[0][:240] if letter else ""
    match = re.match(r"^(?:подарок|моя мечта|хочу|мечтаю о|мечтаю об)\s*[:—-]?\s*(.+)$", first_line, re.I)
    if match:
        return match.group(1).strip()
    return first_line or "Не указано отдельно"


def _contest_is_open(db):
    if _setting(db, "contest_open", "0") != "1":
        return False
    return _now() <= _parse_local(CONTEST_DEADLINE)


def _parent_mail_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎅  Я СОВЕРШЕННОЛЕТНИЙ РОДИТЕЛЬ / ОПЕКУН", callback_data="parent:confirm")],
        [InlineKeyboardButton(text="✖  ОТМЕНА", callback_data="parent:cancel")],
    ])


def _daily_keyboard(db, user_id):
    row = db.execute(
        "SELECT enabled, voice_enabled FROM daily_subscriptions WHERE user_id=?",
        (user_id,),
    ).fetchone()
    enabled = bool(row["enabled"]) if row else False
    voice = bool(row["voice_enabled"]) if row else False
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=("🔕 ОТКЛЮЧИТЬ ЕЖЕДНЕВНЫЕ ПОСЛАНИЯ" if enabled else "🔔 ВКЛЮЧИТЬ ЕЖЕДНЕВНЫЕ ПОСЛАНИЯ"),
            callback_data=("daily:off" if enabled else "daily:on"),
        )],
        [InlineKeyboardButton(
            text=("🎙 Голос: ВКЛЮЧЁН" if voice else "🎙 Голос: ВЫКЛЮЧЕН"),
            callback_data=("daily:voice:off" if voice else "daily:voice:on"),
        )],
        [InlineKeyboardButton(text="🏠  ГЛАВНОЕ МЕНЮ", callback_data="menu:home")],
    ])


def _fallback_daily_message(today):
    rng = random.Random(today.isoformat())
    openings = [
        "Сегодня эльфы устроили тайный конкурс на самую смешную шапку.",
        "Снегурочка обнаружила в мастерской коробку с надписью «Открывать только с улыбкой».",
        "Один олень попросил выходной, потому что всю ночь репетировал танец для ёлки.",
        "В резиденции сегодня перепутали список подарков со списком мандаринов.",
        "Мой главный эльф уверяет, что умеет предсказывать погоду по печенью.",
        "Сегодня в моей книге чудес появилась новая страница — и она пока совершенно пустая.",
        "Ночью снежинки устроили хоровод и случайно украсили даже мой валенок.",
        "Почтовый снеговик принёс письмо, в котором было всего одно слово: «Улыбнись!»",
        "Сегодня я назначил мандарин главным инспектором новогоднего настроения.",
        "В мастерской подарков кто-то спрятал колпак, а подозревают даже самого Деда Мороза.",
    ]
    jokes = [
        "Почему эльф не опаздывает? Потому что у него все дела по минутам — и часы с кукушкой.",
        "Олень сказал, что он не толстый, а просто в праздничной комплектации.",
        "Снеговик пошёл на фитнес, но тренер попросил его не таять от нагрузки.",
        "Мой мешок подарков такой большой, что ему самому нужен отдельный билет.",
        "Эльф спросил, можно ли положить в подарок ещё один подарок. Я сказал: «Это уже матрёшка!»",
        "Почему ёлка не спорит? Потому что у неё всегда есть последний аргумент — верхушка.",
        "Олень купил навигатор, но тот всё время говорит: «Поверните к ближайшей морковке».",
        "Снегурочка сказала, что у меня отличная память. Я спросил: «Когда?» — и забыл.",
    ]
    tasks = [
        "Маленькое задание: сегодня скажи кому-нибудь искреннее спасибо.",
        "Секретный квест: найди вокруг одну красивую мелочь и порадуйся ей.",
        "Подарок дня: пять минут без спешки и чашка чего-нибудь тёплого.",
        "Миссия: отправь близкому человеку доброе сообщение без всякого повода.",
        "Попробуй сегодня придумать название своей собственной новогодней сказке.",
        "Пусть сегодня будет хотя бы один момент, который захочется запомнить.",
        "Устрой мини-праздник: включи любимую песню и улыбнись.",
        "Найди повод похвалить себя — даже за маленькое дело.",
    ]
    return (
        rng.choice(openings) + "\n\n"
        + rng.choice(jokes) + "\n\n"
        + rng.choice(tasks)
    )


async def _daily_content_for(db, today):
    # Daily messages are assembled locally so child users' activity never needs
    # to be sent to an external text model.
    key = today.isoformat()
    row = db.execute(
        "SELECT message FROM daily_content WHERE content_date=?", (key,)
    ).fetchone()
    if row:
        return row["message"]
    message = _fallback_daily_message(today)
    db.execute(
        "INSERT OR REPLACE INTO daily_content(content_date,message,created_at,provider) VALUES(?,?,?,?)",
        (key, message[:2500], _local_iso(_now()), "local-safe-templates"),
    )
    db.commit()
    return message[:2500]


async def _daily_audio_for(today, message):
    key = today.isoformat()
    if key in DAILY_AUDIO_CACHE:
        return DAILY_AUDIO_CACHE[key]
    if not DAILY_VOICE_ENABLED or not generate_voice_mp3 or not has_openai():
        return None
    try:
        audio = await generate_voice_mp3(
            "Хо-хо-хо! Привет, дорогой друг! " + message[:700],
            voice="marin",
            instructions="Это короткое бодрое утреннее новогоднее голосовое послание. Говори тепло и весело.",
        )
        DAILY_AUDIO_CACHE[key] = audio
        return audio
    except Exception as exc:
        logging.warning("Daily audio generation failed: %s", str(exc)[:250])
        return None


async def _deliver_daily(bot, db, today):
    content = await _daily_content_for(db, today)
    audio = await _daily_audio_for(today, content)
    subscribers = db.execute(
        "SELECT u.user_id,u.first_name,s.voice_enabled FROM daily_subscriptions s "
        "JOIN users u ON u.user_id=s.user_id WHERE s.enabled=1 ORDER BY u.user_id"
    ).fetchall()
    days_left = max(0, (date(2027, 1, 1) - today).days)
    sent = 0
    for user in subscribers:
        user_id = user["user_id"]
        existing = db.execute(
            "SELECT status FROM daily_deliveries WHERE user_id=? AND delivery_date=?",
            (user_id, today.isoformat()),
        ).fetchone()
        if existing:
            continue
        db.execute(
            "INSERT INTO daily_deliveries(user_id,delivery_date,status) VALUES(?,?,'sending')",
            (user_id, today.isoformat()),
        )
        db.commit()
        name = (user["first_name"] or "друг")[:50]
        text = (
            f"🎅 <b>Доброе новогоднее утро, {html.escape(name)}!</b>\n\n"
            f"До Нового года осталось <b>{days_left} {_days_word(days_left)}</b>.\n\n"
            + html.escape(content)
            + "\n\n<i>Твой Дед Мороз. Голосовое сообщение создано с помощью ИИ.</i>"
        )
        voice_sent = 0
        try:
            await bot.send_message(user_id, text, parse_mode="HTML")
            if audio and user["voice_enabled"]:
                await bot.send_voice(
                    user_id,
                    BufferedInputFile(audio, filename="ded-moroz-daily.mp3"),
                    caption="🎙 Голосовое послание Деда Мороза (голос создан ИИ).",
                )
                voice_sent = 1
            db.execute(
                "UPDATE daily_deliveries SET status='sent',voice_sent=? WHERE user_id=? AND delivery_date=?",
                (voice_sent, user_id, today.isoformat()),
            )
            db.commit()
            sent += 1
        except Exception as exc:
            logging.warning("Daily message delivery failed for %s: %s", user_id, str(exc)[:200])
            db.execute(
                "UPDATE daily_deliveries SET status='failed',error_text=? WHERE user_id=? AND delivery_date=?",
                (str(exc)[:400], user_id, today.isoformat()),
            )
            db.commit()
        await asyncio.sleep(0.06)
    logging.info("Daily Santa messages for %s: %s sent of %s subscribers", today, sent, len(subscribers))


async def _perform_draw(bot, db):
    existing = db.execute("SELECT * FROM contest_draws ORDER BY id DESC LIMIT 1").fetchone()
    if existing:
        return {"status": "already_drawn", "winner": existing}
    now = _now()
    draw_at = _parse_local(CONTEST_DRAW_AT)
    deadline = _parse_local(CONTEST_DEADLINE)
    if now < draw_at:
        return {"status": "not_due", "draw_at": draw_at}
    if _setting(db, "contest_open", "0") == "1" and now <= deadline:
        return {"status": "still_open"}
    # A participant enters the draw only after the row is confirmed in Google Sheets.
    # Sync is performed by the 15-minute dispatcher and by the manual admin command.
    pending = db.execute(
        "SELECT COUNT(*) AS n FROM parent_entries WHERE status='eligible' AND sheet_synced=0"
    ).fetchone()["n"]
    if pending:
        return {"status": "sync_pending", "pending": pending}
    entries = db.execute(
        "SELECT * FROM parent_entries WHERE status='eligible' AND sheet_synced=1 ORDER BY id"
    ).fetchall()
    if not entries:
        return {"status": "empty"}

    winner = secrets.choice(entries)
    draw_date = _local_iso(now)
    db.execute(
        """INSERT INTO contest_draws(draw_date,winner_user_id,winner_username,city,wish,letter,created_at)
           VALUES(?,?,?,?,?,?,?)""",
        (draw_date, winner["user_id"], winner["username"], winner["city"], winner["wish"], winner["letter"], draw_date),
    )
    db.execute(
        "UPDATE parent_entries SET status=CASE WHEN user_id=? THEN 'winner' ELSE 'not_selected' END",
        (winner["user_id"],),
    )
    db.commit()

    row = [
        draw_date,
        ("@" + winner["username"]) if winner["username"] else "",
        winner["city"],
        str(winner["user_id"]),
        winner["wish"],
        winner["letter"],
        "Победитель выбран случайным образом; участники уведомлены",
        "Ожидает согласования и отправки подарка",
    ]
    try:
        await asyncio.to_thread(_append_sheet_row, "Розыгрыш", row, None)
    except Exception as exc:
        logging.warning("Could not write winner to Google Sheet: %s", str(exc)[:250])

    notified = 0
    failed = 0
    for entry in entries:
        try:
            if entry["user_id"] == winner["user_id"]:
                await bot.send_message(
                    entry["user_id"],
                    "🎅 <b>ХО-ХО-ХО! ВЫ ПОБЕДИЛИ!</b>\n\n"
                    "Дед Мороз выбрал именно вашу заявку! 🎁\n"
                    f"Ваш город: <b>{html.escape(winner['city'])}</b>\n"
                    f"Ваша мечта: <b>{html.escape(winner['wish'])}</b>\n\n"
                    "Я скоро свяжусь с вами, чтобы согласовать подарок и его доставку. "
                    "Пожалуйста, пока не отправляйте адрес или телефон в общий чат.",
                    parse_mode="HTML",
                )
            else:
                await bot.send_message(
                    entry["user_id"],
                    "🎄 <b>НОВОСТИ ИЗ РЕЗИДЕНЦИИ ДЕДА МОРОЗА</b>\n\n"
                    "Спасибо, что поделились своей новогодней мечтой! ❤️ "
                    "Сегодня я провёл розыгрыш и уже связался с победителем. "
                    "В этот раз подарок отправится другой семье, но ваше письмо останется "
                    "в моей волшебной книге добрых историй. Спасибо за участие и веру в чудеса!",
                    parse_mode="HTML",
                )
            notified += 1
        except Exception as exc:
            failed += 1
            logging.warning(
                "Contest result notification failed for %s: %s",
                entry["user_id"], str(exc)[:200]
            )
        await asyncio.sleep(0.06)

    return {
        "status": "drawn",
        "winner": winner,
        "notified": notified,
        "failed": failed,
        "total": len(entries),
        "draw_date": draw_date,
    }


async def daily_dispatch_loop(bot, db, admin_ids):
    last_sync = 0
    while True:
        try:
            now = _now()
            try:
                hour, minute = [int(x) for x in DAILY_MESSAGE_TIME.split(":", 1)]
            except Exception:
                hour, minute = 10, 0
            if (now.hour, now.minute) >= (hour, minute):
                await _deliver_daily(bot, db, now.date())
            if time.time() - last_sync > 900:
                await sync_pending_entries(db)
                last_sync = time.time()
            if now >= _parse_local(CONTEST_DRAW_AT):
                if _setting(db, "contest_empty_draw_checked", "0") != "1":
                    draw_result = await _perform_draw(bot, db)
                    if draw_result["status"] == "drawn":
                        winner = draw_result["winner"]
                        admin_text = (
                            "🏆 <b>АВТОМАТИЧЕСКИЙ РОЗЫГРЫШ ЗАВЕРШЁН</b>\n\n"
                            f"Победитель: @{html.escape(winner['username'] or 'без ника')}\n"
                            f"Город: {html.escape(winner['city'])}\n"
                            f"Подарок: {html.escape(winner['wish'])}\n"
                            f"Уведомлено: {draw_result['notified']} • Не доставлено: {draw_result['failed']}"
                        )
                        for admin_id in admin_ids:
                            try:
                                await bot.send_message(admin_id, admin_text, parse_mode="HTML")
                            except Exception:
                                logging.exception("Could not send automatic draw summary to admin %s", admin_id)
                    elif draw_result["status"] == "sync_pending":
                        if _setting(db, "contest_sync_warning_sent", "0") != "1":
                            _set_setting(db, "contest_sync_warning_sent", "1")
                            for admin_id in admin_ids:
                                try:
                                    await bot.send_message(
                                        admin_id,
                                        "⚠️ Автоматический розыгрыш ожидает синхронизации: "
                                        f"{draw_result['pending']} заявок ещё не подтверждены в Google Таблице. "
                                        "Проверьте /sheetcheck и /syncsheet."
                                    )
                                except Exception:
                                    logging.exception("Could not send pending-sync warning to admin %s", admin_id)
                    elif draw_result["status"] == "empty":
                        _set_setting(db, "contest_empty_draw_checked", "1")
                        for admin_id in admin_ids:
                            try:
                                await bot.send_message(
                                    admin_id,
                                    "📮 Наступила дата розыгрыша, но допущенных заявок нет. Победитель не выбран."
                                )
                            except Exception:
                                logging.exception("Could not send empty-draw notice to admin %s", admin_id)
        except Exception:
            logging.exception("Daily dispatch loop error")
        await asyncio.sleep(30)


def register_enhancements(dp, bot, db, admin_ids, is_admin):
    _ensure_schema(db)

    @dp.message(F.web_app_data)
    async def mini_app_action(message: Message, state: FSMContext):
        try:
            payload = json.loads(message.web_app_data.data or "{}")
            action = payload.get("action", "")
        except Exception:
            action = ""
        routes = {
            "predict": ("🎁 Предсказание", "menu:predict"),
            "postcards": ("🖼 Открытка", "menu:postcards"),
            "parents": ("💌 Почта родителей", "menu:parents"),
            "story": ("📖 Сказка", "menu:story"),
            "joke": ("😂 Шутка", "menu:joke"),
            "daily": ("🔔 Каждый день", "menu:daily"),
            "talk": ("🎙 Поговорить с Дедом Морозом", "menu:talk"),
            "letter": ("💌 Написать письмо", "menu:letter"),
            "surprise": ("🎁 Сюрприз дня", "menu:surprise"),
            "voices": ("🎭 Выбрать голос", "menu:voices"),
            "history": ("📚 История", "menu:history"),
            "profile": ("👤 Профиль", "menu:profile"),
        }
        if action not in routes:
            await message.answer("Не понял выбор. Открой резиденцию ещё раз через /start.")
            return
        label, callback_data = routes[action]
        await message.answer(
            "✨ <b>Выбор принят!</b> Нажми кнопку, чтобы продолжить.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=label, callback_data=callback_data)]
            ]),
        )

    @dp.callback_query(F.data == "menu:parents")
    async def parent_mail_start(callback: CallbackQuery, state: FSMContext):
        await callback.answer()
        await state.clear()
        if not _contest_is_open(db):
            text = (
                "🎁 <b>НОВОГОДНЯЯ МЕЧТА ДЛЯ РОДИТЕЛЕЙ</b>\n\n"
                "Хотите добавить немного новогоднего волшебства в свою семью? "
                "Дед Мороз готовит отдельную бесплатную акцию для совершеннолетних родителей и опекунов.\n\n"
                "Можно будет написать о своей мечте и указать желаемый подарок. "
                "Один участник получит именно тот подарок, который укажет в письме. "
                "Для заявки понадобятся только город и письмо — без адреса, телефона "
                "и личных данных ребёнка.\n\n"
                "📮 <b>Приём заявок пока не открыт.</b> Мы откроем форму после публикации "
                "полных правил и окончательной проверки таблицы заявок. Загляните сюда немного позже! ❤️"
            )
            if is_admin(callback.from_user.id):
                missing = []
                if not CONTEST_RULES_URL.startswith("https://"):
                    missing.append("CONTEST_RULES_URL — публичные HTTPS-правила")
                if not CONTEST_ORGANIZER:
                    missing.append("CONTEST_ORGANIZER — организатор")
                if not CONTEST_DELIVERY_AREA:
                    missing.append("CONTEST_DELIVERY_AREA — территория доставки")
                if not os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip():
                    missing.append("GOOGLE_SERVICE_ACCOUNT_JSON — ключ доступа к Google Sheets")
                if _setting(db, "contest_open", "0") != "1":
                    missing.append("после настройки запустить /opencontest")
                text += (
                    "\n\n⚙️ <b>Для администратора:</b>\n"
                    + ("\n".join("• " + html.escape(item) for item in missing) if missing else
                       "Настройки заполнены. Проверьте таблицу командой /sheetcheck, затем /opencontest.")
                )
            await callback.message.answer(
                text,
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="👨‍👩‍👧 Информация для родителей", callback_data="menu:parents_info")],
                    [InlineKeyboardButton(text="📣 Пригласить родителей", callback_data="menu:invite")],
                    [InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu:home")],
                ]),
            )
            return
        deadline = _parse_local(CONTEST_DEADLINE).strftime("%d.%m.%Y в %H:%M")
        draw_at = _parse_local(CONTEST_DRAW_AT).strftime("%d.%m.%Y в %H:%M")
        await callback.message.answer(
            "🎁 <b>ПОЧТА ДЕДА МОРОЗА: ПОДАРОК ДЛЯ ОДНОЙ СЕМЬИ</b>\n\n"
            "Приём заявок открыт! Если вы родитель или опекун и вам уже исполнилось 18 лет, "
            "расскажите Деду Морозу о своей новогодней мечте. Один победитель получит "
            "подарок, который сам укажет в письме. Участие бесплатное. ❤️\n\n"
            "📮 До: <b>" + deadline + "</b> (время Германии).\n"
            "🏆 Розыгрыш: <b>" + draw_at + "</b> (время Германии).\n"
            + f"Организатор: <b>{html.escape(CONTEST_ORGANIZER)}</b>. Территория доставки: <b>{html.escape(CONTEST_DELIVERY_AREA)}</b>.\n\n"
            + (f"📜 <a href=\"{CONTEST_RULES_URL}\">Полные правила и условия</a>\n\n" if CONTEST_RULES_URL else "")
            + "Для заявки нужны только город и письмо с конкретным подарком. "
            "Не указывайте имя ребёнка, адрес, телефон, школу и другие личные данные. "
            "Одна заявка от одного совершеннолетнего родителя/опекуна.",
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=_parent_mail_keyboard(),
        )

    @dp.callback_query(F.data == "parent:confirm")
    async def parent_confirm(callback: CallbackQuery, state: FSMContext):
        await callback.answer()
        if not _contest_is_open(db):
            await callback.message.answer("Приём заявок пока закрыт.")
            return
        await state.clear()
        await state.set_state(ParentContestForm.city)
        await callback.message.answer(
            "🏙 <b>В каком городе вы живёте?</b>\n\n"
            "Напишите только название города. Домашний адрес и индекс не нужны.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✖  ОТМЕНА", callback_data="parent:cancel")]
            ]),
        )

    @dp.callback_query(F.data == "parent:cancel")
    async def parent_cancel(callback: CallbackQuery, state: FSMContext):
        await callback.answer("Заявка отменена")
        await state.clear()
        await callback.message.answer(
            "Письмо пока оставим в чернильнице. Возвращайся, когда захочешь! 🎄",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🏠  ГЛАВНОЕ МЕНЮ", callback_data="menu:home")]
            ]),
        )

    async def handle_parent_city(message: Message, state: FSMContext, city_text: str):
        city = (city_text or "").strip()
        blocked = re.search(r"\d|@|\b(strasse|straße|street|road|hausnummer|wohnung|postcode|postleitzahl|zip)\b", city, re.I)
        if not 2 <= len(city) <= 70 or blocked:
            await message.answer("Напишите только название города — без улицы, адреса, индекса и телефона.")
            return
        await state.update_data(parent_city=city)
        await state.set_state(ParentContestForm.letter)
        await message.answer(
            "✉️ <b>Теперь напишите письмо Деду Морозу</b>\n\n"
            "Одним сообщением расскажите о своей новогодней мечте и обязательно укажите "
            "конкретный подарок. Чтобы я легко его нашёл в письме, начните первую строку так:\n"
            "<code>Подарок: велосипед</code>\n\n"
            "А ниже напишите всё, что хотите сказать Дедушке Морозу. "
            "Не указывайте имя ребёнка, адрес, телефон или школу. Можно написать или надиктовать.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✖ Отмена", callback_data="parent:cancel")]
            ]),
        )

    async def handle_parent_letter(message: Message, state: FSMContext, letter_text: str):
        letter = (letter_text or "").strip()
        if len(letter) < 12:
            await message.answer("Письмо получилось совсем коротким. Напишите хотя бы пару предложений и укажите подарок первой строкой.")
            return
        first_line = letter.splitlines()[0].strip()
        if not re.match(r"^подарок\s*:\s*\S.{1,100}$", first_line, re.I):
            await message.answer(
                "🎁 Чтобы подарок точно попал в таблицу, начните письмо с отдельной первой строки в формате:\n"
                "<code>Подарок: велосипед</code>\n\n"
                "Затем с новой строки напишите само письмо. Можно надиктовать голосом.",
                parse_mode="HTML",
            )
            return
        if len(letter) > 1600:
            await message.answer("Письмо слишком длинное. Пожалуйста, сократите его до 1600 символов.")
            return
        if re.search(r"(?:\+?\d[\d\s().-]{7,}\d|\b\d{5}\b)", letter):
            await message.answer("Пожалуйста, удалите из письма телефоны, адреса и почтовые индексы. Для участия они не нужны.")
            return
        data = await state.get_data()
        user = message.from_user
        created = _local_iso(_now())
        wish = _extract_wish(letter)
        try:
            cursor = db.execute(
                """INSERT INTO parent_entries
                   (user_id,username,first_name,city,wish,letter,created_at,adult_confirmed,status)
                   VALUES(?,?,?,?,?,?,?,1,'eligible')""",
                (
                    user.id, "", "",
                    data.get("parent_city", ""), wish, letter, created,
                ),
            )
            db.commit()
            entry_id = cursor.lastrowid
        except sqlite3.IntegrityError:
            await state.clear()
            await message.answer(
                "🎅 Ваше письмо уже зарегистрировано! Одна заявка от одного Telegram-аккаунта. "
                "Спасибо, что участвуете!",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu:home")]
                ]),
            )
            return

        await state.clear()
        synced = await _sync_entry(db, entry_id)
        if synced:
            confirmation = (
                "🎅 <b>ВАШЕ ПИСЬМО ПОЛУЧЕНО И ЗАРЕГИСТРИРОВАНО!</b>\n\n"
                "Я бережно записал вашу мечту в волшебную книгу, а заявка уже появилась "
                "в Google Таблице организатора. 🎁\n\n"
                "Результат розыгрыша будет отправлен вам сюда в Telegram в указанную "
                "в правилах дату. Спасибо за доверие и новогоднее настроение! ❤️"
            )
        else:
            confirmation = (
                "📨 <b>ПИСЬМО ПОЛУЧЕНО, НО ЗАПИСЬ В ТАБЛИЦУ ЕЩЁ НЕ ПОДТВЕРЖДЕНА</b>\n\n"
                "Я сохранил письмо в резервной очереди резиденции и повторю отправку "
                "в Google Таблицу автоматически. Пока запись в таблице не подтверждена, "
                "участие в розыгрыше не считается зарегистрированным. Пожалуйста, не отправляйте "
                "вторую заявку — одна заявка на аккаунт. ❤️"
            )
            for admin_id in admin_ids:
                try:
                    await bot.send_message(
                        admin_id,
                        "⚠️ <b>Заявка родителя ожидает Google Sheets</b>\n"
                        f"ID записи: <code>{entry_id}</code>\n"
                        "Проверьте /sheetcheck и затем выполните /syncsheet.",
                        parse_mode="HTML",
                    )
                except Exception:
                    logging.exception("Could not notify admin %s about pending parent sheet sync", admin_id)
        await message.answer(
            confirmation,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🎄 В резиденцию", callback_data="menu:home")]
            ]),
        )
        try:
            from bot import send_character_voice
            await send_character_voice(
                message,
                "Хо-хо-хо! Ваше письмо получено. Я бережно записал вашу мечту в волшебную книгу. "
                "Спасибо за доверие и новогоднее настроение!",
                caption="🎅 Голосовое подтверждение от Деда Мороза. Голос создан с помощью ИИ.",
                user_id=user.id,
                filename="ded-moroz-parent-mail-confirmation.mp3",
            )
        except Exception as exc:
            logging.warning("Could not voice parent-mail confirmation: %s", str(exc)[:180])

    @dp.message(ParentContestForm.city, F.text)
    async def parent_city(message: Message, state: FSMContext):
        await handle_parent_city(message, state, message.text or "")

    @dp.message(ParentContestForm.letter, F.text)
    async def parent_letter(message: Message, state: FSMContext):
        await handle_parent_letter(message, state, message.text or "")

    @dp.message(F.document)
    @dp.message(F.audio)
    @dp.message(F.voice)
    async def parent_voice_message(message: Message, state: FSMContext):
        current_state = await state.get_state()
        if current_state not in {ParentContestForm.city.state, ParentContestForm.letter.state}:
            raise SkipHandler
        if not has_openai() or not provider_transcribe_audio:
            await message.answer("Голосовая запись недоступна: администратору нужно подключить OPENAI_API_KEY.")
            return
        media = message.voice or message.audio or message.document
        if media is None:
            raise SkipHandler
        if message.document:
            extension = Path(message.document.file_name or "").suffix.lower()
            mime_type = (message.document.mime_type or "").lower()
            if not mime_type.startswith("audio/") and extension not in {
                ".flac", ".mp3", ".mp4", ".mpeg", ".mpga",
                ".m4a", ".ogg", ".wav", ".webm",
            }:
                raise SkipHandler
        if getattr(media, "file_size", None) and media.file_size > 20 * 1024 * 1024:
            await message.answer("Аудиозапись больше 20 МБ. Отправьте более короткую запись.")
            return
        status = await message.answer("🎧 Слушаю вашу запись…")
        try:
            telegram_file = await bot.get_file(media.file_id)
            downloaded = await bot.download_file(telegram_file.file_path)
            audio_data = downloaded.read()
            if not audio_data:
                raise RuntimeError("Пустая аудиозапись")
            if message.voice:
                filename, content_type = "parent-voice.ogg", "audio/ogg"
            else:
                filename = getattr(media, "file_name", None) or Path(telegram_file.file_path).name or "parent-audio.ogg"
                content_type = getattr(media, "mime_type", None) or "audio/mpeg"
            transcript, model = await provider_transcribe_audio(audio_data, filename, content_type)
            if not transcript.strip():
                raise RuntimeError("Не удалось распознать речь")
            try:
                await status.delete()
            except Exception:
                pass
            logging.info("Parent form voice transcribed for user %s using %s", message.from_user.id, model)
            if current_state == ParentContestForm.city.state:
                await handle_parent_city(message, state, transcript[:70])
            else:
                await handle_parent_letter(message, state, transcript[:1600])
        except Exception as exc:
            logging.exception("Parent form voice transcription failed for user %s", message.from_user.id)
            try:
                await status.edit_text(
                    "🌨 Не удалось распознать запись. Попробуйте ещё раз или напишите текстом."
                )
            except Exception:
                await message.answer("🌨 Не удалось распознать запись. Попробуйте написать текстом.")

    @dp.callback_query(F.data == "menu:daily")
    async def daily_menu(callback: CallbackQuery):
        await callback.answer()
        row = db.execute(
            "SELECT enabled,voice_enabled FROM daily_subscriptions WHERE user_id=?",
            (callback.from_user.id,),
        ).fetchone()
        enabled = bool(row["enabled"]) if row else False
        voice = bool(row["voice_enabled"]) if row else False
        await callback.message.answer(
            "🔔 <b>ЕЖЕДНЕВНАЯ ПОЧТА ДЕДА МОРОЗА</b>\n\n"
            "Каждое утро в 10:00 по времени Германии я могу присылать новое послание, "
            "шутку, маленькую сказку и точный обратный отсчёт до Нового года. "
            "Голосовое сообщение можно включить отдельно.\n\n"
            f"Текстовые послания: <b>{'включены' if enabled else 'выключены'}</b>\n"
            f"Голосовые послания: <b>{'включены' if voice else 'выключены'}</b>\n\n"
            "Подписку можно отключить в любой момент.",
            parse_mode="HTML",
            reply_markup=_daily_keyboard(db, callback.from_user.id),
        )
        try:
            from bot import send_character_voice
            await send_character_voice(
                callback.message,
                "Каждое утро в десять часов по времени Германии я могу присылать тебе новое послание, "
                "шутку и маленькую сказку. Голосовые послания можно включить отдельно.",
                caption="🔔 Объяснение ежедневной почты от Деда Мороза. Голос создан с помощью ИИ.",
                user_id=callback.from_user.id,
                filename="ded-moroz-daily-info.mp3",
            )
        except Exception as exc:
            logging.warning("Could not voice daily menu for %s: %s", callback.from_user.id, str(exc)[:180])

    @dp.callback_query(F.data == "daily:on")
    async def daily_on(callback: CallbackQuery):
        await callback.answer("Ежедневные послания включены")
        db.execute(
            """INSERT INTO daily_subscriptions(user_id,enabled,voice_enabled,updated_at)
               VALUES(?,1,0,?) ON CONFLICT(user_id) DO UPDATE SET enabled=1,updated_at=excluded.updated_at""",
            (callback.from_user.id, _local_iso(_now())),
        )
        db.commit()
        await callback.message.edit_reply_markup(reply_markup=_daily_keyboard(db, callback.from_user.id))

    @dp.callback_query(F.data == "daily:off")
    async def daily_off(callback: CallbackQuery):
        await callback.answer("Ежедневные послания отключены")
        db.execute(
            """INSERT INTO daily_subscriptions(user_id,enabled,voice_enabled,updated_at)
               VALUES(?,0,0,?) ON CONFLICT(user_id) DO UPDATE SET enabled=0,voice_enabled=0,updated_at=excluded.updated_at""",
            (callback.from_user.id, _local_iso(_now())),
        )
        db.commit()
        await callback.message.edit_reply_markup(reply_markup=_daily_keyboard(db, callback.from_user.id))

    @dp.callback_query(F.data == "daily:voice:on")
    async def daily_voice_on(callback: CallbackQuery):
        await callback.answer("Голосовые послания включены")
        db.execute(
            """INSERT INTO daily_subscriptions(user_id,enabled,voice_enabled,updated_at)
               VALUES(?,1,1,?) ON CONFLICT(user_id) DO UPDATE SET enabled=1,voice_enabled=1,updated_at=excluded.updated_at""",
            (callback.from_user.id, _local_iso(_now())),
        )
        db.commit()
        await callback.message.edit_reply_markup(reply_markup=_daily_keyboard(db, callback.from_user.id))

    @dp.callback_query(F.data == "daily:voice:off")
    async def daily_voice_off(callback: CallbackQuery):
        await callback.answer("Голосовые послания отключены")
        db.execute(
            "UPDATE daily_subscriptions SET voice_enabled=0,updated_at=? WHERE user_id=?",
            (_local_iso(_now()), callback.from_user.id),
        )
        db.commit()
        await callback.message.edit_reply_markup(reply_markup=_daily_keyboard(db, callback.from_user.id))

    @dp.callback_query(F.data == "menu:story")
    async def daily_story(callback: CallbackQuery):
        await callback.answer()
        await _send_generated_fun(
            callback.message, "story", "", user_id=callback.from_user.id
        )

    @dp.callback_query(F.data == "menu:joke")
    async def daily_joke(callback: CallbackQuery):
        await callback.answer()
        await _send_generated_fun(
            callback.message, "joke", "", user_id=callback.from_user.id
        )

    @dp.message(Command("conteststats"))
    async def contest_stats(message: Message):
        if not is_admin(message.from_user.id):
            return
        total = db.execute("SELECT COUNT(*) n FROM parent_entries").fetchone()["n"]
        synced = db.execute("SELECT COUNT(*) n FROM parent_entries WHERE sheet_synced=1").fetchone()["n"]
        pending = total - synced
        eligible = db.execute("SELECT COUNT(*) n FROM parent_entries WHERE status='eligible' AND sheet_synced=1").fetchone()["n"]
        draw = db.execute("SELECT COUNT(*) n FROM contest_draws").fetchone()["n"]
        await message.answer(
            "📊 <b>ПОЧТА ДЕДА МОРОЗА — СТАТИСТИКА</b>\n\n"
            f"Всего сохранено заявок: <b>{total}</b>\n"
            f"Подтверждено в Google Sheets: <b>{synced}</b>\n"
            f"Ожидают записи в таблицу: <b>{pending}</b>\n"
            f"Допущено к розыгрышу (есть в таблице): <b>{eligible}</b>\n"
            f"Розыгрышей проведено: <b>{draw}</b>\n"
            f"Google Sheets ID: <code>{html.escape(SHEET_ID or 'не задан')}</code>\n"
            f"Ключ сервисного аккаунта: <b>{'указан' if os.getenv('GOOGLE_SERVICE_ACCOUNT_JSON') else 'не указан'}</b>\n\n"
            "Если есть ожидающие записи: выполните /sheetcheck, затем /syncsheet.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text="📊 Открыть таблицу заявок",
                    url=f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit",
                )]
            ]) if SHEET_ID else None,
        )

    @dp.message(Command("opencontest"))
    async def open_contest(message: Message):
        if not is_admin(message.from_user.id):
            return
        if not (CONTEST_RULES_URL.startswith("https://") and CONTEST_ORGANIZER and CONTEST_DELIVERY_AREA and SHEET_ID and os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")):
            await message.answer(
                "Перед открытием акции добавь в Railway Variables:\n"
                "<code>CONTEST_RULES_URL</code> — публичная HTTPS-страница полных правил;\n"
                "<code>CONTEST_ORGANIZER</code> — имя/название организатора;\n"
                "<code>CONTEST_DELIVERY_AREA</code> — территория доставки подарка;\n"
                "<code>GOOGLE_SHEET_ID</code> — ID таблицы;\n"
                "<code>GOOGLE_SERVICE_ACCOUNT_JSON</code> — JSON-ключ сервисного аккаунта.\n\n"
                "Также поделись Google-таблицей с email сервисного аккаунта как с редактором. "
                "Пока все пункты не готовы, приём заявок не открываю.",
                parse_mode="HTML",
            )
            return
        try:
            headers = await asyncio.to_thread(_verify_google_sheet)
        except Exception as exc:
            await message.answer(
                "Не удалось проверить Google-таблицу. Проверь, что сервисный аккаунт добавлен "
                "в таблицу как редактор и заголовки листа «Заявки» не менялись.\n\n"
                f"Техническая ошибка: <code>{html.escape(str(exc)[:300])}</code>",
                parse_mode="HTML",
            )
            return
        _set_setting(db, "contest_open", "1")
        await message.answer(
            "🎄 Приём заявок открыт! Google Sheets проверена, все 10 колонок на месте. "
            "Проверь полные правила и территорию доставки перед публичным приглашением участников."
        )

    @dp.message(Command("contestdraft"))
    async def contest_draft(message: Message):
        if not is_admin(message.from_user.id):
            return
        draft = (
            "ПРАВИЛА АКЦИИ «ИСПОЛНИ НОВОГОДНЮЮ МЕЧТУ — ДЕД МОРОЗ 2027»\n\n"
            "Организатор: [указать полное имя или юридическое наименование и контакты].\n"
            "Участие: бесплатно, для совершеннолетних родителей/опекунов, одна заявка на Telegram-аккаунт.\n"
            "Срок подачи: до 24.12.2026 23:59 по времени Europe/Berlin.\n"
            "Выбор победителя: 25.12.2026 в 10:00 по времени Europe/Berlin, случайным образом среди допущенных заявок.\n"
            "Приз: один подарок, который победитель указал в письме. Фиксированный денежный лимит не устанавливается. "
            "Подарок должен быть законным к приобретению и доставке в указанную территорию. Если он недоступен, "
            "организатор заранее согласует с победителем альтернативу.\n"
            "Территория доставки: [указать страны/регионы].\n"
            "Данные: Telegram username/ID, город, желаемый подарок и текст письма используются для регистрации, "
            "проверки заявки, выбора и уведомления победителя; адрес доставки запрашивается только у победителя.\n"
            "Конфиденциальность: [ссылка на политику конфиденциальности и контакт для запросов об удалении данных].\n"
            "Способ уведомления: личное сообщение победителю в Telegram 25.12.2026.\n"
            "Акция не спонсируется и не администрируется Telegram."
        )
        await message.answer(
            "<b>Черновик правил для проверки и публикации</b>\n\n"
            + html.escape(draft),
            parse_mode="HTML",
        )

    @dp.message(Command("sheetcheck"))
    async def sheet_check(message: Message):
        if not is_admin(message.from_user.id):
            return
        try:
            headers = await asyncio.to_thread(_verify_google_sheet)
            await message.answer(
                "✅ Google Sheets доступна. Заголовки листа «Заявки» проверены.\n"
                f"Колонок: <b>{len(headers)}</b>.",
                parse_mode="HTML",
            )
        except Exception as exc:
            await message.answer(
                "❌ Не удалось подключиться к Google Sheets. Проверь GOOGLE_SHEET_ID, "
                "GOOGLE_SERVICE_ACCOUNT_JSON и доступ сервисного аккаунта.\n\n"
                f"<code>{html.escape(str(exc)[:350])}</code>",
                parse_mode="HTML",
            )

    @dp.message(Command("syncsheet"))
    async def sheet_sync(message: Message):
        if not is_admin(message.from_user.id):
            return
        await sync_pending_entries(db)
        total = db.execute("SELECT COUNT(*) AS n FROM parent_entries").fetchone()["n"]
        synced = db.execute("SELECT COUNT(*) AS n FROM parent_entries WHERE sheet_synced=1").fetchone()["n"]
        await message.answer(
            f"🔄 Синхронизация завершена. В таблице: <b>{synced}</b> из <b>{total}</b> заявок.",
            parse_mode="HTML",
        )

    @dp.message(Command("closecontest"))
    async def close_contest(message: Message):
        if not is_admin(message.from_user.id):
            return
        _set_setting(db, "contest_open", "0")
        await message.answer("📮 Приём новых заявок закрыт.")

    @dp.message(Command("drawwinner"))
    async def draw_winner(message: Message):
        if not is_admin(message.from_user.id):
            return
        await sync_pending_entries(db)
        result = await _perform_draw(bot, db)
        if result["status"] == "sync_pending":
            await message.answer(
                "⏳ Розыгрыш пока не проведён: <b>"
                + str(result["pending"])
                + " заявок ещё не подтверждены в Google Таблице.</b>\n"
                "Проверьте /sheetcheck и /syncsheet. Повторная попытка будет безопасной.",
                parse_mode="HTML",
            )
            return
        if result["status"] == "already_drawn":
            winner = result["winner"]
            await message.answer(
                f"🏆 Победитель уже выбран: <code>{winner['winner_user_id']}</code>. Повторный розыгрыш заблокирован.",
                parse_mode="HTML",
            )
            return
        if result["status"] == "not_due":
            await message.answer(
                f"Автоматический розыгрыш состоится не раньше "
                f"{result['draw_at'].strftime('%d.%m.%Y %H:%M')} ({TZ_NAME})."
            )
            return
        if result["status"] == "still_open":
            await message.answer("Сначала закрой приём заявок командой /closecontest.")
            return
        if result["status"] == "empty":
            await message.answer("Пока нет допущенных заявок — победителя выбрать нельзя.")
            return
        winner = result["winner"]
        await message.answer(
            "🏆 <b>ПОБЕДИТЕЛЬ ВЫБРАН</b>\n\n"
            f"Telegram ID: <code>{winner['user_id']}</code>\n"
            f"Ник: @{html.escape(winner['username'] or 'не указан')}\n"
            f"Город: {html.escape(winner['city'])}\n"
            f"Подарок: {html.escape(winner['wish'])}\n\n"
            f"Уведомлено участников: <b>{result['notified']}</b> • Не доставлено: <b>{result['failed']}</b>\n\n"
            "Результаты отправлены участникам. Свяжись с победителем для согласования доставки.",
            parse_mode="HTML",
        )

    @dp.message(Command("dailytest"))
    async def daily_test(message: Message):
        if not is_admin(message.from_user.id):
            return
        content = await _daily_content_for(db, _now().date())
        days_left = max(0, (date(2027, 1, 1) - _now().date()).days)
        await message.answer(
            f"🎅 <b>ТЕСТ ЕЖЕДНЕВНОГО ПОСЛАНИЯ</b>\n\n"
            f"До Нового года осталось {days_left} {_days_word(days_left)}.\n\n{content}",
            parse_mode="HTML",
        )

    # Start the background delivery loop once per process.
    asyncio.create_task(daily_dispatch_loop(bot, db, admin_ids))


async def _send_generated_fun(message, kind, first_name="", user_id=None):
    if kind == "story":
        heroes = [
            "эльф Тимка", "оленёнок Руди", "снеговик Пухлик",
            "пингвин Филя", "маленькая звёздочка", "зайчонок Снежок",
            "полярная сова Уля", "медвежонок Топа",
        ]
        treasures = [
            "серебряную снежинку", "волшебный мандарин", "крошечный фонарик",
            "потерянную пуговицу от шубы Деда Мороза", "карту тайных тропинок",
            "звёздный колокольчик", "письмо без обратного адреса",
        ]
        surprises = [
            "оказалось, что это приглашение на бал снежинок",
            "подарок ожил и попросил научить его смеяться",
            "внутри лежал билет на самое доброе приключение зимы",
            "снег вокруг засиял, и все услышали тихую праздничную музыку",
            "находка помогла помирить двух друзей, которые давно не разговаривали",
            "Дед Мороз улыбнулся и назначил героя главным хранителем хорошего настроения",
        ]
        endings = [
            "С тех пор герой каждый день находил повод сделать кому-нибудь доброе дело.",
            "А наутро у порога появился маленький подарок с надписью: «Чудеса любят тех, кто ими делится».",
            "И даже самые занятые эльфы в тот вечер нашли время для горячего какао и дружного смеха.",
            "Снегурочка записала эту историю в большую книгу зимних чудес.",
            "А самое главное чудо оказалось простым: рядом были друзья, готовые помочь.",
        ]
        hero = random.choice(heroes)
        treasure = random.choice(treasures)
        surprise = random.choice(surprises)
        ending = random.choice(endings)
        answer = (
            f"Однажды {hero} нашёл {treasure}. Он отправился через заснеженный лес, "
            f"чтобы узнать, кому принадлежит находка. По дороге он встретил новых друзей, "
            f"и вместе они разгадали маленькую загадку. Вдруг {surprise}. {ending}"
        )
        title = "📖 <b>НОВАЯ СКАЗКА ОТ ДЕДА МОРОЗА</b>"
    else:
        jokes = [
            "Почему олень не пользуется навигатором? Потому что он и так всегда знает, где север! 🦌",
            "Эльф сказал, что работает удалённо. Теперь он прячется в самой удалённой части мастерской. 😂",
            "Дед Мороз спросил снеговика, как дела. Тот ответил: «Пока держусь, но дедлайны тают!» ☃️",
            "Почему ёлка такая спокойная? У неё все проблемы уже украшены гирляндой. 🎄",
            "Олень купил умные часы, но они весь день показывали: «Пора жевать морковку».",
            "Эльф хотел стать невидимкой, но забыл снять блестящие ботинки. ✨",
            "Снегурочка спросила, кто съел все пряники. В ответ из-за мешка послышалось громкое «Хо-хо-хо!»",
            "Почему снежинка не спорит? Она всегда старается сохранять хладнокровие. ❄️",
            "У Деда Мороза спросили, есть ли у него план Б. Он ответил: «Конечно, Б — это бублики!»",
            "Снеговик записался на танцы. Теперь у него отличное настроение и немного меньше пуговиц.",
            "Мой эльф так быстро упаковывает подарки, что однажды завернул сам себя. 🎁",
            "Почему мандарин стал начальником? У него был отличный цитрусовый авторитет. 🍊",
        ]
        answer = random.choice(jokes)
        title = "😂 <b>ШУТКА ОТ ДЕДА МОРОЗА</b>"
    await message.answer(
        title + "\n\n" + html.escape(answer) + "\n\n<i>Твой Дед Мороз 🎅</i>",
        parse_mode="HTML",
    )
    if generate_voice_mp3 and has_openai():
        try:
            # Import at call time: bot.py registers this extension after its own
            # helpers are defined, so the selected character voice is available.
            from bot import send_character_voice
            await send_character_voice(
                message,
                answer[:1400],
                caption=(
                    "📖 Сказку рассказывает Дед Мороз. Голос создан с помощью ИИ."
                    if kind == "story"
                    else "😂 Шутку рассказывает Дед Мороз. Голос создан с помощью ИИ."
                ),
                user_id=user_id,
                filename=f"ded-moroz-{kind}.mp3",
            )
        except Exception as exc:
            logging.warning("Could not voice a %s for the user: %s", kind, str(exc)[:200])
