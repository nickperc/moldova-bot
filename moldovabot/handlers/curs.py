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
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)

SITE_URL = "https://www.curs.md/ru"
RATES_URL = "https://www.curs.md/ru/json_convertor_provider/default"
_HEADERS = {"User-Agent": "MoldovaBot/1.0"}

RATES_TTL = 10 * 60
OFFICES_TTL = 24 * 60 * 60
RETRY_AFTER = 5 * 60    # пауза после ошибки, если есть старая копия справочника

BNM = "bnm"             # Нацбанк: официальный курс, деньги там не меняют
# Именно «mun.»: улицы Chișinău и Chișinăului есть и в других городах
CITY = re.compile(r"\bmun\. ?chisinau\b")
TOP = 3
MAX_AMOUNT = 1_000_000_000
PAGE_SIZE = 15          # пунктов на странице полного списка
FEW_OFFICES = 10        # ночью на сайте остаётся всего несколько пунктов

# Только валюты, которые все пункты указывают за 1 единицу (иены и форинты — вперемешку)
CURRENCIES = {
    "USD": "🇺🇸", "EUR": "🇪🇺", "GBP": "🇬🇧", "RON": "🇷🇴",
    "UAH": "🇺🇦", "RUB": "🇷🇺", "CHF": "🇨🇭",
}

SIDES = {"buy": "💰 Сдать", "sell": "🛒 Купить"}

# curs:{open|page}:{валюта}:{buy|sell}:{курс}:{страница}
CALLBACK_PATTERN = rf"^curs:(open|page):({'|'.join(CURRENCIES)}):(buy|sell):([0-9.]+):([0-9]+)$"

CLOSED_NOTE = "🔒 — сейчас закрыт или перешёл на ночной курс"
BANK_NOTE = "🏦 В других отделениях банка курс может отличаться"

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
    others: int     # сколько ещё пунктов предлагают такой же курс (закрытые не в счёт)
    closed: bool    # все пункты с этим курсом закрыты или перешли на ночной курс
    is_bank: bool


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
    """[(курсы, пункт)] в Кишинёве, кроме закрытых со вчерашним или более старым курсом.

    expired на сайте значит «пункт закрыт или перешёл на ночные курсы».
    """
    date = latest_date(rates)
    return [
        (provider, offices[key])
        for key, provider in rates.items()
        if key != BNM and key in offices
        and CITY.search(_plain(offices[key].get("address") or ""))
        and (not provider.get("expired") or provider.get("date") == date)
    ]


def _few_note(rates: dict, offices: dict) -> list[str]:
    count = sum(not provider.get("expired") for provider, _ in _city_offices(rates, offices))
    if count >= FEW_OFFICES:
        return []
    return [f"⚠️ Сейчас мало действующих курсов (пунктов: {count}), днём выбор больше"]


def rate_levels(rates: dict, offices: dict, currency: str, side: str) -> dict[float, list[tuple[dict, bool]]]:
    """{курс: [(пункт, закрыт ли)]} для наличных в Кишинёве."""
    found = []
    for provider, office in _city_offices(rates, offices):
        rate = _rate(provider, currency, side)
        if rate is not None:
            found.append((rate, office, bool(provider.get("expired"))))
    if not found:
        return {}

    if side == "sell":
        # Продажа заметно дешевле и НБМ, и остальных — почти наверняка ошибка в данных
        middle = median(rate for rate, _, _ in found)
        floor = middle - max(middle * 0.015, 0.0101)
        official = _rate(rates.get(BNM, {}), currency, side)
        if official:
            floor = min(floor, official * 0.99)
        found = [f for f in found if f[0] >= floor]

    levels: dict[float, list[tuple[dict, bool]]] = {}
    for rate, office, closed in found:
        levels.setdefault(rate, []).append((office, closed))
    for items in levels.values():
        # Впереди открытые, затем банки, затем по алфавиту
        items.sort(key=lambda i: (i[1], i[0].get("type") == "exchange_office", i[0].get("title") or ""))
    return levels


def best_offers(rates: dict, offices: dict, currency: str, side: str) -> list[Offer]:
    """
    Лучшие курсы, по одному пункту на каждый курс.
    side="buy"  — пункт покупает валюту, выгоднее высокий курс;
    side="sell" — пункт продаёт валюту, выгоднее низкий.

    Сначала TOP курсов открытых пунктов. Закрытые добавляются в конец, если открытых
    не хватает, и ещё один — если его курс лучше последнего из показанных.
    """
    offers = []
    for rate, items in rate_levels(rates, offices, currency, side).items():
        office, closed = items[0]
        same = sum(c == closed for _, c in items)
        offers.append(Offer(
            rate, office.get("title") or "—", office["address"], same - 1, closed,
            is_bank=office.get("type") == "bank_main_office",
        ))

    def value(offer: Offer) -> float:
        return -offer.rate if side == "buy" else offer.rate

    offers.sort(key=lambda o: (o.closed, value(o)))
    top = offers[:TOP]
    better = [o for o in offers[TOP:] if o.closed and value(o) < value(top[-1])]
    return top + better[:1]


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


def _map_link(address: str) -> str:
    query = quote(re.sub(r"\s*\([^)]*\)", "", address))
    return f'<a href="https://www.google.com/maps/search/?api=1&amp;query={query}">{escape(address)}</a>'


def _side_block(title: str, offers: list[Offer], amount: float) -> str:
    if not offers:
        return f"{title}\nнет данных"
    lines = [title]
    for medal, o in zip("🥇🥈🥉🔒", offers):
        more = f" и ещё {o.others} с тем же курсом" if o.others else ""
        mark = "🔒" if o.closed else medal
        lines.append(
            f"{mark} <b>{_num(o.rate * amount)}</b> — {escape(o.title)}{more}\n"
            f"     📍 {_map_link(o.address)}"
        )
    return "\n".join(lines)


def build_message(rates: dict, offices: dict, amount: float | None, currencies: list[str]) -> str:
    year, month, day = latest_date(rates).split("-")
    parts = [f"💱 <b>Обмен валют в Кишинёве</b>\n<i>Наличные · курсы от {day}.{month}.{year}</i>"]
    any_closed = any_others = any_bank = False

    for currency in currencies:
        buy = best_offers(rates, offices, currency, "buy")
        sell = best_offers(rates, offices, currency, "sell")
        any_closed |= any(o.closed for o in buy + sell)
        any_bank |= any(o.is_bank for o in buy + sell)
        any_others |= any(o.others for o in buy + sell)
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
    if any_closed:
        notes.append(CLOSED_NOTE)
    if any_bank:
        notes.append(BANK_NOTE)
    if any_others:
        notes.append("👇 Кнопки — все пункты с этим курсом")
    notes.append("Перед поездкой уточни курс и часы работы")
    parts.append("<i>" + "\n".join(notes) + f'</i>\nИсточник: <a href="{SITE_URL}">curs.md</a>')
    return "\n\n".join(parts)


def build_keyboard(rates: dict, offices: dict, currencies: list[str]) -> InlineKeyboardMarkup | None:
    """Кнопка на каждый курс, который предлагают несколько пунктов."""
    rows = []
    for currency in currencies:
        for side, label in SIDES.items():
            buttons = [
                InlineKeyboardButton(
                    f"{label} {currency} {_cell(o.rate).strip()} ({o.others + 1})",
                    callback_data=f"curs:open:{currency}:{side}:{o.rate}:0",
                )
                for o in best_offers(rates, offices, currency, side) if o.others
            ]
            rows += [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(rows) if rows else None


def build_offices_page(
    rates: dict, offices: dict, currency: str, side: str, rate: float, page: int
) -> tuple[str, InlineKeyboardMarkup | None] | None:
    """Страница списка всех пунктов с этим курсом. None, если такого курса уже нет."""
    items = rate_levels(rates, offices, currency, side).get(rate)
    if not items:
        return None
    pages = (len(items) - 1) // PAGE_SIZE + 1
    page = min(page, pages - 1)
    start = page * PAGE_SIZE
    opened = sum(not closed for _, closed in items)

    lines = [f"{SIDES[side]} <b>{currency}</b> по <b>{_cell(rate).strip()}</b> лей · открыто: {opened}"]
    if opened < len(items):
        lines[0] += f", закрыто: {len(items) - opened}"
    if pages > 1:
        lines[0] += f"\n<i>Страница {page + 1} из {pages}</i>"
    shown = items[start:start + PAGE_SIZE]
    for number, (office, closed) in enumerate(shown, start + 1):
        mark = " 🔒" if closed else ""
        lines.append(
            f"{number}. <b>{escape(office.get('title') or '—')}</b>{mark}\n"
            f"     📍 {_map_link(office['address'])}"
        )
    notes = []
    if any(closed for _, closed in shown):
        notes.append(CLOSED_NOTE)
    if any(office.get("type") == "bank_main_office" for office, _ in shown):
        notes.append(BANK_NOTE)
    notes.append("Перед поездкой уточни курс и часы работы")
    text = (
        lines[0] + "\n\n" + "\n".join(lines[1:])
        + "\n\n<i>" + "\n".join(notes) + f'</i>\nИсточник: <a href="{SITE_URL}">curs.md</a>'
    )

    data = f"curs:page:{currency}:{side}:{rate}"
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ Назад", callback_data=f"{data}:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("Дальше ▶️", callback_data=f"{data}:{page + 1}"))
    return text, InlineKeyboardMarkup([nav]) if nav else None


def _cell(rate: float | None, closed: bool = False) -> str:
    """Ячейка сводки: у дешёвых валют важны и третий-четвёртый знаки."""
    if rate is None:
        return "—".rjust(7)
    text = f"{rate:.2f}"
    if rate < 1:
        whole, digits = f"{rate:.4f}".split(".")
        text = f"{whole}.{digits.rstrip('0').ljust(2, '0')}"
    return (text.replace(".", ",") + ("*" if closed else "")).rjust(7)


def build_summary(rates: dict, offices: dict) -> str:
    """Сводка /curs all: лучший курс каждой валюты, по строке на валюту."""
    year, month, day = latest_date(rates).split("-")
    rows = ["      " + "Сдать".rjust(7) + "Купить".rjust(8) + "НБМ".rjust(8)]
    any_closed = False
    for currency in CURRENCIES:
        cells = []
        for side in ("buy", "sell"):
            offers = best_offers(rates, offices, currency, side)
            cells.append(_cell(offers[0].rate, offers[0].closed) if offers else _cell(None))
            any_closed |= bool(offers) and offers[0].closed
        cells.append(_cell(_rate(rates.get(BNM, {}), currency, "buy")))
        rows.append(f"{currency}   " + " ".join(cells))

    notes = _few_note(rates, offices)
    if any_closed:
        notes.append("* пункт сейчас закрыт или перешёл на ночной курс")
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

    keyboard = None
    try:
        rates, offices = await _load()
        if summary:
            text = build_summary(rates, offices)
        else:
            text = build_message(rates, offices, *parsed)
            keyboard = build_keyboard(rates, offices, parsed[1])
    except Exception as e:
        logger.warning(f"Curs error: {type(e).__name__}: {e}")
        text = f'⚠️ Не удалось получить курсы. Попробуй позже или открой <a href="{SITE_URL}">curs.md</a>.'
    await update.message.reply_html(text, disable_web_page_preview=True, reply_markup=keyboard)


async def curs_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопки /curs: открыть список пунктов новым сообщением или перелистнуть его."""
    query = update.callback_query
    action, currency, side, rate, page = re.match(CALLBACK_PATTERN, query.data).groups()

    try:
        rates, offices = await _load()
        result = build_offices_page(rates, offices, currency, side, float(rate), int(page))
    except Exception as e:
        logger.warning(f"Curs callback error: {type(e).__name__}: {e}")
        await query.answer("⚠️ Не удалось получить курсы. Попробуй позже!", show_alert=True)
        return
    if not result:
        await query.answer("Курсы уже обновились. Набери /curs ещё раз.", show_alert=True)
        return

    await query.answer()
    text, keyboard = result
    if action == "page":
        try:
            await query.edit_message_text(
                text, parse_mode="HTML", reply_markup=keyboard, disable_web_page_preview=True
            )
        except BadRequest as e:  # двойное нажатие: страница уже открыта
            logger.debug(f"Curs page not edited: {e}")
        return
    in_topic = getattr(query.message, "is_topic_message", False)
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        message_thread_id=query.message.message_thread_id if in_topic else None,
        text=text,
        parse_mode="HTML",
        reply_markup=keyboard,
        disable_web_page_preview=True,
    )
