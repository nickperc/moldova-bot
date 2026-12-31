"""/newyear — отсчёт и поздравление с Новым годом по очереди в трёх городах."""
import asyncio
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, ChatMigrated, Forbidden, RetryAfter, TelegramError
from telegram.ext import Application, ContextTypes

from .. import storage
from ..timeutil import CHISINAU_TZ

logger = logging.getLogger(__name__)

KIND = "newyear"                    # вид подписки в таблицах alert_subs и alert_sent
VIDEO_DIR = Path(__file__).resolve().parent.parent / "assets" / "newyear"

INTRO = timedelta(seconds=90)       # за сколько до полуночи «Внимание, внимание!»
WAKE = INTRO + timedelta(seconds=15)    # запас на запуск задачи
LATE = timedelta(minutes=10)        # после перезапуска бота ещё можно поздравить
VIDEO_PAUSE = 12                    # секунд между роликами: дать досмотреть и не упереться в лимит
TEST_INTRO = timedelta(seconds=66)

# Telegram пускает в группу около 20 сообщений в минуту, поэтому каждую секунду — только последние десять
DIGITS = {60: "6️⃣0️⃣", 50: "5️⃣0️⃣", 40: "4️⃣0️⃣", 30: "3️⃣0️⃣", 20: "2️⃣0️⃣",
          10: "🔟", 9: "9️⃣", 8: "8️⃣", 7: "7️⃣", 6: "6️⃣", 5: "5️⃣", 4: "4️⃣", 3: "3️⃣", 2: "2️⃣", 1: "1️⃣"}


@dataclass(frozen=True)
class City:
    name: str
    where: str
    flag: str
    tz: ZoneInfo
    greetings: tuple[tuple[str, str, str], ...]     # (кого поздравляем, пожелание, ролик)


CITIES = {
    "abu_dhabi": City("Абу-Даби", "в Абу-Даби", "🇦🇪", ZoneInfo("Asia/Dubai"),
                      (("Абу-Даби", "Пусть год будет тёплым, как пустыня, и ярким, как огни Корниша! 🌴✨", "abu_dhabi"),)),
    "istanbul": City("Стамбул", "в Стамбуле", "🇹🇷", ZoneInfo("Europe/Istanbul"),
                     (("Стамбул", "Пусть удача течёт к вам, как Босфор, а чай всегда будет горячим! 🌉🫖", "istanbul"),)),
    "chisinau": City("Кишинёв и Чишмикиой", "в Кишинёве и Чишмикиое", "🇲🇩", CHISINAU_TZ, (
        ("Кишинёв", "Пусть в доме будет тепло, на столе — вино, а рядом — друзья! 🍷🎄\nLa mulți ani!", "chisinau"),
        ("Чишмикиой", "Пусть год будет щедрым, как буджакская земля, а дом — полным гостей! 🌾🍇", "cismichioi"),
    )),
}

_testing: set[int] = set()          # чаты, где проверка уже идёт


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def next_midnight(city: City, now: datetime) -> datetime:
    """Ближайший Новый год в городе; первые минуты после полуночи — ещё нынешний."""
    year = (now - LATE).astimezone(city.tz).year + 1
    return datetime(year, 1, 1, tzinfo=city.tz)


async def _sleep_until(moment: datetime) -> None:
    await asyncio.sleep(max(0.0, (moment - _utcnow()).total_seconds()))


async def _send_video(bot: Bot, chat_id: int, thread_id: int | None, key: str) -> None:
    """Файл загружаем один раз, дальше Telegram отдаёт его по file_id мгновенно."""
    path = VIDEO_DIR / f"{key}.mp4"
    size = path.stat().st_size
    state_key = f"newyear_video:{key}"
    options = {"message_thread_id": thread_id, "supports_streaming": True, "width": 720, "height": 720, "duration": 11,
               "caption": "🔊 Включи звук!"}
    saved = storage.get_state(state_key)
    if saved.get("size") == size:
        try:
            await bot.send_video(chat_id, saved["file_id"], **options)
            return
        except BadRequest as e:
            logger.info(f"New Year: saved video {key} rejected, uploading again: {e}")
    message = await bot.send_video(chat_id, path, read_timeout=60, write_timeout=60, **options)
    if message.video:
        storage.set_state(state_key, {"size": size, "file_id": message.video.file_id})


async def celebrate(
    bot: Bot, chat_id: int, key: str, midnight: datetime, year: int, thread_id: int | None = None, test: bool = False,
) -> None:
    """Всё представление в одном чате. Время сверяем с часами, поэтому отсчёт не отстаёт."""
    city = CITIES[key]
    if _utcnow() < midnight - timedelta(seconds=max(DIGITS) + 1):
        await bot.send_message(
            chat_id,
            ("🧪 <i>Проверка</i>\n\n" if test else "")
            + "🚨📢 <b>ВНИМАНИЕ, ВНИМАНИЕ!</b> 📢🚨\n\n"
            f"✨ Скоро Новый год {city.where}! {city.flag}\n"
            "🥂 Наполняйте бокалы и загадывайте желание…",
            parse_mode="HTML", message_thread_id=thread_id,
        )

    # Отсчёт — одно сообщение, которое меняется на глазах: одиночные эмодзи Telegram рисует крупно
    countdown = None
    for number, digit in DIGITS.items():
        moment = midnight - timedelta(seconds=number)
        if _utcnow() > moment + timedelta(seconds=0.8):
            continue            # опоздали — догоняем
        await _sleep_until(moment)
        try:
            if countdown is None:
                countdown = await bot.send_message(chat_id, digit, message_thread_id=thread_id)
            else:
                await bot.edit_message_text(digit, chat_id=chat_id, message_id=countdown.message_id)
        except (Forbidden, ChatMigrated):
            raise
        except TelegramError as e:
            logger.warning(f"New Year: digit {number} skipped in {chat_id}: {type(e).__name__}: {e}")

    await _sleep_until(midnight)
    for name, wish, _ in city.greetings:
        greeting = (
            f"🎆🎇🎆🎇🎆🎇🎆🎇\n\n"
            f"🎉 <b>С НОВЫМ ГОДОМ, {name.upper()}!</b> {city.flag}\n"
            f"🥳 <b>Встречаем {year}!</b> 🥳\n\n"
            f"{wish}\n\n"
            f"🎊🎉🎊🎉🎊🎉🎊🎉"
        )
        try:
            await bot.send_message(chat_id, greeting, parse_mode="HTML", message_thread_id=thread_id)
        except RetryAfter as e:     # упёрлись в лимит: лучше поздравить чуть позже, чем никак
            wait = e.retry_after
            await asyncio.sleep((wait.total_seconds() if isinstance(wait, timedelta) else wait) + 1)
            await bot.send_message(chat_id, greeting, parse_mode="HTML", message_thread_id=thread_id)
    # Поздравление уже в чате: сбой украшений его не испортит
    try:
        if countdown:
            await bot.edit_message_text("🎆", chat_id=chat_id, message_id=countdown.message_id)
    except TelegramError as e:
        logger.warning(f"New Year: fireworks emoji failed in {chat_id}: {e}")
    for number, (_, _, video) in enumerate(city.greetings):
        if number:
            await asyncio.sleep(VIDEO_PAUSE)
        try:
            await _send_video(bot, chat_id, thread_id, video)
        except (TelegramError, OSError, sqlite3.Error) as e:
            logger.warning(f"New Year: video {video} failed in {chat_id}: {type(e).__name__}: {e}")
    try:
        await bot.send_message(chat_id, "🎉", message_thread_id=thread_id)
    except TelegramError as e:
        logger.warning(f"New Year: confetti failed in {chat_id}: {e}")


async def _celebrate_once(bot: Bot, chat_id: int, key: str, midnight: datetime) -> None:
    """Настоящее поздравление: один раз на чат, город и год."""
    sent_key = f"{key}:{midnight.year}"
    try:
        if storage.alert_was_sent(chat_id, KIND, sent_key):
            return
        # Отмечаем заранее: повтор после перезапуска хуже, чем пропуск
        storage.mark_alert_sent(chat_id, KIND, sent_key)
        await celebrate(bot, chat_id, key, midnight, midnight.year)
    except ChatMigrated as e:
        storage.migrate_chat(chat_id, e.new_chat_id)
        await celebrate(bot, e.new_chat_id, key, midnight, midnight.year)
    except Forbidden:               # бота удалили из чата
        storage.remove_alert_chat(chat_id)


async def check_new_year(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Каждый вечер перед полуночью города (город — в context.job.data)."""
    key = context.job.data
    now = _utcnow()
    midnight = next_midnight(CITIES[key], now)
    if not midnight - WAKE - timedelta(seconds=5) <= now <= midnight + LATE:
        return
    await _sleep_until(midnight - INTRO)
    chats = [chat_id for chat_id, _ in storage.alert_chats(KIND)]
    logger.info(f"🎆 New Year {key}: {len(chats)} chats")
    results = await asyncio.gather(
        *(_celebrate_once(context.bot, chat_id, key, midnight) for chat_id in chats), return_exceptions=True
    )
    for chat_id, result in zip(chats, results):
        if isinstance(result, Exception):
            logger.error(f"New Year {key} failed in {chat_id}: {type(result).__name__}: {result}")


def schedule(app: Application) -> None:
    for key, city in CITIES.items():
        wake = (datetime(2000, 1, 1) - WAKE).time()     # 23:58:15
        options = {"data": key, "job_kwargs": {"misfire_grace_time": 60}}
        app.job_queue.run_daily(
            check_new_year, time=time(wake.hour, wake.minute, wake.second, tzinfo=city.tz), name=f"newyear_{key}", **options
        )
        # Бот мог перезапуститься прямо перед полуночью
        app.job_queue.run_once(check_new_year, when=1, name=f"newyear_{key}_startup", **options)


# ── Команда ───────────────────────────────────────────────────────────────────

def _menu(chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
    enabled = KIND in storage.chat_alerts(chat_id)
    now = _utcnow()
    lines = []
    for city in CITIES.values():
        local = next_midnight(city, now).astimezone(CHISINAU_TZ)
        lines.append(f"{city.flag} {city.name} — {local:%d.%m.%Y в %H:%M}")
    text = (
        "🎆 <b>Новогоднее поздравление</b>\n\n"
        + "\n".join(lines)
        + "\n<i>Время кишинёвское</i>\n\n"
        + ("✅ <b>Включено:</b> поздравления придут в этот чат." if enabled
           else "⬜ <b>Выключено:</b> нажми «Включить», чтобы поздравления пришли в этот чат.")
        + "\n\n🧪 Кнопки проверки сразу показывают всё представление в этом чате, это займёт около полутора минут."
    )
    rows = [[InlineKeyboardButton("🔕 Выключить" if enabled else "🔔 Включить", callback_data="newyear:toggle")]]
    rows += [[InlineKeyboardButton(f"🧪 Проверить: {c.name}", callback_data=f"newyear:test:{k}")] for k, c in CITIES.items()]
    return text, InlineKeyboardMarkup(rows)


async def newyear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/newyear — расписание, включение и проверка."""
    try:
        text, keyboard = _menu(update.effective_chat.id)
    except sqlite3.Error as e:
        logger.error(f"New Year DB error: {type(e).__name__}: {e}")
        await update.message.reply_text("⚠️ Не удалось обратиться к базе. Попробуй позже!")
        return
    await update.message.reply_html(text, reply_markup=keyboard)


async def _run_test(context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id, thread_id, key = context.job.data
    try:
        now = _utcnow()
        await celebrate(
            context.bot, chat_id, key, now + TEST_INTRO, next_midnight(CITIES[key], now).year, thread_id, test=True
        )
    except TelegramError as e:
        logger.warning(f"New Year test failed in {chat_id}: {type(e).__name__}: {e}")
    finally:
        _testing.discard(chat_id)


async def newyear_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопки: newyear:toggle и newyear:test:{город}"""
    query = update.callback_query
    chat_id = update.effective_chat.id
    if query.data != "newyear:toggle":
        if chat_id in _testing:
            await query.answer("Проверка уже идёт, дождись конца 🎆")
            return
        _testing.add(chat_id)
        thread_id = query.message.message_thread_id if getattr(query.message, "is_topic_message", False) else None
        # Отдельной задачей, чтобы бот тем временем отвечал остальным
        context.job_queue.run_once(_run_test, when=0, data=(chat_id, thread_id, query.data.split(":")[2]))
        await query.answer("Поехали! 🚀")
        return

    try:
        enabled = storage.toggle_alert(chat_id, KIND)
        text, keyboard = _menu(chat_id)
    except sqlite3.Error as e:
        logger.error(f"New Year DB error: {type(e).__name__}: {e}")
        await query.answer("⚠️ Не удалось сохранить. Попробуй позже!", show_alert=True)
        return
    await query.answer("Включено 🎆" if enabled else "Выключено")
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
    except BadRequest as e:
        logger.debug(f"New Year menu not edited: {e}")
