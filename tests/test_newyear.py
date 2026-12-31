import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram.error import BadRequest, Forbidden, RetryAfter, TimedOut

from moldovabot import config, storage
from moldovabot.handlers import newyear as n

UTC = timezone.utc
CHAT = -100


class Clock:
    """Часы, которые идут только во время сна и запросов к Telegram."""
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)


class FakeBot:
    def __init__(self, clock, delay=0.1):
        self.clock, self.delay, self.log, self.errors = clock, delay, [], {}

    async def _call(self, kind, text, chat_id):
        self.log.append((self.clock.now, kind, text, chat_id))
        self.clock.now += timedelta(seconds=self.delay)
        if text in self.errors:
            raise self.errors[text]
        return SimpleNamespace(message_id=7, video=SimpleNamespace(file_id="FILE"))

    async def send_message(self, chat_id, text, **kw):
        return await self._call("send", text, chat_id)

    async def edit_message_text(self, text, chat_id, message_id):
        return await self._call("edit", text, chat_id)

    async def send_video(self, chat_id, video, **kw):
        return await self._call("video", str(video), chat_id)


class NewYearTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock = Clock(datetime(2026, 12, 31, 19, 58, 15, tzinfo=UTC))
        self.bot = FakeBot(self.clock)
        for p in (patch.object(config, "DB_PATH", os.path.join(tmp.name, "t.db")),
                  patch.object(n, "_utcnow", self.clock), patch.object(n.asyncio, "sleep", self.clock.sleep)):
            p.start()
            self.addCleanup(p.stop)
        storage.init_db()

    async def run_check(self, key="abu_dhabi"):
        await n.check_new_year(SimpleNamespace(bot=self.bot, job=SimpleNamespace(data=key)))

    def test_midnights_are_an_hour_apart(self):
        got = [n.next_midnight(c, self.clock.now).astimezone(UTC).hour for c in n.CITIES.values()]
        self.assertEqual(got, [20, 21, 22])
        late = datetime(2026, 12, 31, 20, 5, tzinfo=UTC)
        self.assertEqual(n.next_midnight(n.CITIES["abu_dhabi"], late).year, 2027)
        self.assertEqual(n.next_midnight(n.CITIES["abu_dhabi"], late + timedelta(minutes=6)).year, 2028)

    async def test_show_is_on_time(self):
        storage.toggle_alert(CHAT, n.KIND)
        await self.run_check()
        midnight = datetime(2026, 12, 31, 20, 0, tzinfo=UTC)
        times = [((t - midnight).total_seconds(), kind) for t, kind, *_ in self.bot.log]
        self.assertEqual(times[:17], [(-90, "send"), (-60, "send")]
                         + [(-s, "edit") for s in (50, 40, 30, 20, *range(10, 0, -1))] + [(0, "send")])
        last_minute = [s for s, _ in times if s >= -60]
        self.assertLess(len(last_minute), 20)       # лимит Telegram для групп
        texts = [x[2] for x in self.bot.log]
        self.assertIn("ВНИМАНИЕ", texts[0])
        self.assertEqual(texts[1:16], list(n.DIGITS.values()))
        self.assertIn("АБУ-ДАБИ", texts[16])
        self.assertIn("2027", texts[16])
        self.assertEqual(texts[17], "🎆")
        self.assertTrue(texts[18].endswith("abu_dhabi.mp4"))
        self.assertEqual(len(texts), 20)

        await self.run_check()      # перезапуск: второй раз не поздравляем
        self.assertEqual(len(self.bot.log), 20)

    async def test_moldova_has_one_countdown_and_two_greetings(self):
        storage.toggle_alert(CHAT, n.KIND)
        self.clock.now = datetime(2026, 12, 31, 21, 58, 15, tzinfo=UTC)
        await self.run_check("chisinau")
        texts = [x[2] for x in self.bot.log]
        self.assertEqual(texts.count(n.DIGITS[10]), 1)
        self.assertIn("КИШИНЁВ!", texts[16])
        self.assertIn("ЧИШМИКИОЙ!", texts[17])
        self.assertTrue(texts[19].endswith("chisinau.mp4") and texts[20].endswith("cismichioi.mp4"))
        times = [x[0] for x in self.bot.log]
        busiest = max(sum(t <= x < t + timedelta(seconds=60) for x in times) for t in times)
        self.assertLessEqual(busiest, 20)           # лимит Telegram для групп

    async def test_ordinary_evening_and_unsubscribed(self):
        await self.run_check()
        storage.toggle_alert(CHAT, n.KIND)
        self.clock.now = datetime(2026, 12, 30, 19, 58, 45, tzinfo=UTC)
        await self.run_check()
        self.assertEqual(self.bot.log, [])

    async def test_restart_during_countdown(self):
        storage.toggle_alert(CHAT, n.KIND)
        self.clock.now = datetime(2026, 12, 31, 19, 59, 55, tzinfo=UTC)
        await self.run_check()
        self.assertEqual([x[2] for x in self.bot.log[:5]], [n.DIGITS[i] for i in (5, 4, 3, 2, 1)])

    async def test_slow_telegram_skips_digits(self):
        storage.toggle_alert(CHAT, n.KIND)
        self.bot.delay = 1.9
        await self.run_check()
        greeting = next(t for t, _, text, _ in self.bot.log if "С НОВЫМ" in text)
        self.assertLess((greeting - datetime(2026, 12, 31, 20, 0, tzinfo=UTC)).total_seconds(), 1.5)

    async def test_errors_do_not_stop_the_show(self):
        storage.toggle_alert(CHAT, n.KIND)
        self.bot.errors = {n.DIGITS[5]: RetryAfter(3), "🎆": TimedOut(), str(n.VIDEO_DIR / "abu_dhabi.mp4"): TimedOut()}
        await self.run_check()
        self.assertTrue(any("С НОВЫМ" in x[2] for x in self.bot.log))
        self.assertEqual(self.bot.log[-1][2], "🎉")

    async def test_flood_limit_delays_the_greeting(self):
        storage.toggle_alert(CHAT, n.KIND)
        send, failed = self.bot.send_message, []

        async def limited(chat_id, text, **kw):
            if "С НОВЫМ" in text and not failed:
                failed.append(text)
                raise RetryAfter(3)
            return await send(chat_id, text, **kw)

        self.bot.send_message = limited
        await self.run_check()
        self.assertTrue(failed)
        self.assertTrue(any("С НОВЫМ" in x[2] for x in self.bot.log))

    async def test_removed_from_chat(self):
        storage.toggle_alert(CHAT, n.KIND)
        self.bot._call = AsyncMock(side_effect=Forbidden("kicked"))
        await self.run_check()
        self.assertEqual(storage.alert_chats(n.KIND), [])

    async def test_video_is_uploaded_once(self):
        for _ in range(2):
            await n._send_video(self.bot, CHAT, None, "istanbul")
        self.assertEqual(self.bot.log[1][2], "FILE")
        self.bot.errors = {"FILE": BadRequest("wrong file identifier")}
        await n._send_video(self.bot, CHAT, None, "istanbul")
        self.assertTrue(self.bot.log[-1][2].endswith("istanbul.mp4"))

    async def test_test_does_not_spend_the_real_one(self):
        storage.toggle_alert(CHAT, n.KIND)
        n._testing.add(CHAT)
        await n._run_test(SimpleNamespace(bot=self.bot, job=SimpleNamespace(data=(CHAT, None, "abu_dhabi"))))
        self.assertIn("Проверка", self.bot.log[0][2])
        self.assertNotIn(CHAT, n._testing)
        self.assertFalse(storage.alert_was_sent(CHAT, n.KIND, "abu_dhabi:2027"))

    async def test_menu_and_buttons(self):
        text, keyboard = n._menu(CHAT)
        self.assertIn("Абу-Даби — 31.12.2026 в 22:00", text)
        self.assertIn("Кишинёв и Чишмикиой — 01.01.2027 в 00:00", text)
        query = SimpleNamespace(data="newyear:toggle", message=None, answer=AsyncMock(), edit_message_text=AsyncMock())
        await n.newyear_callback(SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=CHAT)), None)
        self.assertIn("Включено", query.edit_message_text.await_args.args[0])

    def test_files(self):
        for key in [video for c in n.CITIES.values() for _, _, video in c.greetings]:
            self.assertGreater((n.VIDEO_DIR / f"{key}.mp4").stat().st_size, 100_000)


if __name__ == "__main__":
    unittest.main()
