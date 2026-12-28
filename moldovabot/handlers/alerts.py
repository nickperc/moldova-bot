"""/alerts — чат сам выбирает, о чём бот предупреждает: погода, землетрясения, воздух, цены."""
import asyncio
import json
import logging
import math
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from html import escape
from statistics import median

import aiohttp
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, ChatMigrated, Forbidden, TelegramError
from telegram.ext import Application, ContextTypes

from .. import storage
from ..timeutil import CHISINAU_TZ, now_chisinau
from .currency import _fetch_bnm_rates
from .fuel import ANRE_URL

logger = logging.getLogger(__name__)

_HEADERS = {"User-Agent": "MoldovaBot/1.0"}
CITY_LAT, CITY_LON = 47.0105, 28.8638

# Ночью приходит только срочное, остальное — утром, если ещё актуально
NIGHT_FROM, NIGHT_TO = 23, 8

WEATHER_URL = "https://feeds.meteoalarm.org/api/v1/warnings/feeds-moldova"
WEATHER_AREA = "MD022"          # mun. Chișinău
WEATHER_LEVELS = {2: "🟡 Жёлтый", 3: "🟠 Оранжевый", 4: "🔴 Красный"}
WEATHER_TYPES = {
    1: ("💨", "Сильный ветер"), 2: ("❄️", "Снег и гололёд"), 3: ("⛈️", "Гроза"), 4: ("🌫️", "Туман"),
    5: ("🥵", "Сильная жара"), 6: ("🥶", "Сильный мороз"), 8: ("🔥", "Пожарная опасность"),
    10: ("🌧️", "Сильный дождь"), 12: ("🌊", "Паводок"), 13: ("🌊", "Дождь и паводок"),
}

QUAKE_URL = "https://www.seismicportal.eu/fdsnws/event/1/query"
QUAKE_BOX = {"minlat": 43.5, "maxlat": 49, "minlon": 24, "maxlon": 31}    # Молдова, Вранча и рядом
QUAKE_MIN = 4.5
QUAKE_URGENT = 5.0
QUAKE_MAX_AGE = timedelta(hours=12)
QUAKE_REGIONS = {
    "ROMANIA": "Румыния", "MOLDOVA": "Молдова", "UKRAINE": "Украина", "BULGARIA": "Болгария",
    "BLACK SEA": "Чёрное море",
}

AIR_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
AIR_LIMIT = 60                  # европейский индекс: от 60 — «плохой»; осенью 2026 так было раз в неделю
AIR_LEVELS = ((20, "хороший"), (40, "нормальный"), (60, "средний"), (80, "плохой"), (100, "очень плохой"))

FROST_URL = "https://api.open-meteo.com/v1/forecast"
FROST_HOURS = range(19, 23)     # предупреждаем вечером о ближайшей ночи
FROST_HARD = -10
FROST_WET = 0.5                 # мм осадков с полудня до утра: при морозе будет скользко
FREEZING_RAIN = {56, 57, 66, 67}    # коды погоды WMO

RATE_DAY, RATE_WEEK = 1.0, 2.0      # изменение курса НБМ, %
RATE_CURRENCIES = {"USD": "🇺🇸 Доллар", "EUR": "🇪🇺 Евро"}

FUEL_STEP = 0.5                 # лея за литр с прошлого уведомления
FUEL_HOURS = range(9, 22)
FUEL_TYPES = {"gasoline": "🚗 Бензин-95", "diesel": "🚛 Дизель"}

KINDS = {
    "weather": "Непогода",
    "quake": f"Землетрясения от {str(QUAKE_MIN).replace('.', ',')}",
    "air": "Плохой воздух",
    "frost": "Гололёд и мороз ночью",
    "rates": "Скачок курса доллара и евро",
    "fuel": "Цены на топливо",
}
# Как часто проверять источник, секунды
INTERVALS = {
    "weather": 15 * 60, "quake": 5 * 60, "air": 60 * 60,
    "frost": 30 * 60, "rates": 60 * 60, "fuel": 2 * 60 * 60,
}


@dataclass(frozen=True)
class Alert:
    key: str                    # об одном и том же пишем один раз
    text: str
    urgent: bool = False        # можно разбудить ночью
    happened: datetime | None = None    # для событий: старше подписки не присылаем


# ── Источники ─────────────────────────────────────────────────────────────────

async def _get_json(url: str, params: dict | None = None):
    async with aiohttp.ClientSession(headers=_HEADERS) as session:
        async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=20)) as resp:
            if resp.status == 204:      # EMSC: событий нет
                return {}
            if resp.status != 200:
                raise ValueError(f"HTTP {resp.status}")
            return json.loads(await resp.text())


def _parameter(info: dict, name: str) -> int:
    """'2; yellow; Moderate' → 2"""
    for item in info.get("parameter") or []:
        if item.get("valueName") == name:
            number = str(item.get("value")).split(";")[0].strip()
            return int(number) if number.isdigit() else 0
    return 0


def _when(moment: datetime) -> str:
    return moment.astimezone(CHISINAU_TZ).strftime("%H:%M %d.%m")


def parse_weather(data: dict, now: datetime) -> list[Alert]:
    """Действующие и будущие предупреждения для Кишинёва."""
    found: dict[str, Alert] = {}
    for warning in data.get("warnings") or []:
        alert = warning.get("alert") or {}
        if alert.get("status") != "Actual" or alert.get("msgType") == "Cancel":
            continue
        # Официальный текст есть на румынском и английском
        infos = [i for i in alert.get("info") or [] if str(i.get("language", "")).startswith("ro")]
        for info in infos or (alert.get("info") or [])[:1]:
            codes = {g.get("value") for area in info.get("area") or [] for g in area.get("geocode") or []}
            level = _parameter(info, "awareness_level")
            if WEATHER_AREA not in codes or level not in WEATHER_LEVELS:
                continue
            start = datetime.fromisoformat(info.get("onset") or info["effective"])
            end = datetime.fromisoformat(info["expires"])
            if end <= now:
                continue
            kind = _parameter(info, "awareness_type")
            icon, name = WEATHER_TYPES.get(kind, ("⚠️", info.get("event") or "Опасная погода"))
            description = " ".join((info.get("description") or "").split())[:600]
            key = f"{kind}|{level}|{start:%Y%m%d%H%M}|{end:%Y%m%d%H%M}"
            found[key] = Alert(
                key,
                f"{icon} <b>{escape(name)} · Кишинёв</b>\n"
                f"{WEATHER_LEVELS[level]} уровень · с {_when(start)} до {_when(end)}\n\n"
                f"{escape(description)}\n\n"
                '<i>Источник: <a href="https://www.meteo.md">meteo.md</a>, MeteoAlarm (EUMETNET)</i>',
                urgent=level >= 3,
            )
    return list(found.values())


def _distance_km(lat: float, lon: float) -> float:
    """До Кишинёва по поверхности."""
    a, b = math.radians(lat), math.radians(CITY_LAT)
    h = (math.sin((a - b) / 2) ** 2
         + math.cos(a) * math.cos(b) * math.sin(math.radians(lon - CITY_LON) / 2) ** 2)
    return 2 * 6371 * math.asin(math.sqrt(h))


def _comma(value: float) -> str:
    return f"{value:.1f}".replace(".", ",")


def parse_quakes(data: dict) -> list[Alert]:
    alerts = []
    for feature in data.get("features") or []:
        p = feature["properties"]
        magnitude = float(p["mag"])
        moment = datetime.fromisoformat(p["time"].replace("Z", "+00:00"))
        region = str(p.get("flynn_region") or "").upper()
        alerts.append(Alert(
            str(p["unid"]),
            f"🌍 <b>Землетрясение {_comma(magnitude)}</b>\n"
            f"{escape(QUAKE_REGIONS.get(region, region.title()))}, "
            f"{_distance_km(float(p['lat']), float(p['lon'])):.0f} км от Кишинёва\n"
            f"Глубина {float(p['depth']):.0f} км · {_when(moment)}\n\n"
            "<i>Данные предварительные. Источник: "
            f'<a href="https://www.seismicportal.eu/eventdetails.html?unid={escape(str(p["unid"]))}">EMSC-CSEM</a></i>',
            urgent=magnitude >= QUAKE_URGENT,
            happened=moment,
        ))
    return alerts


def _air_text(current: dict) -> str:
    index = current["european_aqi"]
    level = next((name for limit, name in AIR_LEVELS if index < limit), "крайне плохой")
    return (
        f"🏭 <b>Воздух в Кишинёве: {level}</b>\n"
        f"Индекс {index:.0f} · PM2.5 {current.get('pm2_5') or 0:.0f} мкг/м³ · PM10 {current.get('pm10') or 0:.0f} мкг/м³"
    )


AIR_SOURCE = '<i>Расчёт модели, не замер. Источник: <a href="https://open-meteo.com">Open-Meteo</a>, CAMS</i>'


def parse_air(data: dict) -> list[Alert]:
    current = data.get("current") or {}
    if (current.get("european_aqi") or 0) < AIR_LIMIT:
        return []
    advice = "Лучше закрыть окна и не бегать на улице."
    return [Alert(current["time"][:10], f"{_air_text(current)}\n\n{advice}\n\n{AIR_SOURCE}")]    # раз в день


async def _fetch_quakes(minmag: float, age: timedelta, limit: int) -> dict:
    start = (datetime.now(timezone.utc) - age).strftime("%Y-%m-%dT%H:%M:%S")
    return await _get_json(QUAKE_URL, {
        **QUAKE_BOX, "format": "json", "minmag": minmag, "starttime": start, "orderby": "time", "limit": limit,
    })


async def _fetch_air() -> dict:
    return await _get_json(AIR_URL, {
        "latitude": CITY_LAT, "longitude": CITY_LON,
        "current": "european_aqi,pm2_5,pm10", "timezone": "Europe/Chisinau",
    })


def _degrees(value: float) -> str:
    return f"{round(value):+d}°".replace("-", "−") if round(value) else "0°"


def parse_frost(data: dict, now: datetime) -> list[Alert]:
    """Ближайшая ночь: гололёд, сильный мороз или первые заморозки после тепла."""
    hourly = data["hourly"]
    hours = {
        datetime.fromisoformat(t): (temp, rain or 0, code)
        for t, temp, rain, code in zip(
            hourly["time"], hourly["temperature_2m"], hourly["precipitation"], hourly["weather_code"])
        if temp is not None
    }

    def between(day: date, start: int, length: int) -> list[tuple]:
        first = datetime.combine(day, time(start))
        return [hours[h] for i in range(length) if (h := first + timedelta(hours=i)) in hours]

    today = now.date()
    night = between(today, 20, 14)      # с 20:00 до 9:00
    if not night:
        return []
    coldest = min(h[0] for h in night)
    wet = sum(h[1] for h in between(today, 12, 22))
    before = [between(today - timedelta(days=d), 20, 14) for d in (1, 2, 3)]

    if any(h[2] in FREEZING_RAIN for h in night):
        title, advice = "🧊 Ночью ледяной дождь", "Утром будет очень скользко: на дорогах и тротуарах возможен лёд."
    elif coldest <= 0 and wet >= FROST_WET:
        title, advice = "🧊 Утром может быть скользко", "Осадки и мороз: выезжай пораньше и держи дистанцию."
    elif coldest <= FROST_HARD:
        title, advice = "🥶 Ночью сильный мороз", "Проверь аккумулятор и одевайся теплее."
    elif coldest <= -1 and all(n and min(h[0] for h in n) > 0 for n in before):
        title, advice = "❄️ Ночью заморозки", "Впервые после тёплых ночей: убери растения с балкона, утром понадобится скребок."
    else:
        return []
    return [Alert(
        today.isoformat(),
        f"<b>{title}</b>\nКишинёв, ночью до {_degrees(coldest)}\n\n{advice}\n\n"
        '<i>Прогноз: <a href="https://open-meteo.com">Open-Meteo</a></i>',
    )]


def _percent(new: float, old: float) -> float:
    return (new / old - 1) * 100


def parse_rates(rates: dict[int, dict[str, float]], today: date) -> list[Alert]:
    """rates: {сколько дней назад: {валюта: курс}} для 0, 1, 7 и 8 дней."""
    alerts = []
    for currency, name in RATE_CURRENCIES.items():
        now, yesterday, week, week_before = (rates[d].get(currency) for d in (0, 1, 7, 8))
        if not (now and yesterday and week and week_before):
            continue
        day_change, week_change = _percent(now, yesterday), _percent(now, week)
        if abs(day_change) >= RATE_DAY:
            change, old, period = day_change, yesterday, "за день"
        # За неделю — только в день, когда порог перейдён, а не каждый день после
        elif abs(week_change) >= RATE_WEEK > abs(_percent(yesterday, week_before)):
            change, old, period = week_change, week, "за неделю"
        else:
            continue
        arrow, verb = ("📈", "вырос") if change > 0 else ("📉", "упал")
        alerts.append(Alert(
            f"{currency}|{today}",
            f"{arrow} <b>{name}: курс {verb} на {_comma(abs(change))}% {period}</b>\n"
            f"{old:.2f} → <b>{now:.2f}</b> лей\n\n".replace(".", ",")
            + "Где выгоднее обменять: /curs\n\n<i>Источник: bnm.md</i>",
        ))
    return alerts


_past_rates: dict[date, dict[str, float]] = {}      # прошлые курсы уже не меняются


async def _fetch_rates(today: date) -> dict[int, dict[str, float]]:
    result = {}
    for ago in (0, 1, 7, 8):
        day = today - timedelta(days=ago)
        if day not in _past_rates or not ago:
            rates, _ = await _fetch_bnm_rates(day)
            if not rates:
                raise ValueError("пустой ответ НБМ")
            _past_rates[day] = rates
        result[ago] = _past_rates[day]
    for day in [d for d in _past_rates if d < today - timedelta(days=8)]:
        del _past_rates[day]
    return result


def fuel_prices_median(records: list[dict]) -> dict[str, float]:
    """Обычная цена по стране: медиана по всем заправкам."""
    result = {}
    for fuel in FUEL_TYPES:
        prices = [float(r[fuel]) for r in records if r.get(fuel) and float(r[fuel]) > 0]
        if len(prices) < 50:
            raise ValueError(f"мало цен: {fuel} — {len(prices)}")
        result[fuel] = round(median(prices), 2)
    return result


def update_fuel(state: dict, prices: dict[str, float], now: datetime) -> tuple[dict, list[Alert]]:
    """
    Сравнивает цены с базой — ценами на момент прошлого уведомления.
    Так видны и медленные изменения, по несколько банов в день.
    """
    fresh = {"day": now.date().isoformat(), **prices}
    base, event = state.get("base"), state.get("event")
    if not base or now.date() - date.fromisoformat(base["day"]) > timedelta(days=30):
        base, event = fresh, None
    elif any(abs(round(prices[f] - base[f], 2)) >= FUEL_STEP for f in FUEL_TYPES):
        base, event = fresh, {"at": now.isoformat(), "old": base, "new": fresh}

    alerts = []
    if event and now - datetime.fromisoformat(event["at"]) < timedelta(hours=24):
        old, new = event["old"], event["new"]
        lines = []
        for fuel, name in FUEL_TYPES.items():
            diff = round(new[fuel] - old[fuel], 2)
            mark = "▲ +" if diff > 0 else "▼ −" if diff < 0 else "без изменений"
            lines.append(f"{name}: <b>{new[fuel]:.2f}</b> лей ({mark}{f'{abs(diff):.2f}' if diff else ''})".replace(".", ","))
        since = date.fromisoformat(old["day"]).strftime("%d.%m")
        alerts.append(Alert(
            event["at"],
            f"⛽ <b>Цены на топливо изменились</b>\nОбычная цена по стране, сравнение с {since}\n\n"
            + "\n".join(lines) + "\n\nПо заправкам: /fuel\n\n<i>Источник: ANRE</i>",
            happened=datetime.fromisoformat(event["at"]),
        ))
    return {"base": base, "event": event}, alerts


async def _fetch_fuel(now: datetime) -> list[Alert]:
    prices = fuel_prices_median(await _get_json(ANRE_URL))
    state, alerts = update_fuel(storage.get_state("fuel"), prices, now)
    storage.set_state("fuel", state)
    return alerts


async def fetch_alerts(kind: str) -> list[Alert]:
    now = now_chisinau()
    if kind == "weather":
        return parse_weather(await _get_json(WEATHER_URL), now)
    if kind == "quake":
        return parse_quakes(await _fetch_quakes(QUAKE_MIN, QUAKE_MAX_AGE, 10))
    if kind == "air":
        return parse_air(await _fetch_air())
    if kind == "frost":
        if now.hour not in FROST_HOURS:
            return []
        return parse_frost(await _get_json(FROST_URL, {
            "latitude": CITY_LAT, "longitude": CITY_LON, "hourly": "temperature_2m,precipitation,weather_code",
            "past_days": 3, "forecast_days": 2, "timezone": "Europe/Chisinau",
        }), now)
    if kind == "rates":
        return parse_rates(await _fetch_rates(now.date()), now.date())
    if now.hour not in FUEL_HOURS:
        return []
    return await _fetch_fuel(now)


# ── Рассылка ──────────────────────────────────────────────────────────────────

def is_night(now: datetime) -> bool:
    return now.hour >= NIGHT_FROM or now.hour < NIGHT_TO


async def _deliver(bot, kind: str, chat_id: int, alert: Alert) -> None:
    try:
        await bot.send_message(chat_id, alert.text, parse_mode="HTML", disable_web_page_preview=True)
    except ChatMigrated as e:       # отправим при следующей проверке, уже в новый чат
        storage.migrate_chat(chat_id, e.new_chat_id)
        return
    except Forbidden:               # бота удалили из чата
        storage.remove_alert_chat(chat_id)
        logger.info(f"Alerts: chat {chat_id} is gone, unsubscribed")
        return
    storage.mark_alert_sent(chat_id, kind, alert.key)
    if kind == "quake" and chat_id < 0:
        await bot.send_poll(chat_id, "Почувствовали?", ["Да, трясло", "Нет"], is_anonymous=False)


async def check_alerts(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Периодическая проверка одного источника (вид — в context.job.data)."""
    kind = context.job.data
    try:
        chats = storage.alert_chats(kind)
        if not chats:
            return      # никто не подписан — источник не трогаем
        alerts = await fetch_alerts(kind)
        night = is_night(now_chisinau())
        for alert in alerts:
            if night and not alert.urgent:
                continue
            for chat_id, since in chats:
                if alert.happened and alert.happened < since:
                    continue
                if storage.alert_was_sent(chat_id, kind, alert.key):
                    continue
                try:
                    await _deliver(context.bot, kind, chat_id, alert)
                except TelegramError as e:
                    logger.warning(f"Alerts: not delivered to {chat_id}: {type(e).__name__}: {e}")
    except Exception as e:
        logger.warning(f"Alerts {kind} error: {type(e).__name__}: {e}")


def schedule(app: Application) -> None:
    for number, (kind, interval) in enumerate(INTERVALS.items()):
        app.job_queue.run_repeating(
            check_alerts, interval=interval, first=20 + number * 10, data=kind, name=f"alerts_{kind}"
        )


# ── Команда ───────────────────────────────────────────────────────────────────

def _menu(chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
    enabled = storage.chat_alerts(chat_id)
    rows = [
        [InlineKeyboardButton(f"{'✅' if kind in enabled else '⬜'} {name}", callback_data=f"alerts:toggle:{kind}")]
        for kind, name in KINDS.items()
    ]
    rows.append([InlineKeyboardButton("🔎 Что сейчас?", callback_data="alerts:now")])
    text = (
        "🔔 <b>Уведомления для этого чата</b>\n\n"
        "Нажми, чтобы включить или выключить. Настройка общая для всех участников.\n\n"
        f"<i>С {NIGHT_FROM}:00 до {NIGHT_TO}:00 приходит только срочное: оранжевые и красные предупреждения "
        f"и землетрясения от {_comma(QUAKE_URGENT)}.</i>"
    )
    return text, InlineKeyboardMarkup(rows)


async def build_now() -> str:
    """Что сейчас в источниках — независимо от подписок."""
    weather, quakes, air = await asyncio.gather(
        fetch_alerts("weather"), _fetch_quakes(4.0, timedelta(days=90), 1), _fetch_air(), return_exceptions=True,
    )
    parts = []
    if isinstance(weather, Exception):
        parts.append("⚠️ Непогода: нет данных")
    else:
        parts += [a.text for a in weather[:3]] or ["✅ Предупреждений о непогоде для Кишинёва нет"]
    try:
        last = parse_quakes(quakes)
        parts.append("Последнее землетрясение от 4,0:\n" + last[0].text if last else "✅ За 90 дней землетрясений от 4,0 не было")
    except Exception:
        parts.append("⚠️ Землетрясения: нет данных")
    try:
        parts.append(f"{_air_text(air['current'])}\n{AIR_SOURCE}")
    except Exception:
        parts.append("⚠️ Воздух: нет данных")
    return "\n\n➖➖➖\n\n".join(parts)


async def alerts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/alerts — меню уведомлений."""
    try:
        text, keyboard = _menu(update.effective_chat.id)
    except sqlite3.Error as e:
        logger.error(f"Alerts DB error: {type(e).__name__}: {e}")
        await update.message.reply_text("⚠️ Не удалось обратиться к базе. Попробуй позже!")
        return
    await update.message.reply_html(text, reply_markup=keyboard)


async def alerts_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопки меню: alerts:toggle:{вид} и alerts:now"""
    query = update.callback_query
    chat_id = update.effective_chat.id
    if query.data == "alerts:now":
        await query.answer("Смотрю…")
        in_topic = getattr(query.message, "is_topic_message", False)
        await context.bot.send_message(
            chat_id, await build_now(), parse_mode="HTML", disable_web_page_preview=True,
            message_thread_id=query.message.message_thread_id if in_topic else None,
        )
        return

    kind = query.data.split(":")[2]
    try:
        enabled = storage.toggle_alert(chat_id, kind)
        text, keyboard = _menu(chat_id)
    except sqlite3.Error as e:
        logger.error(f"Alerts DB error: {type(e).__name__}: {e}")
        await query.answer("⚠️ Не удалось сохранить. Попробуй позже!", show_alert=True)
        return
    await query.answer(f"{KINDS[kind]}: {'включено ✅' if enabled else 'выключено'}")
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
    except BadRequest as e:
        logger.debug(f"Alerts menu not edited: {e}")
