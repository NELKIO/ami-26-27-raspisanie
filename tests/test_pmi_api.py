"""RaspisAPI.build() на странице ПМИ: формат выгрузки для плагина Obsidian.

Run: python3 -I tests/test_pmi_api.py
Сеть закрыта, страница работает на встроенном снимке; дата зафиксирована на 16.11.2026.
"""
import functools
import io
import json
import runpy
import tempfile
import threading
import zipfile
import unittest
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class PmiApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(ROOT)))
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.pw = sync_playwright().start()
        try:
            cls.browser = cls.pw.chromium.launch(channel="chrome")
        except Exception:
            cls.browser = cls.pw.chromium.launch()
        ctx = cls.browser.new_context(timezone_id="Europe/Moscow", locale="ru-RU")
        ctx.route("https://**/*", lambda route: route.abort())
        page = ctx.new_page()
        cls.errors = []
        page.on("pageerror", lambda e: cls.errors.append(str(e)))
        page.clock.install(time=datetime(2026, 11, 16, 9, tzinfo=timezone.utc))
        page.goto(f"http://127.0.0.1:{cls.server.server_port}/index.html")
        page.wait_for_function("RaspisAPI.state() !== 'loading'")
        cls.state = page.evaluate("RaspisAPI.state()")
        cls.data = page.evaluate("RaspisAPI.build()")
        cls.day_label = page.text_content("#dayTabs") or ""

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.server.shutdown()

    def day(self, group, iso):
        return next(d for d in self.data["groups"][group]["days"] if d["date"] == iso)

    def test_page_still_renders(self):
        self.assertEqual(self.errors, [])
        self.assertEqual(self.state, "snapshot")
        self.assertIn("ПН", self.day_label)

    def test_index(self):
        idx = self.data["index"]
        self.assertEqual(idx["version"], 1)
        self.assertEqual(idx["pinned"], ["2611-1"])
        self.assertEqual(len(idx["groups"]), 30)
        self.assertEqual(idx["times"][0], ["9:30", "10:50"])
        self.assertEqual(idx["range"]["from"], "2026-11-01")

    def test_winter_break_and_publication(self):
        page = self.browser.new_page(timezone_id="Europe/Moscow")
        self.addCleanup(page.close)
        page.clock.install(time=datetime(2026, 12, 30, 21, 5, tzinfo=timezone.utc))
        page.route("https://**/*", lambda route: route.abort())
        names = [g["id"] for g in self.data["index"]["groups"]]
        header = ''.join(f'<td>{g}</td>' for g in names)

        def sheet(name):
            return (f'<table><tr><th></th><td></td><td></td>{header}</tr>'
                    f'<tr><th></th><td>ПН</td><td>9.30-10.50</td><td colspan="30">[Л] {name}</td></tr></table>')

        sheets = {'1 курс ПМИ 2 модуль.html': sheet('Старое')}

        def book(route):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
                for name, html in sheets.items():
                    z.writestr(name, html)
            route.fulfill(body=buf.getvalue(), content_type='application/zip')

        page.route('https://docs.google.com/**', book)
        page.goto(f"http://127.0.0.1:{self.server.server_port}/")
        page.wait_for_function("RaspisAPI.state() !== 'loading'")
        self.assertEqual(page.evaluate('SOURCE.state'), 'waiting')
        self.assertIn('Зимние каникулы', page.inner_text('#panel'))
        data = page.evaluate('RaspisAPI.build()')
        days = {d['date']: d for d in data['groups']['2611-1']['days']}
        self.assertEqual(days['2027-01-08']['kind'], 'break')
        self.assertEqual(days['2027-01-09']['week'], 1)
        self.assertEqual(days['2027-01-11']['kind'], 'missing')
        self.assertFalse(any(d['pairs'] for d in days.values()))
        check = runpy.run_path(str(ROOT / 'tools/build_api.py'))['check']
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            check(data, 3, out)
            with self.assertRaises(SystemExit):
                check(data, None, out)  # пустая живая сетка — ошибка
            (out / '2611-1.json').write_text(json.dumps({'days': [{'date':'2027-01-11', 'pairs':[{}]}]}))
            with self.assertRaises(SystemExit):
                check(data, 3, out)  # нельзя затереть уже опубликованный январь

        def refresh():
            page.click('#refresh')
            page.wait_for_function("RaspisAPI.state() !== 'loading'")
            return page.evaluate('SOURCE.state')

        third = '1 курс ПМИ 3 модуль 26 27.html'
        sheets[third] = '<table></table>'
        self.assertEqual(refresh(), 'snapshot')  # вкладка есть, но сломана
        sheets[third] = sheet('Новое')
        self.assertEqual(refresh(), 'live')
        self.assertEqual(page.evaluate('''RaspisAPI.build().groups['2611-1'].days
            .find(d => d.date === '2027-01-11').pairs.map(p => p.name)'''), ['Новое'])
        del sheets[third]
        self.assertEqual(refresh(), 'cache')
        self.assertEqual(page.evaluate('Object.keys(MODS)'), ['3'])

    def test_regular_day(self):
        d = self.day("2611-1", "2026-11-16")
        self.assertEqual(d["dow"], "ПН")
        self.assertEqual((d["module"], d["week"], d["kind"]), (2, 3, ""))
        self.assertEqual([p["start"] for p in d["pairs"]], ["11:10", "13:00", "16:20"])
        first = d["pairs"][0]
        self.assertEqual((first["name"], first["type"], first["typeName"], first["sure"]),
                         ("Линейная алгебра и геометрия", "l", "Лекция", True))

    def test_online_and_stream_flags(self):
        d = self.day("2611-1", "2026-11-17")
        by_start = {p["start"]: p for p in d["pairs"]}
        self.assertTrue(by_start["19:40"]["online"])
        self.assertTrue(by_start["11:10"]["stream"])

    def test_date_lists_filter_pairs(self):
        # «05.11, 19.11, 03.12, 17.12» — матан в ЧТ 13:00 только по этим датам
        on = [p["name"] for p in self.day("2611-1", "2026-11-19")["pairs"] if p["start"] == "13:00"]
        off = [p["name"] for p in self.day("2611-1", "2026-11-26")["pairs"] if p["start"] == "13:00"]
        self.assertEqual(on, ["Математический анализ"])
        self.assertEqual(off, [])

    def test_holiday_has_no_pairs(self):
        d = self.day("2611-1", "2026-11-04")
        self.assertEqual(d["kind"], "holiday")
        self.assertEqual(d["pairs"], [])
        self.assertIn("пар нет", d["note"])

    def test_no_sundays_and_session_marked(self):
        dates = [d["date"] for d in self.data["groups"]["2611-1"]["days"]]
        self.assertNotIn("2026-11-15", dates)
        self.assertEqual(self.day("2611-1", "2026-12-21")["kind"], "session")


if __name__ == "__main__":
    unittest.main()
