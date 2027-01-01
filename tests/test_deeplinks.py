"""Deep app links (board/deeplinks.py): what a route is, which buttons carry one, and that the page's router knows
the same apps and tabs as the board."""
import json
import re
import threading
import unittest
from pathlib import Path

from board import deeplinks, morning_report, shapes

ROOT = Path(__file__).resolve().parent.parent


class ParseDeepLinks(unittest.TestCase):
    def test_the_routes_of_the_examples(self):
        for link, route in {
            "#app/stats/morning-report": ("stats", "morning-report"),
            "#app/settings/appearance": ("settings", "appearance"),
            "#app/boards/all": ("boards", "all"),
            "#app/threads/needs": ("threads", "needs"),
            "#app/stats": ("stats", "overview"),
            "#app/threads/": ("threads", "needs"),
        }.items():
            self.assertEqual(deeplinks.parse(link), route, link)

    def test_what_is_not_a_route(self):
        for bad in ("", None, 7, "#T12", "app/stats/overview", "#app/", "#app/nowhere/all", "#app/stats/nowhere",
                    "#app/stats/overview/extra", "#app/Stats/overview", "#app/stats/../settings", "javascript:alert(1)",
                    "#app/stats/" + "a" * 200, "#app/__proto__/all", "#app/constructor"):
            self.assertIsNone(deeplinks.parse(bad), repr(bad))

    def test_link_is_canonical_and_refuses_unknown_routes(self):
        self.assertEqual(deeplinks.link("stats"), "#app/stats/overview")
        self.assertEqual(deeplinks.link("settings", "appearance"), "#app/settings/appearance")
        with self.assertRaises(ValueError):
            deeplinks.link("stats", "nope")
        with self.assertRaises(ValueError):
            deeplinks.link("nope")


class DeepLinkButtons(unittest.TestCase):
    def test_option_sends_nothing_and_names_its_route(self):
        o = deeplinks.option("view report", "#app/stats/morning-report")
        self.assertEqual(o["deep_link"], "#app/stats/morning-report")
        self.assertTrue(o["rec"])
        self.assertIn("deep_link", shapes.Option.__annotations__)
        with self.assertRaises(ValueError):
            deeplinks.option("x", "#app/stats/nope")

    def test_morning_report_thread_button(self):
        o = morning_report.view_report_option()
        self.assertEqual((o["label"], o["deep_link"]), ("view report", deeplinks.MORNING_REPORT))

    def test_clean_drops_a_link_the_page_cannot_open(self):
        self.assertNotIn("deep_link", deeplinks.clean({"label": "a", "text": "b", "deep_link": "https://evil.example"}))
        kept = deeplinks.clean({"label": "a", "text": "b", "deep_link": "#app/stats"})
        self.assertEqual(kept["deep_link"], "#app/stats/overview")
        src = {"label": "a", "text": "b", "deep_link": "#app/nope/x"}
        deeplinks.clean(src)
        self.assertIn("deep_link", src, "the input is not changed")

    def test_parsing_is_safe_from_many_threads(self):
        bad, links = [], ["#app/stats/morning-report", "#app/nope", "#app/settings/appearance", "#app/threads/done"]

        def work():
            try:
                for i in range(2000):
                    deeplinks.parse(links[i % 4])
            except Exception as e:  # noqa: BLE001
                bad.append(e)

        ts = [threading.Thread(target=work) for _ in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(bad, [])


class PageKnowsTheSameRoutes(unittest.TestCase):
    def test_router_table_matches_the_board(self):
        js = (ROOT / "static" / "board.js").read_text(encoding="utf-8")
        body = re.search(r"const APP_ROUTES=(\{.*?\});\n", js, re.S).group(1)
        table = json.loads(re.sub(r"(\w+):", r'"\1":', body))
        self.assertEqual({k: tuple(v) for k, v in table.items()}, deeplinks.ROUTES)


if __name__ == "__main__":
    unittest.main()
