import os
import tempfile
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram import Chat, Message, MessageEntity, Update, User

from moldovabot import config, storage
from moldovabot.handlers import magarych as m

CHAT = -100
VASYA = User(1, "Вася", False, username="Vasya")
PETYA = User(2, "Петя", False)
ANYA = User(3, "Аня", False)


def msg(text, user=PETYA, reply=None, entities=(), chat_id=CHAT, **kw):
    return Message(1, datetime.now(timezone.utc), Chat(chat_id, "supergroup"), from_user=user,
                   text=text, reply_to_message=reply, entities=entities, **kw)


class MagarychTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(config, "DB_PATH", os.path.join(tmp.name, "sub", "t.db"))
        p.start()
        self.addCleanup(p.stop)
        storage.init_db()

    async def send(self, text, status="member", **kw):
        message = msg(text, **kw)
        ctx = SimpleNamespace(args=text.split()[1:])
        with patch.object(Message, "reply_html", AsyncMock()) as h, \
             patch.object(Message, "reply_text", AsyncMock()) as t, \
             patch.object(Chat, "get_member", AsyncMock(return_value=SimpleNamespace(
                 status=status, ADMINISTRATOR="administrator", OWNER="creator"))):
            await m.magarych(Update(1, message=message), ctx)
        self.assertEqual(h.call_count + t.call_count, 1)
        return (h.call_args or t.call_args)[0][0]

    async def press(self, record_id, user, chat_id=CHAT):
        query = SimpleNamespace(data=f"magarych:{record_id}", from_user=user, message=None,
                                answer=AsyncMock(), edit_message_text=AsyncMock())
        ctx = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
        await m.magarych_callback(
            SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=chat_id)), ctx)
        return query, ctx.bot.send_message

    def rows(self, chat_id=CHAT):
        return storage.list_magarych(chat_id)

    async def test_add_by_username_name_and_reply(self):
        await self.send("/magarych @vasya новый телевизор")
        await self.send("/magarych Коля машина")
        await self.send("/magarych новая работа", reply=msg("купил!", VASYA))
        got = [(r["debtor_id"], r["debtor_name"], r["reason"]) for r in self.rows()]
        self.assertEqual(got, [(None, "vasya", "новый телевизор"), (None, "Коля", "машина"),
                               (1, "Вася", "новая работа")])
        # @vasya и ответ Васе — один человек
        self.assertIn("— 2", await self.send("/magarych"))

    async def test_text_mention_with_two_word_name(self):
        ira = User(7, "Ира", False, last_name="Попа")
        ent = MessageEntity(MessageEntity.TEXT_MENTION, 10, 8, user=ira)
        await self.send("/magarych Ира Попа отпуск", entities=[ent])
        self.assertEqual((self.rows()[0]["debtor_id"], self.rows()[0]["reason"]), (7, "отпуск"))

    async def test_incomplete_input_adds_nothing(self):
        for text in ("/magarych телевизор", "/magarych @vasya", "/magarych del x", "/magarych Вася " + "а" * 151):
            await self.send(text)
        self.assertEqual(self.rows(), [])

    async def test_forum_topic_and_bot_replies_are_not_debtors(self):
        from telegram import ForumTopicCreated
        topic = msg(None, VASYA, forum_topic_created=ForumTopicCreated("тема", 1))
        await self.send("/magarych телевизор", reply=topic)
        await self.send("/magarych телевизор", reply=msg("hi", User(9, "Bot", True)))
        self.assertEqual(self.rows(), [])

    async def test_debtor_cannot_close_own(self):
        await self.send("/magarych @vasya телевизор")
        await self.send("/magarych работа", reply=msg("x", VASYA))
        for r in self.rows():
            query, announce = await self.press(r["id"], VASYA)
            self.assertTrue(query.answer.call_args.kwargs["show_alert"])
            announce.assert_not_called()
        self.assertFalse(any(r["closed_at"] for r in self.rows()))

    async def test_close_once_and_history(self):
        await self.send("/magarych @vasya телевизор")
        _, first = await self.press(1, ANYA)
        _, second = await self.press(1, PETYA)
        first.assert_called_once()
        second.assert_not_called()
        self.assertEqual(self.rows()[0]["closed_by"], ANYA.id)
        self.assertNotIn("телевизор ·", await self.send("/magarych"))
        self.assertIn("телевизор", await self.send("/magarych top"))

    async def test_chats_are_isolated(self):
        await self.send("/magarych @vasya телевизор")
        _, announce = await self.press(1, ANYA, chat_id=-200)
        announce.assert_not_called()
        await self.send("/magarych del 1", chat_id=-200)
        self.assertEqual(len(self.rows()), 1)
        self.assertIsNone(self.rows()[0]["closed_at"])

    async def test_delete_rights(self):
        for _ in range(3):
            await self.send("/magarych @vasya телевизор", user=PETYA)
        await self.send("/magarych del 1", user=ANYA)
        self.assertEqual(len(self.rows()), 3)
        await self.send("/magarych del 1", user=PETYA)
        await self.send("/magarych del 2", user=ANYA, status="administrator")
        await self.send("/magarych del 3", user=ANYA, sender_chat=Chat(CHAT, "supergroup"))
        self.assertEqual(self.rows(), [])

    async def test_html_is_escaped(self):
        text = await self.send("/magarych Вася <b>TV & Co")
        self.assertIn("&lt;b&gt;TV &amp; Co", text)
        self.assertIn("&lt;b&gt;TV &amp; Co", await self.send("/magarych"))

    async def test_long_list_fits_telegram_limits(self):
        for i in range(60):
            storage.add_magarych(CHAT, None, None, f"Имя{i}" + "&" * 50, "<" * 150, 2)
        text, keyboard = m._render_list(CHAT)
        self.assertLess(len(text), 4096)
        self.assertIn("и ещё", text)
        self.assertTrue(keyboard.inline_keyboard)

    async def test_group_migration_keeps_records(self):
        await self.send("/magarych @vasya телевизор")
        await m.migrate(Update(1, message=msg(None, migrate_to_chat_id=-300)), None)
        self.assertEqual((len(self.rows()), len(self.rows(-300))), (0, 1))


if __name__ == "__main__":
    unittest.main()
