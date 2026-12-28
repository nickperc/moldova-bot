import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram.error import BadRequest

from moldovabot.handlers import curs as c

DAY = "2026-12-27"


def prov(buy, sell, expired=False, date=DAY, cur="USD"):
    return {"date": date, "expired": expired, "rates": {cur: {"buy": str(buy), "sell": str(sell)}}}


def office(title, address="str. Test 1, mun. Chișinău", type="exchange_office"):
    return {"title": title, "address": address, "type": type}


OFFICES = {
    "bnm": office("НБМ", type="central_bank"),
    "bank": office("Zeta <Bank> & Co", type="bank_main_office"),
    "a": office("A CSV"), "b": office("B CSV"), "old": office("Old CSV"),
    "balti": office("Balti CSV", "str. Test 2, mun. Bălți"),
}
RATES = {
    "bnm": prov(18.80, 18.80),
    "bank": prov(18.60, 18.90),
    "a": prov(18.30, 18.84),
    "b": prov(18.30, 18.84),
    "old": prov(18.70, 18.82, expired=True),
    "balti": prov(18.79, 18.81),
}
PAGE = 'x = {"rates": {}, "offices": {"a": {"title": "A {CSV}", "address": "mun. Chi\\u0219in\\u0103u"}}, "z": 1}'


class CalcTest(unittest.TestCase):
    def test_buy_highest_first_grouped_closed_last(self):
        got = [(o.rate, o.title, o.others, o.closed) for o in c.best_offers(RATES, OFFICES, "USD", "buy")]
        self.assertEqual(got, [(18.6, "Zeta <Bank> & Co", 0, False), (18.3, "A CSV", 1, False),
                               (18.7, "Old CSV", 0, True)])

    def test_sell_lowest_first(self):
        self.assertEqual([o.rate for o in c.best_offers(RATES, OFFICES, "USD", "sell")], [18.84, 18.9, 18.82])

    def test_same_rate_prefers_active_office(self):
        rates = {"old": prov(18.3, 18.84, expired=True), "b": prov(18.3, 18.84)}
        offer, = c.best_offers(rates, OFFICES, "USD", "buy")
        self.assertEqual((offer.title, offer.closed, offer.others), ("B CSV", False, 0))   # закрытый не считаем

    def test_previous_day_unknown_office_and_broken_values_are_skipped(self):
        rates = {"a": prov(18.3, 18.84), "b": prov(18.9, 18.1, expired=True, date="2026-12-26"),
                 "nobody": prov(18.9, 18.8), "bank": prov("", 0), "old": {"date": DAY}}
        for side in ("buy", "sell"):
            self.assertEqual([o.title for o in c.best_offers(rates, OFFICES, "USD", side)], ["A CSV"])

    def test_after_midnight_only_official_rate_has_new_date(self):
        rates = {"bnm": prov(18.78, 18.78, date="2026-12-28"), "a": prov(18.3, 18.84)}
        self.assertEqual([o.title for o in c.best_offers(rates, OFFICES, "USD", "buy")], ["A CSV"])
        for text in [c.render(rates, OFFICES, c.Request(currency="USD"), mode)[0] for mode in "sfa"]:
            self.assertIn("27.12.2026", text)
            self.assertIn("пунктов: 1", text)

    def test_morning_mix_keeps_valid_rates_of_previous_day(self):
        rates = {"a": prov(18.3, 18.84, date="2026-12-28"), "b": prov(18.5, 18.9),
                 "old": prov(18.7, 18.8, expired=True)}
        self.assertEqual([o.title for o in c.best_offers(rates, OFFICES, "USD", "buy")], ["B CSV", "A CSV"])

    def test_no_warning_when_many_offices(self):
        rates = {f"x{i}": prov(18.3, 18.84) for i in range(10)}
        self.assertEqual(c._few_note(rates, {k: office(k) for k in rates}), [])

    def test_only_chisinau_municipality(self):
        addresses = {
            "city": "str. Ismail 33, mun. Chișinău",
            "suburb": "str. 60 ani ai Biruinţei 11, or. Cricova, mun. Chișinău",
            "hincesti": "str. Chișinăului 8/A, mun. Hîncești, r-ul Hîncești",
            "chetrosu": "str. Chișinău 95, s. Chetrosu, r-ul Anenii-Noi",
        }
        offices = {k: office(k, a) for k, a in addresses.items()}
        levels = c.rate_levels({k: prov(18.3, 18.78) for k in offices}, offices, "USD", "sell")
        self.assertEqual([o["title"] for o, _ in levels[18.78]], ["city", "suburb"])

    def test_better_closed_rate_is_added_after_top(self):
        # Как Victoriabank: 19,91 лучше третьего места, но уже закрыт
        offices = {k: office(k) for k in ("p1", "p2", "p3", "p4", "shut", "worse")}
        rates = {"p1": prov(19.97, 20.1), "p2": prov(19.96, 20.1), "p3": prov(19.90, 20.1), "p4": prov(19.8, 20.1),
                 "shut": prov(19.91, 20.1, expired=True), "worse": prov(19.85, 20.1, expired=True)}
        got = [(o.title, o.closed) for o in c.best_offers(rates, offices, "USD", "buy")]
        self.assertEqual(got, [("p1", False), ("p2", False), ("p3", False), ("shut", True)])
        text = c.build_message(rates, offices, c.Request(currency="USD"))
        self.assertIn("🔒 <b>19,91</b> — shut", text)
        self.assertNotIn("🏦", text)

        del rates["shut"]
        self.assertEqual(len(c.best_offers(rates, offices, "USD", "buy")), 3)

    def test_suspicious_sell_rate_is_dropped(self):
        rates = {"bnm": prov(20.08, 20.08), "a": prov(19.6, 20.12), "b": prov(19.6, 20.12),
                 "bank": prov(19.1, 19.70)}
        self.assertEqual([o.rate for o in c.best_offers(rates, OFFICES, "USD", "sell")], [20.12])

    def test_market_below_official_rate_is_kept(self):
        # Рубли обменники продают дешевле курса НБМ — это не ошибка
        rates = {"bnm": prov(.2284, .2284, cur="RUB"), "a": prov(.19, .22, cur="RUB"),
                 "b": prov(.19, .22, cur="RUB"), "bank": prov(.19, .21, cur="RUB")}
        self.assertEqual([o.rate for o in c.best_offers(rates, OFFICES, "RUB", "sell")], [.21, .22])

    def test_parse_args(self):
        R = c.Request
        for text, want in {
            "": (R(), ""), "usd": (R(currency="USD"), ""), "100 USD": (R(100, "USD"), ""),
            "eur 50,5": (R(50.5, "EUR"), ""), "1 000 ron": (R(1000, "RON"), ""), "100usd": (R(100, "USD"), ""),
            "100": (R(100), ""), "all": (R(summary=True), ""), "ВСЕ": (R(summary=True), ""),
            "balti": (R(), "balti"), "100 usd Бельцы": (R(100, "USD"), "бельцы"),
            "Новые Анены 1 000 eur": (R(1000, "EUR"), "новые анены"), "all orhei": (R(summary=True), "orhei"),
            "anenii-noi": (R(), "anenii-noi"),
            "0 usd": None, "0,001 usd": None, "-5 usd": None, "100 jpy": None, "help": None, "1e9 usd": None,
            "9999999999 usd": None, "100 usd eur": None, "all usd": None, "<b>": None,
        }.items():
            with self.subTest(text):
                self.assertEqual(c.parse_args(text.split()), want)

    def test_find_city(self):
        offices = {str(i): office("x", a) for i, a in enumerate([
            "str. A 1, or. Cricova, mun. Chișinău", "str. A 2, mun. Bălți", "str. A 3, mun. Hîncești, r-ul Hîncești",
            "str. A 4, or. Anenii-Noi, r-ul Anenii-Noi", "str. Chișinău 95 (nr. 2), s. Chetrosu, r-ul Anenii-Noi"])}
        for text, want in {"Bălți": "balti", "balti": "balti", "бельцы": "balti", "КИШИНЕВ": "chisinau",
                           "Кишинёв": "chisinau", "hâncești": "hincesti", "hancesti": "hincesti",
                           "новые анены": "anenii noi", "anenii-noi": "anenii noi", "chetrosu": "chetrosu",
                           "cricova": None, "комрат": None, "paris": None}.items():
            with self.subTest(text):
                self.assertEqual(c.find_city(text, offices), want)
        self.assertEqual(c.city_name("balti", offices), "Бельцы")
        self.assertEqual(c.city_name("chetrosu", offices), "Chetrosu")

    def test_other_city(self):
        request = c.Request(100, "USD", city="balti")
        for mode in "sf":
            text, _ = c.render(RATES, OFFICES, request, mode)
            self.assertIn("Бельцы", text)
            self.assertIn("Balti CSV", text)
            self.assertNotIn("A CSV", text)
            self.assertNotIn("мало", text)

    def test_other_city_without_open_offices_or_rates(self):
        closed = {**RATES, "balti": prov(18.5, 18.8, expired=True)}
        text, _ = c.render(closed, OFFICES, c.Request(city="balti"), "s")
        self.assertIn("нет открытых пунктов", text)
        self.assertIn("🔒", text)
        text, _ = c.render(RATES, OFFICES, c.Request(city="ialoveni"), "s")
        self.assertIn("нет курсов для этого города", text)

    def test_suspicious_rate_in_small_city_is_compared_with_country(self):
        rates = {"bnm": prov(20.08, 20.08), "a": prov(19.6, 20.12), "b": prov(19.6, 20.12), "balti": prov(19.1, 19.70)}
        self.assertEqual(c.best_offers(rates, OFFICES, "USD", "sell", "balti"), [])

    def test_short_shows_only_best(self):
        text, keyboard = c.render(RATES, OFFICES, c.Request(100, "USD"), "s")
        self.assertIn("Сдать: <b>1 860</b> лей — Zeta &lt;Bank&gt; &amp; Co", text)
        self.assertIn("Купить: <b>1 884</b> лей — A CSV и ещё 1", text)
        self.assertNotIn("Old CSV", text)
        self.assertEqual([b.text for b in keyboard.inline_keyboard[0]], ["📋 Подробнее", "🔄 Обновить"])

    def test_view_buttons_fit_telegram_limit(self):
        for city in [*c.CITY_NAMES, "x" * 20]:
            for mode in "sfa":
                request = c.Request(999999999.99, "USD", city=city)
                for row in c.render(RATES, OFFICES, request, mode)[1].inline_keyboard:
                    for b in row:
                        self.assertLessEqual(len(b.callback_data.encode()), 64)
                        self.assertRegex(b.callback_data, f"{c.VIEW_PATTERN}|{c.CALLBACK_PATTERN}")

    def test_message(self):
        text = c.build_message(RATES, OFFICES, c.Request(100, "USD"))
        for part in ("27.12.2026", "100 USD", "<b>1 860</b>", "Zeta &lt;Bank&gt; &amp; Co", "и ещё 1", "🔒", "🏦", "curs.md"):
            self.assertIn(part, text)
        self.assertIn("🔒 <b>1 870</b> — Old CSV", text)   # закрытый без медали
        self.assertNotIn("Balti", text)

    def test_summary(self):
        rates = {**RATES, "b": {"date": DAY, "expired": True, "rates": {
            "USD": {"buy": "18.30", "sell": "18.84"}, "RUB": {"buy": "0.1880", "sell": "0.2200"}}}}
        text = c.build_summary(rates, OFFICES, c.Request(summary=True))
        table = text.split("<pre>")[1].split("</pre>")[0].split("\n")
        rows = {line.split()[0]: line.split()[1:] for line in table[1:]}
        self.assertEqual(list(rows), list(c.CURRENCIES))
        # Открытый 18,60 важнее закрытого 18,70
        self.assertEqual(rows["USD"], ["18,60", "18,84", "18,80"])
        self.assertEqual(rows["RUB"], ["0,188*", "0,22*", "—"])
        self.assertEqual(rows["EUR"], ["—", "—", "—"])
        self.assertEqual(len({len(line) for line in table}), 1)     # колонки ровные
        self.assertIn("закрыт", text)

    def test_parse_offices(self):
        self.assertEqual(c.parse_offices(PAGE), {"a": {"title": "A {CSV}", "address": "mun. Chișinău"}})
        with self.assertRaises(ValueError):
            c.parse_offices("<html></html>")


class OfficesTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.offices = {f"x{i:02}": office(f"CSV {i:02} <x>", "str. Mitropolit Gavriil Bănulescu-Bodoni 41 (et. 1), mun. Chișinău")
                        for i in range(76)}
        self.rates = {k: prov(18.3, 18.78, expired=k == "x75") for k in self.offices}
        self.rates["bank"] = prov(18.6, 18.9)
        self.offices["bank"] = OFFICES["bank"]

    def test_buttons_only_for_shared_rates(self):
        buttons = [b for row in c._office_buttons(self.rates, self.offices, c.Request(currency="USD")) for b in row]
        self.assertEqual([b.text for b in buttons], ["💰 Сдать USD 18,30 (75)", "🛒 Купить USD 18,78 (75)"])
        for b in buttons:
            self.assertRegex(b.callback_data, c.CALLBACK_PATTERN)
            self.assertLessEqual(len(b.callback_data), 64)
        self.assertEqual(c._office_buttons({"bank": self.rates["bank"]}, self.offices, c.Request(currency="USD")), [])

    def test_pages_cover_every_office_once(self):
        page, seen = 0, []
        while True:
            text, keyboard = c.build_offices_page(self.rates, self.offices, "USD", "sell", 18.78, page)
            self.assertLess(len(text), 4096)
            seen += [line.split("<b>")[1].split("</b>")[0] for line in text.split("\n") if line[:1].isdigit()]
            following = [b for b in keyboard.inline_keyboard[0] if "Дальше" in b.text]
            if not following:
                break
            self.assertRegex(following[0].callback_data, c.CALLBACK_PATTERN)
            page = int(following[0].callback_data.split(":")[-2])
        self.assertEqual(seen, [f"CSV {i:02} &lt;x&gt;" for i in range(76)])
        self.assertIn("открыто: 75, закрыто: 1", text)
        self.assertIn("CSV 75 &lt;x&gt;</b> 🔒", text)

    async def press(self, data):
        query = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock(), message=None)
        bot = SimpleNamespace(send_message=AsyncMock())
        with patch.object(c, "_load", AsyncMock(return_value=(self.rates, self.offices))):
            await c.curs_callback(SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=1)),
                                  SimpleNamespace(bot=bot))
        query.answer.assert_awaited_once()
        return query, bot.send_message

    async def test_open_sends_page_edits_and_old_rate_alerts(self):
        query, send = await self.press("curs:open:USD:sell:18.78:0")
        send.assert_awaited_once()
        query.edit_message_text.assert_not_called()

        query, send = await self.press("curs:page:USD:sell:18.78:1")
        query.edit_message_text.assert_awaited_once()
        send.assert_not_called()

        query, send = await self.press("curs:open:USD:sell:17.5:0")
        self.assertTrue(query.answer.call_args.kwargs["show_alert"])
        send.assert_not_called()


class LoadTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        c._cache.clear()
        self.addCleanup(c._cache.clear)

    async def run_curs(self, *args):
        reply = AsyncMock()
        await c.curs(SimpleNamespace(message=SimpleNamespace(reply_html=reply)), SimpleNamespace(args=list(args)))
        reply.assert_awaited_once()
        return reply.call_args[0][0]

    async def test_cache_and_old_offices_fallback(self):
        import json
        ok = AsyncMock(side_effect=lambda s, url: json.dumps(RATES) if url == c.RATES_URL else PAGE)
        with patch.object(c, "_get", ok):
            self.assertIn("A {CSV}", await self.run_curs())
            await self.run_curs("100", "usd")
            for word in ("all", "ALL", "все"):
                self.assertIn("Лучшие курсы", await self.run_curs(word))
        self.assertEqual(ok.await_count, 2)

        c._cache["offices"] = (0, c._cache["offices"][1])
        with patch.object(c, "_get", AsyncMock(side_effect=ValueError("HTTP 500"))):
            self.assertIn("A {CSV}", await self.run_curs())

    async def test_site_error_and_bad_input(self):
        with patch.object(c, "_get", AsyncMock(side_effect=TimeoutError())) as get:
            self.assertIn("Не удалось", await self.run_curs())
            get.reset_mock()
            self.assertIn("/curs 100 usd", await self.run_curs("abc"))
            get.assert_not_called()

    async def test_unknown_city_lists_available(self):
        with patch.object(c, "_load", AsyncMock(return_value=(RATES, OFFICES))):
            text = await self.run_curs("париж")
            self.assertIn("«париж»", text)
            self.assertIn("Кишинёв, Бельцы", text)
            self.assertIn("Balti CSV", await self.run_curs("бельцы"))

    async def press(self, data, edit=None):
        query = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock(side_effect=edit))
        with patch.object(c, "_load", AsyncMock(return_value=(RATES, OFFICES))):
            await c.curs_view_callback(SimpleNamespace(callback_query=query), None)
        query.answer.assert_awaited_once()
        return query

    async def test_view_and_refresh_edit_same_message(self):
        query = await self.press("curs:view:f:100.0:USD:chisinau")
        self.assertIn("Old CSV", query.edit_message_text.call_args[0][0])
        query = await self.press("curs:refresh:s:0:*:balti")
        self.assertIn("Бельцы", query.edit_message_text.call_args[0][0])
        self.assertIn("Обновлено", query.answer.call_args[0][0])
        query = await self.press("curs:refresh:a:0:*:chisinau", edit=BadRequest("Message is not modified"))
        self.assertIn("свежие", query.answer.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
