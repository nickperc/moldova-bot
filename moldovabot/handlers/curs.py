"""/curs — где в Кишинёве выгоднее обменять валюту (данные curs.md)."""
import asyncio
import json
import logging
import re
import time
import unicodedata
from dataclasses import dataclass
from html import escape
from statistics import median
from urllib.parse import quote

import aiohttp
from telegram import Update
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)

SITE_URL = "https://www.curs.md/ru"
RATES_URL = "https://www.curs.md/ru/json_convertor_provider/default"
_HEADERS = {"User-Agent": "MoldovaBot/1.0"}

RATES_TTL = 10 * 60
OFFICES_TTL = 24 * 60 * 60
RETRY_AFTER = 5 * 60    # пауза после ошибки, если есть старая копия справочника

BNM = "bnm"             # Нацбанк: официальный курс, деньги там не меняют
CITY = "chisinau"
TOP = 3
MAX_AMOUNT = 1_000_000_000
FEW_OFFICES = 10        # ночью на сайте остаётся всего несколько пунктов

# Только валюты, которые все пункты указывают за 1 единицу (иены и форинты — вперемешку)
CURRENCIES = {
    "USD": "🇺🇸", "EUR": "🇪🇺", "GBP": "🇬🇧", "RON": "🇷🇴",
    "UAH": "🇺🇦", "RUB": "🇷🇺", "CHF": "🇨🇭",
}

HELP = (
    "💱 <b>Где выгоднее обменять валюту</b>\n\n"
    "/curs — доллар и евро\n"
    "/curs 100 usd — посчитать сумму\n"
    "/curs ron — другая валюта\n"
    "/curs all — лучшие курсы всех валют\n\n"
    f"<i>Валюты: {', '.join(CURRENCIES)}</i>"
)


@dataclass(frozen=True)
class Offer:
    """Один уровень курса и самый подходящий пункт с этим курсом."""
    rate: float
    title: str
    address: str
    others: int     # сколько ещё пунктов предлагают такой же курс
    expired: bool


# ── Загрузка ──────────────────────────────────────────────────────────────────

_cache: dict[str, tuple[float, dict]] = {}   # ключ → (годен до, данные)
_lock = asyncio.Lock()


def parse_offices(html: str) -> dict[str, dict]:
    """Достаёт справочник пунктов {ключ: {title, address, type}} из кода страницы."""
    match = re.search(r'"offices"\s*:\s*(?=\{)', html)
    if not match:
        raise ValueError("на странице нет блока offices")
    offices, _ = json.JSONDecoder().raw_decode(html, match.end())
    return offices


async def _get(session: aiohttp.ClientSession, url: str) -> str:
    async with session.get(url, headers=_HEADERS, timeout=aiohttp.ClientTimeout(total=12)) as resp:
        if resp.status != 200:
            raise ValueError(f"HTTP {resp.status}")
        return await resp.text()


async def _load() -> tuple[dict, dict]:
    """(курсы, справочник пунктов) из кеша или с сайта."""
    async with _lock:   # одновременные команды не должны грузить сайт дважды
        now = time.monotonic()
        need = [k for k in ("rates", "offices") if k not in _cache or _cache[k][0] <= now]
        if need:
            async with aiohttp.ClientSession() as session:
                if "rates" in need:
                    rates = json.loads(await _get(session, RATES_URL))
                    if not isinstance(rates, dict) or not rates:
                        raise ValueError("пустой ответ с курсами")
                    _cache["rates"] = (now + RATES_TTL, rates)
                if "offices" in need:
                    try:
                        offices = parse_offices(await _get(session, SITE_URL))
                        _cache["offices"] = (now + OFFICES_TTL, offices)
                    except Exception as e:
                        if "offices" not in _cache:
                            raise
                        # Адреса меняются редко, вчерашние лучше, чем ничего
                        logger.warning(f"Curs offices error, using old copy: {type(e).__name__}: {e}")
                        _cache["offices"] = (now + RETRY_AFTER, _cache["offices"][1])
        return _cache["rates"][1], _cache["offices"][1]


# ── Расчёт ────────────────────────────────────────────────────────────────────

def _plain(text: str) -> str:
    """'mun. Chișinău' → 'mun. chisinau'"""
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


def _rate(provider: dict, currency: str, side: str) -> float | None:
    try:
        value = float(provider["rates"][currency][side])
    except (KeyError, TypeError, ValueError):
        return None
    return value if value > 0 else None


def latest_date(rates: dict) -> str:
    """Дата курсов банков и обменников. НБМ не в счёт: он переходит на новый день раньше всех."""
    dates = [p.get("date") or "" for key, p in rates.items() if key != BNM]
    return max(dates or [p.get("date") or "" for p in rates.values()])


def _city_offices(rates: dict, offices: dict) -> list[tuple[dict, dict]]:
    """[(курсы, пункт)] в Кишинёве: действующие и истёкшие, но не старше последней даты."""
    date = latest_date(rates)
    return [
        (provider, offices[key])
        for key, provider in rates.items()
        if key != BNM and key in offices
        and CITY in _plain(offices[key].get("address") or "")
        and (not provider.get("expired") or provider.get("date") == date)
    ]


def _few_note(rates: dict, offices: dict) -> list[str]:
    count = len(_city_offices(rates, offices))
    if count >= FEW_OFFICES:
        return []
    return [f"⚠️ Сейчас на сайте мало курсов (пунктов: {count}), днём выбор больше"]


def best_offers(rates: dict, offices: dict, currency: str, side: str) -> list[Offer]:
    """
    Лучшие курсы наличных в Кишинёве, по одному пункту на каждый курс.
    side="buy"  — пункт покупает валюту, выгоднее высокий курс;
    side="sell" — пункт продаёт валюту, выгоднее низкий.
    """
    found = []
    for provider, office in _city_offices(rates, offices):
        rate = _rate(provider, currency, side)
        if rate is not None:
            found.append((rate, office, bool(provider.get("expired"))))
    if not found:
        return []

    if side == "sell":
        # Продажа заметно дешевле и НБМ, и остальных — почти наверняка ошибка в данных
        middle = median(rate for rate, _, _ in found)
        floor = middle - max(middle * 0.015, 0.0101)
        official = _rate(rates.get(BNM, {}), currency, side)
        if official:
            floor = min(floor, official * 0.99)
        found = [f for f in found if f[0] >= floor]

    levels: dict[float, list] = {}
    for item in found:
        levels.setdefault(item[0], []).append(item)

    offers = []
    for rate, items in levels.items():
        # Впереди действующий курс, затем банки, затем по алфавиту
        items.sort(key=lambda f: (f[2], f[1].get("type") == "exchange_office", f[1].get("title") or ""))
        _, office, expired = items[0]
        offers.append(Offer(rate, office.get("title") or "—", office["address"], len(items) - 1, expired))

    offers.sort(key=lambda o: (o.expired, -o.rate if side == "buy" else o.rate))
    return offers[:TOP]


# ── Сообщение ─────────────────────────────────────────────────────────────────

def parse_args(args: list[str]) -> tuple[float | None, list[str]] | None:
    """(сумма, валюты) или None, если не разобрали."""
    amount, currency = None, None
    # «100usd» и «1 000 usd» тоже понятны
    match = re.fullmatch(r"([0-9 ]+(?:[.,][0-9]+)?)?([a-z]{3})?", " ".join(args).lower().strip())
    if not match:
        # Валюта впереди: «usd 100»
        match = re.fullmatch(r"([a-z]{3}) ?([0-9 ]+(?:[.,][0-9]+)?)", " ".join(args).lower().strip())
        if not match:
            return None
        currency, number = match.groups()
    else:
        number, currency = match.groups()

    if number:
        amount = float(number.replace(" ", "").replace(",", ".") or 0)
        if not 0 < amount <= MAX_AMOUNT:
            return None
    if currency and currency.upper() not in CURRENCIES:
        return None
    if currency:
        return amount, [currency.upper()]
    return amount, ["USD", "EUR"]


def _num(value: float) -> str:
    """1860.0 → '1 860', 18.6 → '18,60', 0.4 → '0,40'"""
    text = f"{value:,.2f}".replace(",", " ").replace(".", ",")
    return text.removesuffix(",00") if value >= 100 else text


def _side_block(title: str, offers: list[Offer], amount: float) -> str:
    if not offers:
        return f"{title}\nнет данных"
    lines = [title]
    for medal, o in zip("🥇🥈🥉", offers):
        more = f" и ещё {o.others} с тем же курсом" if o.others else ""
        mark = "⏳" if o.expired else medal
        query = quote(re.sub(r"\s*\([^)]*\)", "", o.address))
        lines.append(
            f"{mark} <b>{_num(o.rate * amount)}</b> — {escape(o.title)}{more}\n"
            f'     📍 <a href="https://www.google.com/maps/search/?api=1&amp;query={query}">'
            f"{escape(o.address)}</a>"
        )
    return "\n".join(lines)


def build_message(rates: dict, offices: dict, amount: float | None, currencies: list[str]) -> str:
    year, month, day = latest_date(rates).split("-")
    parts = [f"💱 <b>Обмен валют в Кишинёве</b>\n<i>Наличные · курсы от {day}.{month}.{year}</i>"]
    any_expired = False

    for currency in currencies:
        buy = best_offers(rates, offices, currency, "buy")
        sell = best_offers(rates, offices, currency, "sell")
        any_expired |= any(o.expired for o in buy + sell)
        official = _rate(rates.get(BNM, {}), currency, "buy")

        value = amount or 1
        shown = f"{value:,.2f}".replace(",", " ").replace(".", ",").removesuffix(",00")
        header = f"{CURRENCIES[currency]} <b>{shown} {currency}</b>"
        if official:
            header += f" · НБМ {_num(official * value)}"
        parts.append("\n".join([
            header,
            _side_block("💰 Сдать — получишь, лей:", buy, value),
            _side_block("🛒 Купить — заплатишь, лей:", sell, value),
        ]))

    notes = _few_note(rates, offices)
    if any_expired:
        notes.append("⏳ — срок действия курса истёк, мог измениться")
    notes.append("Перед поездкой уточни курс и часы работы")
    parts.append("<i>" + "\n".join(notes) + f'</i>\nИсточник: <a href="{SITE_URL}">curs.md</a>')
    return "\n\n".join(parts)


def _cell(rate: float | None, expired: bool = False) -> str:
    """Ячейка сводки: у дешёвых валют важны и третий-четвёртый знаки."""
    if rate is None:
        return "—".rjust(7)
    text = f"{rate:.2f}"
    if rate < 1:
        whole, digits = f"{rate:.4f}".split(".")
        text = f"{whole}.{digits.rstrip('0').ljust(2, '0')}"
    return (text.replace(".", ",") + ("*" if expired else "")).rjust(7)


def build_summary(rates: dict, offices: dict) -> str:
    """Сводка /curs all: лучший курс каждой валюты, по строке на валюту."""
    year, month, day = latest_date(rates).split("-")
    rows = ["      " + "Сдать".rjust(7) + "Купить".rjust(8) + "НБМ".rjust(8)]
    any_expired = False
    for currency in CURRENCIES:
        cells = []
        for side in ("buy", "sell"):
            offers = best_offers(rates, offices, currency, side)
            cells.append(_cell(offers[0].rate, offers[0].expired) if offers else _cell(None))
            any_expired |= bool(offers) and offers[0].expired
        cells.append(_cell(_rate(rates.get(BNM, {}), currency, "buy")))
        rows.append(f"{currency}   " + " ".join(cells))

    notes = _few_note(rates, offices)
    if any_expired:
        notes.append("* срок действия курса истёк, мог измениться")
    notes.append("Где именно: /curs usd")
    return (
        f"💱 <b>Лучшие курсы в Кишинёве</b>\n<i>Наличные, лей за 1 · курсы от {day}.{month}.{year}</i>\n\n"
        "<pre>" + "\n".join(rows) + "</pre>\n\n"
        "<i>" + "\n".join(notes) + "</i>\n"
        f'Источник: <a href="{SITE_URL}">curs.md</a>'
    )


async def curs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/curs [сумма] [валюта] | all"""
    args = context.args or []
    summary = [a.lower() for a in args] in (["all"], ["все"])
    parsed = parse_args(args)
    if not summary and not parsed:
        await update.message.reply_html(HELP)
        return

    try:
        rates, offices = await _load()
        text = build_summary(rates, offices) if summary else build_message(rates, offices, *parsed)
    except Exception as e:
        logger.warning(f"Curs error: {type(e).__name__}: {e}")
        text = f'⚠️ Не удалось получить курсы. Попробуй позже или открой <a href="{SITE_URL}">curs.md</a>.'
    await update.message.reply_html(text, disable_web_page_preview=True)
