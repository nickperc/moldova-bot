import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram.error import ChatMigrated, Forbidden, TimedOut

from moldovabot import config, storage
from moldovabot.handlers import alerts as a
from moldovabot.timeutil import CHISINAU_TZ

DAY = datetime(2026, 12, 28, 12, 0, tzinfo=CHISINAU_TZ)
NIGHT = DAY.replace(hour=2)


def warning(area="MD022", level="2; yellow; Moderate", kind="4; Fog", expires="2026-12-28T20:00:00+02:00", **alert):
    def info(language, text):
        return {
            "language": language, "event": "Fog", "description": text, "onset": "2026-12-27T16:00:12+02:00",
            "expires": expires, "area": [{"geocode": [{"value": area, "valueName": "EMMA_ID"}]}],
            "parameter": [{"valueName": "awareness_level", "value": level},
                          {"valueName": "awareness_type", "value": kind}],
        }
    return {"alert": {"status": "Actual", "msgType": "Alert",
                      "info": [info("en-GB", "fog"), info("ro-MD", "ceață <200\nm")], **alert}}


def quake(mag=5.3, time="2026-12-28T00:48:10.5Z", unid="q1"):
    return {"features": [{"properties": {"unid": unid, "mag": mag, "time": time, "depth": 120.8,
                                         "lat": 45.7, "lon": 26.6, "flynn_region": "ROMANIA"}}]}


class ParseTest(unittest.TestCase):
    def weather(self, *warnings):
        return a.parse_weather({"warnings": list(warnings)}, DAY)

    def test_weather(self):
        alert, = self.weather(warning())
        self.assertIn("Туман · Кишинёв", alert.text)
        self.assertIn("🟡 Жёлтый уровень · с 16:00 27.12 до 20:00 28.12", alert.text)
        self.assertIn("ceață &lt;200 m", alert.text)
        self.assertFalse(alert.urgent)
        self.assertTrue(self.weather(warning(level="3; orange; Severe"))[0].urgent)

    def test_weather_skips_other_areas_expired_green_and_cancelled(self):
        self.assertEqual(self.weather(
            warning(area="MD042"), warning(expires="2026-12-28T10:00:00+02:00"),
            warning(level="1; green; Minor"), warning(msgType="Cancel"), warning(status="Test")), [])

    def test_reissued_warning_has_same_key(self):
        self.assertEqual(len(self.weather(warning(identifier="1"), warning(identifier="2"))), 1)

    def test_quake(self):
        alert, = a.parse_quakes(quake())
        self.assertIn("Землетрясение 5,3", alert.text)
        self.assertIn("Румыния, 227 км от Кишинёва", alert.text)
        self.assertIn("02:48 28.12", alert.text)
        self.assertTrue(alert.urgent)
        self.assertFalse(a.parse_quakes(quake(4.6))[0].urgent)
        self.assertEqual(a.parse_quakes({}), [])

    def test_air(self):
        def air(index):
            return {"current": {"time": "2026-12-28T20:00", "european_aqi": index, "pm2_5": 50.9, "pm10": 55.2}}
        self.assertEqual(a.parse_air(air(59)), [])
        self.assertEqual(a.parse_air({"current": {"european_aqi": None}}), [])
        alert, = a.parse_air(air(60))
        self.assertIn("плохой", alert.text)
        self.assertEqual(alert.key, "2026-12-28")
        self.assertIn("крайне плохой", a.parse_air(air(130))[0].text)


class FrostTest(unittest.TestCase):
    def frost(self, night=5.0, rain=0.0, code=3, before=5.0):
        start = datetime(2026, 12, 25)
        times = [start + timedelta(hours=i) for i in range(24 * 5)]
        tonight = datetime(2026, 12, 28, 12)
        data = {"hourly": {
            "time": [t.isoformat() for t in times],
            "temperature_2m": [night if t >= tonight else before for t in times],
            "precipitation": [rain if t == tonight else 0 for t in times],
            "weather_code": [code] * len(times),
        }}
        return [x.text.split("\n")[:2] for x in a.parse_frost(data, DAY.replace(hour=19))]

    def test_reasons(self):
        self.assertEqual(self.frost(5), [])
        self.assertEqual(self.frost(-5, before=-3), [])                 # обычная зимняя ночь
        self.assertIn("скользко", self.frost(-8, rain=2, before=-3)[0][0])
        self.assertIn("до −8°", self.frost(-8, rain=2, before=-3)[0][1])
        self.assertIn("ледяной дождь", self.frost(1, code=66)[0][0])
        self.assertIn("сильный мороз", self.frost(-12, before=-3)[0][0])
        self.assertIn("заморозки", self.frost(-2)[0][0])


class PriceTest(unittest.TestCase):
    def rates(self, now, yesterday, week, week_before):
        days = {0: now, 1: yesterday, 7: week, 8: week_before}
        return [x.text for x in a.parse_rates({d: {"USD": v} for d, v in days.items()}, date(2026, 12, 28))]

    def test_rates(self):
        self.assertEqual(self.rates(18.05, 18, 18, 18), [])
        text, = self.rates(18.36, 18, 18, 18)
        self.assertIn("Доллар: курс вырос на 2,0% за день", text)
        self.assertIn("18,00 → <b>18,36</b>", text)
        self.assertIn("bnm.md", text)
        self.assertIn("упал на 2,2% за неделю", self.rates(17.6, 17.7, 18, 18)[0])
        self.assertEqual(self.rates(17.5, 17.6, 18, 18), [])            # порог перейдён ещё вчера

    def test_fuel(self):
        def step(state, gasoline, days, diesel=27.0):
            return a.update_fuel(state, {"gasoline": gasoline, "diesel": diesel}, DAY + timedelta(days=days))
        state, alerts = step({}, 28.0, 0)
        self.assertEqual(alerts, [])                                    # не с чем сравнивать
        state, alerts = step(state, 28.3, 2)
        self.assertEqual(alerts, [])
        state, alerts = step(state, 28.5, 4)                            # понемногу набралось 0,50
        self.assertIn("Бензин-95: <b>28,50</b> лей (▲ +0,50)", alerts[0].text)
        self.assertIn("Дизель: <b>27,00</b> лей (без изменений)", alerts[0].text)
        self.assertIn("сравнение с 28.12", alerts[0].text)
        state, again = step(state, 28.5, 4.5)
        self.assertEqual(again[0].key, alerts[0].key)                   # то же событие, не новое
        state, alerts = step(state, 28.5, 6)
        self.assertEqual(alerts, [])
        state, alerts = step(state, 27.9, 7)
        self.assertIn("▼ −0,60", alerts[0].text)
        self.assertEqual(step(state, 35, 60)[1], [])                    # слишком старая база

    def test_fuel_median(self):
        rows = [{"gasoline": 28.0, "diesel": 27.0}] * 60 + [{"gasoline": None, "diesel": 0}, {"gasoline": 99, "diesel": 99}]
        self.assertEqual(a.fuel_prices_median(rows), {"gasoline": 28.0, "diesel": 27.0})
        with self.assertRaises(ValueError):
            a.fuel_prices_median(rows[:10])


class DeliveryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(config, "DB_PATH", os.path.join(tmp.name, "t.db"))
        p.start()
        self.addCleanup(p.stop)
        storage.init_db()
        self.bot = SimpleNamespace(send_message=AsyncMock(), send_poll=AsyncMock())

    async def check(self, kind, alerts, now=DAY):
        self.bot.send_message.reset_mock()
        with patch.object(a, "fetch_alerts", AsyncMock(return_value=alerts)) as fetch, \
             patch.object(a, "now_chisinau", return_value=now):
            await a.check_alerts(SimpleNamespace(bot=self.bot, job=SimpleNamespace(data=kind)))
        return self.bot.send_message.await_count, fetch.await_count

    async def test_only_subscribed_chats_and_once(self):
        alert = [a.Alert("k", "t")]
        self.assertEqual(await self.check("weather", alert), (0, 0))    # без подписчиков сайт не трогаем
        storage.toggle_alert(-1, "weather")
        storage.toggle_alert(-2, "weather")
        storage.toggle_alert(-3, "air")
        self.assertEqual(await self.check("weather", alert), (2, 1))
        self.assertEqual((await self.check("weather", alert))[0], 0)
        self.assertEqual((await self.check("weather", [a.Alert("k2", "t")]))[0], 2)

    async def test_night_sends_urgent_now_and_rest_in_the_morning(self):
        storage.toggle_alert(-1, "weather")
        alerts = [a.Alert("calm", "t"), a.Alert("storm", "t", urgent=True)]
        self.assertEqual((await self.check("weather", alerts, NIGHT))[0], 1)
        self.assertEqual((await self.check("weather", alerts, DAY))[0], 1)
        self.assertEqual([a.is_night(DAY.replace(hour=h)) for h in (22, 23, 0, 7, 8)], [False, True, True, True, False])

    async def test_quakes_before_subscription_are_skipped(self):
        storage.toggle_alert(-1, "quake")
        now = datetime.now(timezone.utc)
        old = a.Alert("old", "t", happened=now - timedelta(hours=1))
        new = a.Alert("new", "t", happened=now + timedelta(minutes=1))
        self.assertEqual((await self.check("quake", [old, new]))[0], 1)
        self.bot.send_poll.assert_awaited_once()

    async def test_failures(self):
        for chat in (-1, -2):
            storage.toggle_alert(chat, "weather")
        alert = [a.Alert("k", "t")]
        # Сбой в одном чате не мешает другому, и попытка повторится
        self.bot.send_message.side_effect = [TimedOut(), None]
        self.assertEqual((await self.check("weather", alert))[0], 2)
        self.bot.send_message.side_effect = None
        self.assertEqual((await self.check("weather", alert))[0], 1)

        self.bot.send_message.side_effect = [ChatMigrated(-100), Forbidden("kicked")]
        await self.check("weather", [a.Alert("k2", "t")])
        self.assertEqual([c for c, _ in storage.alert_chats("weather")], [-100])

    async def test_frost_and_fuel_sources_wait_for_their_hours(self):
        with patch.object(a, "_get_json", AsyncMock()) as get, patch.object(a, "now_chisinau", return_value=NIGHT):
            self.assertEqual(await a.fetch_alerts("frost"), [])
            self.assertEqual(await a.fetch_alerts("fuel"), [])
            get.assert_not_called()

    async def test_fuel_state_survives_restart(self):
        def rows(price):
            return [{"gasoline": price, "diesel": 27.0}] * 60
        with patch.object(a, "now_chisinau", return_value=DAY), \
             patch.object(a, "_get_json", AsyncMock(side_effect=[rows(28.0), rows(29.0)])):
            self.assertEqual(await a.fetch_alerts("fuel"), [])
            self.assertEqual(len(await a.fetch_alerts("fuel")), 1)

    async def test_menu_toggle(self):
        async def press():
            query = SimpleNamespace(data="alerts:toggle:air", answer=AsyncMock(), edit_message_text=AsyncMock())
            await a.alerts_callback(SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=-1)), None)
            return query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[2][0].text
        self.assertEqual(await press(), "✅ Плохой воздух")
        self.assertEqual(await press(), "⬜ Плохой воздух")
        self.assertEqual(storage.chat_alerts(-1), set())

    async def test_now_survives_broken_sources(self):
        with patch.object(a, "_get_json", AsyncMock(side_effect=ValueError("HTTP 500"))):
            self.assertEqual((await a.build_now()).count("нет данных"), 3)


if __name__ == "__main__":
    unittest.main()
