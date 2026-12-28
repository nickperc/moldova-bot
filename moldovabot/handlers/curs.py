"""/curs — где выгоднее обменять валюту (данные curs.md)."""
import asyncio
import json
import logging
import re
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime
from html import escape
from statistics import median
from urllib.parse import quote

import aiohttp
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from ..timeutil import now_chisinau

logger = logging.getLogger(__name__)

SITE_URL = "https://www.curs.md/ru"
RATES_URL = "https://www.curs.md/ru/json_convertor_provider/default"
_HEADERS = {"User-Agent": "MoldovaBot/1.0"}

RATES_TTL = 10 * 60
OFFICES_TTL = 24 * 60 * 60
RETRY_AFTER = 5 * 60    # пауза после ошибки, если есть старая копия справочника

BNM = "bnm"             # Нацбанк: официальный курс, деньги там не меняют
CHISINAU = "chisinau"
# Населённый пункт в адресе; последний — главный: «or. Cricova, mun. Chișinău» → Кишинёв
_PLACE = re.compile(r"(?:^|[ ,])(?:mun|or|s|com|sat)\. ?([^,()]+)")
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

# curs:{open|page}:{валюта}:{buy|sell}:{курс}:{страница}[:{город}]; у старых кнопок города нет
CALLBACK_PATTERN = rf"^curs:(open|page):({'|'.join(CURRENCIES)}):(buy|sell):([0-9.]+):([0-9]+)(?::([a-z ]+))?$"
# curs:{view|refresh}:{s — кратко, f — подробно, a — все валюты}:{сумма или 0}:{валюта или *}:{город}
VIEW_PATTERN = rf"^curs:(view|refresh):([sfa]):([0-9.]+):({'|'.join(CURRENCIES)}|\*):([a-z ]+)$"

# Как города называют по-русски. Первое название показываем в ответе
CITY_NAMES = {
    "chisinau": ("Кишинёв",), "balti": ("Бельцы",), "orhei": ("Орхей", "Оргеев"),
    "causeni": ("Каушаны",), "floresti": ("Флорешты",), "ungheni": ("Унгены",),
    "edinet": ("Единцы", "Единец"), "ialoveni": ("Яловены",), "hincesti": ("Хынчешты",),
    "singerei": ("Сынжерей", "Сынжерея"), "drochia": ("Дрокия",), "soroca": ("Сороки", "Сорока"),
    "anenii noi": ("Новые Анены",), "lipcani": ("Липканы",), "briceni": ("Бричаны",),
    "nisporeni": ("Ниспорены",), "rezina": ("Резина",), "stefan voda": ("Штефан-Водэ",),
    "glodeni": ("Глодяны",), "cahul": ("Кагул",), "falesti": ("Фалешты",),
    "straseni": ("Страшены",), "comrat": ("Комрат",),
}

CLOSED_NOTE = "🔒 — сейчас закрыт или перешёл на ночной курс"
BANK_NOTE = "🏦 В других отделениях банка курс может отличаться"

HELP = (
    "💱 <b>Где выгоднее обменять валюту</b>\n\n"
    "/curs — доллар и евро\n"
    "/curs 100 usd — посчитать сумму\n"
    "/curs ron — другая валюта\n"
    "/curs all — лучшие курсы всех валют\n"
    "/curs balti — другой город, можно вместе: /curs 100 usd бельцы\n\n"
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


@dataclass(frozen=True)
class Request:
    """Что спросили: /curs [сумма] [валюта] [город] или /curs all [город]."""
    amount: float | None = None
    currency: str | None = None     # None — доллар и евро
    summary: bool = False
    city: str = CHISINAU

    @property
    def currencies(self) -> list[str]:
        return [self.currency] if self.currency else ["USD", "EUR"]


# ── Загрузка ──────────────────────────────────────────────────────────────────

_cache: dict[str, tuple[float, dict]] = {}   # ключ → (годен до, данные)
_lock = asyncio.Lock()
_loaded_at: datetime | None = None    # когда курсы последний раз взяты с сайта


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
    global _loaded_at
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
                    _loaded_at = now_chisinau()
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


def _slug(text: str) -> str:
    """'Anenii-Noi' → 'anenii noi'"""
    return " ".join(_plain(text).replace("-", " ").split())


def city_of(office: dict) -> str:
    places = _PLACE.findall(office.get("address") or "")
    return _slug(places[-1]) if places else ""


def city_name(city: str, offices: dict) -> str:
    """По-русски, а для сёл без перевода — как в адресе."""
    if city in CITY_NAMES:
        return CITY_NAMES[city][0]
    for office in offices.values():
        if city_of(office) == city:
            return _PLACE.findall(office["address"])[-1].strip()
    return city


def find_city(text: str, offices: dict) -> str | None:
    """Город по названию на русском или румынском, с диакритикой или без."""
    wanted = _slug(text)
    known = {city_of(o) for o in offices.values()} - {""}
    for city, names in CITY_NAMES.items():
        if wanted in map(_slug, names):
            wanted = city
    if wanted in known:
        return wanted
    # Hîncești и Hâncești — одно и то же
    for city in known:
        if city.replace("a", "i") == wanted.replace("a", "i"):
            return city
    return None


def cities_with_rates(rates: dict, offices: dict) -> list[str]:
    """Названия городов, где сейчас есть курсы; где пунктов больше, те первые."""
    counts = Counter(city_of(offices[k]) for k in rates if k != BNM and k in offices)
    counts.pop("", None)
    return [city_name(city, offices) for city, _ in counts.most_common()]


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


def _offices_with_rates(rates: dict, offices: dict) -> list[tuple[dict, dict]]:
    """[(курсы, пункт)] по всей стране, кроме закрытых со вчерашним или более старым курсом.

    expired на сайте значит «пункт закрыт или перешёл на ночные курсы».
    """
    date = latest_date(rates)
    return [
        (provider, offices[key])
        for key, provider in rates.items()
        if key != BNM and key in offices
        and (not provider.get("expired") or provider.get("date") == date)
    ]


def _few_note(rates: dict, offices: dict, city: str = CHISINAU) -> list[str]:
    opened = [
        not provider.get("expired")
        for provider, office in _offices_with_rates(rates, offices) if city_of(office) == city
    ]
    count = sum(opened)
    if city != CHISINAU:    # в других городах пунктов мало всегда
        if not opened:
            return ["⚠️ На сайте сейчас нет курсов для этого города"]
        return [] if count else ["⚠️ Сейчас нет открытых пунктов"]
    if count >= FEW_OFFICES:
        return []
    return [f"⚠️ Сейчас мало действующих курсов (пунктов: {count}), днём выбор больше"]


def rate_levels(
    rates: dict, offices: dict, currency: str, side: str, city: str = CHISINAU
) -> dict[float, list[tuple[dict, bool]]]:
    """{курс: [(пункт, закрыт ли)]} для наличных в городе."""
    found = []
    for provider, office in _offices_with_rates(rates, offices):
        rate = _rate(provider, currency, side)
        if rate is not None:
            found.append((rate, office, bool(provider.get("expired"))))
    if not found:
        return {}

    if side == "sell":
        # Продажа заметно дешевле и НБМ, и остальных — почти наверняка ошибка в данных.
        # Сравниваем по всей стране: в маленьком городе сравнить не с чем
        middle = median(rate for rate, _, _ in found)
        floor = middle - max(middle * 0.015, 0.0101)
        official = _rate(rates.get(BNM, {}), currency, side)
        if official:
            floor = min(floor, official * 0.99)
        found = [f for f in found if f[0] >= floor]

    levels: dict[float, list[tuple[dict, bool]]] = {}
    for rate, office, closed in found:
        if city_of(office) == city:
            levels.setdefault(rate, []).append((office, closed))
    for items in levels.values():
        # Впереди открытые, затем банки, затем по алфавиту
        items.sort(key=lambda i: (i[1], i[0].get("type") == "exchange_office", i[0].get("title") or ""))
    return levels


def best_offers(
    rates: dict, offices: dict, currency: str, side: str, city: str = CHISINAU
) -> list[Offer]:
    """
    Лучшие курсы, по одному пункту на каждый курс.
    side="buy"  — пункт покупает валюту, выгоднее высокий курс;
    side="sell" — пункт продаёт валюту, выгоднее низкий.

    Сначала TOP курсов открытых пунктов. Закрытые добавляются в конец, если открытых
    не хватает, и ещё один — если его курс лучше последнего из показанных.
    """
    offers = []
    for rate, items in rate_levels(rates, offices, currency, side, city).items():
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

def parse_args(args: list[str]) -> tuple[Request, str] | None:
    """(запрос, город как его написали) или None, если не разобрали. Порядок слов любой."""
    text = " ".join(args).lower()
    numbers = re.findall(r"[0-9][0-9 ]*(?:[.,][0-9]+)?", text)
    if len(numbers) > 1:
        return None
    amount = None
    if numbers:
        text = text.replace(numbers[0], " ", 1)
        amount = round(float(numbers[0].replace(" ", "").replace(",", ".")), 2)
        if not 0 < amount <= MAX_AMOUNT:
            return None

    currencies, city, summary = [], [], False
    for word in text.split():
        if word.upper() in CURRENCIES:
            currencies.append(word.upper())
        elif word in ("all", "все"):
            summary = True
        else:
            city.append(word)
    if len(currencies) > 1 or (summary and (amount or currencies)):
        return None
    name = " ".join(city)
    # Три латинские буквы — это неизвестная валюта, а не город
    if name and (name == "help" or re.fullmatch(r"[a-z]{3}", name) or not re.fullmatch(r"[^\W\d_]+(?:[ -][^\W\d_]+)*", name)):
        return None
    return Request(amount, currencies[0] if currencies else None, summary), name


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


def _title(name: str, request: Request, rates: dict, offices: dict, unit: str = "") -> str:
    year, month, day = latest_date(rates).split("-")
    updated = f" · обновлено в {_loaded_at:%H:%M}" if _loaded_at else ""
    return (
        f"💱 <b>{name} · {escape(city_name(request.city, offices))}</b>\n"
        f"<i>Наличные{unit} · курсы от {day}.{month}.{year}{updated}</i>"
    )


def _currency_header(rates: dict, currency: str, value: float) -> str:
    shown = f"{value:,.2f}".replace(",", " ").replace(".", ",").removesuffix(",00")
    header = f"{CURRENCIES[currency]} <b>{shown} {currency}</b>"
    official = _rate(rates.get(BNM, {}), currency, "buy")
    return header + (f" · НБМ {_num(official * value)}" if official else "")


def _footer(notes: list[str]) -> str:
    return "<i>" + "\n".join(notes) + f'</i>\nИсточник: <a href="{SITE_URL}">curs.md</a>'


def build_short(rates: dict, offices: dict, request: Request) -> str:
    """Краткий ответ: только лучшее место, чтобы сдать и чтобы купить."""
    parts = [_title("Обмен валют", request, rates, offices)]
    value = request.amount or 1
    any_closed = False
    for currency in request.currencies:
        lines = [_currency_header(rates, currency, value)]
        for side, label in (("buy", "💰 Сдать"), ("sell", "🛒 Купить")):
            offers = best_offers(rates, offices, currency, side, request.city)
            if not offers:
                lines.append(f"{label}: нет данных")
                continue
            best = offers[0]
            any_closed |= best.closed
            more = f" и ещё {best.others}" if best.others else ""
            lines.append(
                f"{label}: <b>{_num(best.rate * value)}</b> лей — {escape(best.title)}{more}"
                f"{' 🔒' if best.closed else ''}\n     📍 {_map_link(best.address)}"
            )
        parts.append("\n".join(lines))

    notes = _few_note(rates, offices, request.city)
    if any_closed:
        notes.append(CLOSED_NOTE)
    notes.append("Перед поездкой уточни курс и часы работы")
    parts.append(_footer(notes))
    return "\n\n".join(parts)


def build_message(rates: dict, offices: dict, request: Request) -> str:
    """Подробный ответ: топ мест по каждой валюте."""
    parts = [_title("Обмен валют", request, rates, offices)]
    value = request.amount or 1
    any_closed = any_others = any_bank = False

    for currency in request.currencies:
        buy = best_offers(rates, offices, currency, "buy", request.city)
        sell = best_offers(rates, offices, currency, "sell", request.city)
        any_closed |= any(o.closed for o in buy + sell)
        any_bank |= any(o.is_bank for o in buy + sell)
        any_others |= any(o.others for o in buy + sell)
        parts.append("\n".join([
            _currency_header(rates, currency, value),
            _side_block("💰 Сдать — получишь, лей:", buy, value),
            _side_block("🛒 Купить — заплатишь, лей:", sell, value),
        ]))

    notes = _few_note(rates, offices, request.city)
    if any_closed:
        notes.append(CLOSED_NOTE)
    if any_bank:
        notes.append(BANK_NOTE)
    if any_others:
        notes.append("👇 Кнопки — все пункты с этим курсом")
    notes.append("Перед поездкой уточни курс и часы работы")
    parts.append(_footer(notes))
    return "\n\n".join(parts)


def _view_button(text: str, action: str, mode: str, request: Request) -> InlineKeyboardButton:
    data = f"curs:{action}:{mode}:{request.amount or 0}:{request.currency or '*'}:{request.city}"
    return InlineKeyboardButton(text, callback_data=data)


def _office_buttons(rates: dict, offices: dict, request: Request) -> list[list[InlineKeyboardButton]]:
    """Кнопка на каждый курс, который предлагают несколько пунктов."""
    rows = []
    for currency in request.currencies:
        for side, label in SIDES.items():
            buttons = [
                InlineKeyboardButton(
                    f"{label} {currency} {_cell(o.rate).strip()} ({o.others + 1})",
                    callback_data=f"curs:open:{currency}:{side}:{o.rate}:0:{request.city}",
                )
                for o in best_offers(rates, offices, currency, side, request.city) if o.others
            ]
            rows += [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    return rows


def render(rates: dict, offices: dict, request: Request, mode: str) -> tuple[str, InlineKeyboardMarkup]:
    """Ответ и кнопки. mode: s — кратко, f — подробно, a — сводка по всем валютам."""
    refresh = _view_button("🔄 Обновить", "refresh", mode, request)
    if mode == "a":
        return build_summary(rates, offices, request), InlineKeyboardMarkup([[refresh]])
    if mode == "f":
        rows = _office_buttons(rates, offices, request)
        rows.append([_view_button("◀️ Кратко", "view", "s", request), refresh])
        return build_message(rates, offices, request), InlineKeyboardMarkup(rows)
    rows = [[_view_button("📋 Подробнее", "view", "f", request), refresh]]
    return build_short(rates, offices, request), InlineKeyboardMarkup(rows)


def build_offices_page(
    rates: dict, offices: dict, currency: str, side: str, rate: float, page: int, city: str = CHISINAU
) -> tuple[str, InlineKeyboardMarkup | None] | None:
    """Страница списка всех пунктов с этим курсом. None, если такого курса уже нет."""
    items = rate_levels(rates, offices, currency, side, city).get(rate)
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
    text = "\n\n".join([lines[0], "\n".join(lines[1:]), _footer(notes)])

    data = f"curs:page:{currency}:{side}:{rate}"
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ Назад", callback_data=f"{data}:{page - 1}:{city}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("Дальше ▶️", callback_data=f"{data}:{page + 1}:{city}"))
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


def build_summary(rates: dict, offices: dict, request: Request) -> str:
    """Сводка /curs all: лучший курс каждой валюты, по строке на валюту."""
    rows = ["      " + "Сдать".rjust(7) + "Купить".rjust(8) + "НБМ".rjust(8)]
    any_closed = False
    for currency in CURRENCIES:
        cells = []
        for side in ("buy", "sell"):
            offers = best_offers(rates, offices, currency, side, request.city)
            cells.append(_cell(offers[0].rate, offers[0].closed) if offers else _cell(None))
            any_closed |= bool(offers) and offers[0].closed
        cells.append(_cell(_rate(rates.get(BNM, {}), currency, "buy")))
        rows.append(f"{currency}   " + " ".join(cells))

    notes = _few_note(rates, offices, request.city)
    if any_closed:
        notes.append("* пункт сейчас закрыт или перешёл на ночной курс")
    where = "" if request.city == CHISINAU else f" {city_name(request.city, offices).lower()}"
    notes.append(f"Где именно: /curs usd{escape(where)}")
    title = _title("Лучшие курсы", request, rates, offices, unit=", лей за 1")
    return "\n\n".join([title, "<pre>" + "\n".join(rows) + "</pre>", _footer(notes)])


async def curs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/curs [сумма] [валюта] [город] | all [город]"""
    parsed = parse_args(context.args or [])
    if not parsed:
        await update.message.reply_html(HELP)
        return
    request, name = parsed

    keyboard = None
    try:
        rates, offices = await _load()
        city = find_city(name, offices) if name else CHISINAU
        if city:
            text, keyboard = render(rates, offices, replace(request, city=city), "a" if request.summary else "s")
        else:
            text = (
                f"❓ Не нашёл город «{escape(name[:40])}».\n\n"
                f"Сейчас курсы есть здесь: {escape(', '.join(cities_with_rates(rates, offices)))}\n\n"
                "Как пользоваться: /curs help"
            )
    except Exception as e:
        logger.warning(f"Curs error: {type(e).__name__}: {e}")
        text = f'⚠️ Не удалось получить курсы. Попробуй позже или открой <a href="{SITE_URL}">curs.md</a>.'
    await update.message.reply_html(text, disable_web_page_preview=True, reply_markup=keyboard)


async def curs_view_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопки «Подробнее», «Кратко» и «Обновить»: меняют то же сообщение."""
    query = update.callback_query
    action, mode, amount, currency, city = re.match(VIEW_PATTERN, query.data).groups()

    try:
        request = Request(float(amount) or None, None if currency == "*" else currency, mode == "a", city)
        # Обычный кеш: «Обновить» не должна грузить сайт чаще, чем раз в RATES_TTL
        text, keyboard = render(*await _load(), request, mode)
    except Exception as e:
        logger.warning(f"Curs view error: {type(e).__name__}: {e}")
        await query.answer("⚠️ Не удалось получить курсы. Попробуй позже!", show_alert=True)
        return

    changed = True
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard, disable_web_page_preview=True)
    except BadRequest as e:  # курсы те же, что уже показаны
        logger.debug(f"Curs view not edited: {e}")
        changed = False
    if action == "view":
        await query.answer()
    elif changed:
        await query.answer("✅ Обновлено")
    else:
        await query.answer(f"Курсы свежие: бот проверяет сайт раз в {RATES_TTL // 60} минут")


async def curs_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопки /curs: открыть список пунктов новым сообщением или перелистнуть его."""
    query = update.callback_query
    action, currency, side, rate, page, city = re.match(CALLBACK_PATTERN, query.data).groups()

    try:
        rates, offices = await _load()
        result = build_offices_page(rates, offices, currency, side, float(rate), int(page), city or CHISINAU)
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
