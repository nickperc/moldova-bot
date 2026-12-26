import logging
import re
import sqlite3
from datetime import datetime
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, MessageEntity, Update, User
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from .. import storage
from ..timeutil import CHISINAU_TZ, now_chisinau

logger = logging.getLogger(__name__)

MAX_NAME = 64
MAX_REASON = 150
MAX_BUTTONS = 30
MAX_LIST_CHARS = 3500   # запас до лимита Telegram в 4096 символов
HISTORY_LIMIT = 10

HELP = (
    "🍾 <b>Магарыч — кто за что должен проставиться</b>\n\n"
    "/magarych @vasya телевизор — добавить\n"
    "/magarych Вася телевизор — добавить без username\n"
    "/magarych телевизор — ответом на сообщение должника\n"
    "/magarych — кто сколько должен\n"
    "/magarych top — рейтинг и история\n"
    "/magarych del 3 — удалить ошибочную запись №3\n\n"
    "<i>Закрыть долг может любой, кроме самого должника. "
    "Удалить запись — её автор или админ.</i>"
)

# (id, username, имя)
Debtor = tuple[int | None, str | None, str]


def _from_user(user: User) -> Debtor:
    return user.id, user.username, user.full_name[:MAX_NAME]


def _reply_author(message: Message) -> User | None:
    """Автор сообщения, на которое ответили, если это обычный человек."""
    reply = message.reply_to_message
    # В темах форума каждое сообщение формально «отвечает» на создание темы
    if not reply or reply.forum_topic_created or reply.sender_chat:
        return None
    user = reply.from_user
    return user if user and not user.is_bot else None


def _parse_new(message: Message) -> tuple[Debtor, str] | None:
    """Разбирает «кто и за что». None, если чего-то не хватает."""
    parts = message.text.split(maxsplit=1)
    body = parts[1].strip() if len(parts) > 1 else ""

    # Человек без username, выбранный из подсказки Telegram: имя может быть из двух слов
    for entity, text in message.parse_entities([MessageEntity.TEXT_MENTION]).items():
        if entity.user and body.startswith(text):
            debtor, reason = _from_user(entity.user), body[len(text):]
            break
    else:
        author = _reply_author(message)
        mention = re.match(r"@(\w{4,32})\b", body, re.ASCII)
        if mention:
            username = mention.group(1)
            debtor, reason = (None, username, username), body[mention.end():]
        elif author:
            debtor, reason = _from_user(author), body
        else:
            name, _, reason = body.partition(" ")
            debtor = (None, None, name.strip(",:")[:MAX_NAME])

    reason = " ".join(reason.split()).lstrip(",:- ")
    if not debtor[2] or not reason:
        return None
    return debtor, reason


def _person_key(row: sqlite3.Row) -> str:
    """Записи одного человека: через ответ и через @username считаются вместе."""
    if row["debtor_username"]:
        return "@" + row["debtor_username"].lower()
    if row["debtor_id"]:
        return f"id{row['debtor_id']}"
    return row["debtor_name"].casefold()


def _group(rows: list[sqlite3.Row]) -> list[list[sqlite3.Row]]:
    groups: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        groups.setdefault(_person_key(row), []).append(row)
    return sorted(groups.values(), key=len, reverse=True)


def _is_debtor(row: sqlite3.Row, user: User) -> bool:
    if row["debtor_id"]:
        return row["debtor_id"] == user.id
    if row["debtor_username"] and user.username:
        return row["debtor_username"].lower() == user.username.lower()
    return False


def _age(created_at: str) -> str:
    created = datetime.fromisoformat(created_at).astimezone(CHISINAU_TZ).date()
    days = (now_chisinau().date() - created).days
    return "сегодня" if days <= 0 else f"{days} дн."


def _render_list(chat_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
    rows = [r for r in storage.list_magarych(chat_id) if not r["closed_at"]]
    if not rows:
        return "🍾 Никто никому не должен. Подозрительно!\n\nДобавить: /magarych @vasya телевизор", None

    text = f"🍾 <b>Магарычи ({len(rows)})</b>\n"
    shown: list[int] = []
    for group in _group(rows):
        header = f"\n<b>{escape(group[0]['debtor_name'])}</b> — {len(group)}\n"
        for row in group:
            line = f"  {row['id']}. {escape(row['reason'])} · {_age(row['created_at'])}\n"
            if len(shown) == MAX_BUTTONS or len(text) + len(header) + len(line) > MAX_LIST_CHARS:
                break
            text += header + line
            header = ""
            shown.append(row["id"])

    if len(shown) < len(rows):
        text += f"\n<i>…и ещё {len(rows) - len(shown)}</i>\n"
    text += "\n<i>Проставился? Жми на номер.</i>"

    buttons = [InlineKeyboardButton(f"✅ {i}", callback_data=f"magarych:{i}") for i in shown]
    return text, InlineKeyboardMarkup([buttons[i:i + 5] for i in range(0, len(buttons), 5)])


def _render_top(chat_id: int) -> str:
    rows = storage.list_magarych(chat_id)
    if not rows:
        return "🍾 Магарычей ещё не было."

    text = "🏆 <b>Рейтинг магарычей</b>\n\n"
    for place, group in enumerate(_group(rows)[:10], 1):
        closed = sum(1 for r in group if r["closed_at"])
        text += (
            f"{place}. <b>{escape(group[0]['debtor_name'])}</b> — всего {len(group)}, "
            f"проставился {closed}, должен {len(group) - closed}\n"
        )

    history = sorted((r for r in rows if r["closed_at"]), key=lambda r: r["closed_at"], reverse=True)
    if history:
        text += "\n📜 <b>Последние закрытые</b>\n"
        for r in history[:HISTORY_LIMIT]:
            date = datetime.fromisoformat(r["closed_at"]).astimezone(CHISINAU_TZ).strftime("%d.%m.%Y")
            text += f"  {date} · {escape(r['debtor_name'])} — {escape(r['reason'])}\n"
    return text


async def _is_admin(update: Update) -> bool:
    chat = update.effective_chat
    if chat.type == chat.PRIVATE:
        return True
    # Анонимный админ пишет от имени самой группы
    sender_chat = update.message.sender_chat
    if sender_chat:
        return sender_chat.id == chat.id
    member = await chat.get_member(update.effective_user.id)
    return member.status in (member.ADMINISTRATOR, member.OWNER)


async def _delete(update: Update, record_id: int) -> None:
    chat_id = update.effective_chat.id
    row = storage.get_magarych(chat_id, record_id)
    if not row:
        await update.message.reply_text(f"❓ Записи №{record_id} нет.")
        return
    # Все анонимные админы приходят с одним общим ID, поэтому их проверяет _is_admin
    is_author = not update.message.sender_chat and row["created_by"] == update.effective_user.id
    if not is_author and not await _is_admin(update):
        await update.message.reply_text("🚫 Удалить запись может только её автор или админ.")
        return
    storage.delete_magarych(chat_id, record_id)
    await update.message.reply_html(
        f"🗑 Удалено: <b>{escape(row['debtor_name'])}</b> — {escape(row['reason'])}"
    )


async def magarych(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/magarych — счётчик того, кто за что должен проставиться."""
    message = update.message
    chat_id = update.effective_chat.id
    args = [a.lower() for a in context.args or []]

    try:
        if not args:
            text, keyboard = _render_list(chat_id)
            await message.reply_html(text, reply_markup=keyboard)
            return
        if args in (["top"], ["топ"]):
            await message.reply_html(_render_top(chat_id))
            return
        if args == ["help"]:
            await message.reply_html(HELP)
            return
        if args[0] == "del" and len(args) <= 2:
            if len(args) == 2 and re.fullmatch(r"[0-9]{1,9}", args[1]):
                await _delete(update, int(args[1]))
            else:
                await message.reply_text("❓ Укажи номер записи: /magarych del 3")
            return

        parsed = _parse_new(message)
        if not parsed:
            await message.reply_html("❓ Напиши, кто и за что должен.\n\n" + HELP)
            return
        (debtor_id, username, name), reason = parsed
        if len(reason) > MAX_REASON:
            await message.reply_text(f"⚠️ Слишком длинно, уложись в {MAX_REASON} символов.")
            return

        record_id = storage.add_magarych(
            chat_id, debtor_id, username, name, reason, update.effective_user.id
        )
        await message.reply_html(
            f"🍾 Записал №{record_id}: <b>{escape(name)}</b> должен проставиться за: {escape(reason)}"
        )
    except sqlite3.Error as e:
        logger.error(f"Magarych DB error: {type(e).__name__}: {e}")
        await message.reply_text("⚠️ Не удалось обратиться к базе. Попробуй позже!")


async def magarych_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопка ✅: magarych:{id}"""
    query = update.callback_query
    chat = update.effective_chat
    record_id = int(query.data.split(":")[1])

    try:
        row = storage.get_magarych(chat.id, record_id)
        if row and not row["closed_at"] and _is_debtor(row, query.from_user):
            await query.answer("😏 Свой магарыч закрыть нельзя, пусть подтвердят друзья.", show_alert=True)
            return
        closed = storage.close_magarych(chat.id, record_id, query.from_user.id)
        text, keyboard = _render_list(chat.id)
    except sqlite3.Error as e:
        logger.error(f"Magarych DB error: {type(e).__name__}: {e}")
        await query.answer("⚠️ Не удалось обратиться к базе. Попробуй позже!", show_alert=True)
        return

    await query.answer("✅ Закрыто!" if closed else "Эта запись уже закрыта или удалена.")
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
    except BadRequest as e:  # список не изменился или сообщение слишком старое
        logger.debug(f"Magarych list not edited: {e}")

    if closed:
        await context.bot.send_message(
            chat_id=chat.id,
            message_thread_id=getattr(query.message, "message_thread_id", None)
            if getattr(query.message, "is_topic_message", False) else None,
            text=(
                f"🎉 <b>{escape(row['debtor_name'])}</b> проставился за: {escape(row['reason'])}\n"
                f"<i>Подтверждает {escape(query.from_user.full_name)}</i>"
            ),
            parse_mode="HTML",
        )


async def migrate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Переносит записи, когда группа становится супергруппой."""
    message = update.message
    if message.migrate_to_chat_id:
        storage.migrate_chat(message.chat.id, message.migrate_to_chat_id)
    elif message.migrate_from_chat_id:
        storage.migrate_chat(message.migrate_from_chat_id, message.chat.id)
