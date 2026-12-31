from telegram import Update
from telegram.ext import ContextTypes

from ..timeutil import now_chisinau


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Приветствие при старте."""
    user = update.effective_user
    text = (
        f"👋 Привет, {user.first_name}!\n\n"
        "Я — <b>МолдовБот</b> 🇲🇩🍷\n"
        "Готов развлекать и помогать вашей группе!\n\n"
        "Напиши /help чтобы увидеть все команды."
    )
    await update.message.reply_html(text)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Список команд."""
    text = (
        "📋 <b>Команды МолдовБота:</b>\n\n"
        "🇲🇩 <b>Молдова</b>\n"
        "/holiday — Ближайшие праздники Молдовы 🗓️\n"
        "/weather — Погода в Кишинёве\n"
        "/weather &lt;город&gt; — Погода в любом городе 🌍\n"
        "/weather forecast — Прогноз на 3 дня\n"
        "/mdl — Официальный курс лея (НБМ)\n"
        "/curs — Где выгоднее обменять валюту 💱\n"
        "/curs 100 usd — Посчитать обмен суммы\n"
        "/curs all — Лучшие курсы всех валют\n"
        "/curs balti — Обмен в другом городе\n"
        "/fuel — Цены на топливо по АЗС ⛽\n\n"
        "🍾 <b>Магарыч</b>\n"
        "/magarych — Кто сколько должен\n"
        "/magarych @vasya телевизор — Записать должника\n"
        "/magarych top — Рейтинг и история\n"
        "/magarych help — Все возможности\n\n"
        "⚙️ <b>Группа</b>\n"
        "/alerts — Уведомления: погода, землетрясения, курс, топливо 🔔\n"
        "/newyear — Новогодний отсчёт и поздравления 🎆\n"
        "/time — Текущее время в Кишинёве\n"
        "/id — Показать ID чата\n"
        "/help — Эта справка\n\n"
        "💎 <b>Крипто</b>\n"
        "/crypto — Топ-10 криптовалют 📈\n"
        "/altSeason — Индекс альтсезона 🚀\n\n"
        "📰 <b>Новости</b>\n"
        "/news — Мировые новости\n"
        "/news md — 🇲🇩 Молдова\n"
        "/news crypto — 💎 Крипто\n"
        "/news tech — 💻 Технологии\n\n"
        "🎬 <b>Кино</b>\n"
        "/cinema — Расписание Cineplex Mall на сегодня\n"
        "/cinema loteanu — Расписание Cineplex Loteanu\n\n"
        "🤖 <b>AI</b>\n"
        "/ask &lt;вопрос&gt; — Спросить у ИИ (Grok)\n\n"
        "<i>Бот говорит только по-русски 🇷🇺</i>"
    )
    await update.message.reply_html(text)


async def time_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Текущее время в Кишинёве (UTC+2/UTC+3)."""
    chisinau_time = now_chisinau()
    formatted = chisinau_time.strftime("%H:%M:%S, %d.%m.%Y")
    offset = chisinau_time.utcoffset().seconds // 3600
    zone_name = "EEST (UTC+3)" if offset == 3 else "EET (UTC+2)"
    await update.message.reply_text(
        f"🕐 <b>Время в Кишинёве:</b>\n{formatted}\n<i>Часовой пояс: {zone_name}</i>",
        parse_mode="HTML",
    )


async def chat_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показать ID чата."""
    cid = update.effective_chat.id
    uid = update.effective_user.id
    await update.message.reply_text(
        f"🆔 <b>ID чата:</b> <code>{cid}</code>\n"
        f"👤 <b>Ваш ID:</b> <code>{uid}</code>",
        parse_mode="HTML",
    )
