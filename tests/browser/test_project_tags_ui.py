"""Project tags in the shipped page over a real server: clickable tag pills and repository badges filter the list,
the tags filter (a popover opened from its trigger inline in the action bar, never a row under the tabs) and the
search box compose with the tabs, a thread's tags change inline in its panel, and the new-thread form takes tags.
Desktop (1440x900) and phone (390x844); no console or page errors and no sideways overflow."""
import os
import sys
import tempfile
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_relay_live import RelayBoard

SHOTS = os.getenv("BOARD_TAG_SHOTS", "")


class ProjectTagsBrowser(RelayBoard):
    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        rows = {"T5": ("alpha-repo", ["web", "launch"]), "T6": ("beta-repo", ["web"]),
                "T7": ("alpha-repo", ["api"]), "T8": ("beta-repo", [])}
        for tid, (repo, tags) in rows.items():
            seed["threads"].setdefault(tid, {"id": tid, "title": f"work {tid}", "goal": "g", "status": "need",
                                             "run": "idle", "driver": "board", "cwd": str(self.data)})
            seed["threads"][tid].pop("hold", None)
            seed["threads"][tid].update(whereShort=repo, tags=tags, engine="claude", title=f"work {tid}")

    def shown(self, page):
        return sorted(r.get_attribute("data-t") for r in page.locator("#rows tr[data-t]").all()
                      if r.get_attribute("data-t") != "ORCH")

    def no_overflow(self, page):
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "page scrolls sideways"
        for selector in (".table-container", "#filter-bar"):
            assert page.locator(selector).evaluate("el=>el.hidden||el.scrollWidth<=el.clientWidth+1"), selector

    def open_bar(self, page):
        """The tags filter opens from its trigger in the action bar; a click elsewhere closes it again."""
        bar = page.locator("#filter-bar")
        if bar.is_hidden():
            page.locator("#filter-open").click()
        expect(bar).to_be_visible()
        return bar

    def exercise(self, width, height):
        problems = []
        folder = tempfile.mkdtemp(prefix="board-tags-cwd-")
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
            try:
                page = browser.new_page(viewport={"width": width, "height": height})
                page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: problems.append(str(e)))
                page.goto(self.origin)
                page.locator('[data-f="all"]').click()
                expect(page.locator('#rows tr[data-t="T5"]')).to_be_visible()
                bar = page.locator("#filter-bar")
                # no row of filter pills under the status tabs: the filter rests closed and opens as a floating popover
                expect(bar).to_be_hidden()
                table_top = page.locator(".table-container").bounding_box()["y"]
                expect(page.locator("#filter-open")).to_be_visible()
                assert page.locator("#filter-open").evaluate("el=>!!el.closest('.toolbar-actions')")
                self.open_bar(page)
                assert bar.evaluate("el=>getComputedStyle(el).position") == "absolute"
                assert abs(page.locator(".table-container").bounding_box()["y"] - table_top) <= 1, "the filter pushed the list down"
                self.assertEqual(self.shown(page), ["T5", "T6", "T7", "T8"])
                expect(bar.locator('[data-tag-filter="web"] .n')).to_have_text("2")
                self.no_overflow(page)

                # a pill or badge click only filters: it never selects the row it sits in
                picked = page.locator("#panel-thread").inner_text()
                other = "T7" if picked != "T7" else "T6"
                page.locator(f'#rows tr[data-t="{other}"] .tag-pill').first.click()
                assert page.locator("#panel-thread").inner_text() == picked
                self.open_bar(page).locator("[data-filter-clear]").click()
                self.assertEqual(self.shown(page), ["T5", "T6", "T7", "T8"])

                # the search box sits inline in the action bar: every word must match; escape clears it
                search = page.locator("#thread-search")
                assert search.evaluate("el=>!!el.closest('.toolbar-actions')")
                search.fill("t7")
                self.assertEqual(self.shown(page), ["T7"])
                search.fill("work beta")
                self.assertEqual(self.shown(page), ["T6", "T8"])
                search.fill("nothing-matches-this")
                self.assertEqual(self.shown(page), [])
                search.press("Escape")
                expect(search).to_have_value("")
                self.assertEqual(self.shown(page), ["T5", "T6", "T7", "T8"])

                # a tag pill in the bar filters; the same pill on a row switches to that tag; a second click clears it
                self.open_bar(page).locator('[data-tag-filter="web"]').click()
                self.assertEqual(self.shown(page), ["T5", "T6"])
                expect(page.locator("#filter-n")).to_have_text("1")
                page.locator('#rows tr[data-t="T5"] [data-tag-filter="launch"]').click()
                self.assertEqual(self.shown(page), ["T5"])
                page.locator('#rows tr[data-t="T5"] [data-tag-filter="launch"]').click()
                self.assertEqual(self.shown(page), ["T5", "T6", "T7", "T8"])

                # the folder badge filters the same way, shows a chip, and composes with the status tabs
                page.locator('#rows tr[data-t="T7"] .row-where').click()
                self.assertEqual(self.shown(page), ["T5", "T7"])
                expect(self.open_bar(page).locator(".repo-chip")).to_contain_text("alpha-repo")
                bar.locator('[data-tag-filter="api"]').click()
                self.assertEqual(self.shown(page), ["T7"])
                page.locator('[data-f="working"]').click()
                self.assertEqual(self.shown(page), [])
                page.locator('[data-f="all"]').click()
                if SHOTS:
                    page.screenshot(path=f"{SHOTS}/filter-{width}.png")
                self.open_bar(page)
                self.no_overflow(page)
                bar.locator("[data-filter-clear]").click()
                self.assertEqual(self.shown(page), ["T5", "T6", "T7", "T8"])
                expect(bar.locator("[data-filter-clear]")).to_have_count(0)

                # inline editing in the thread's chat, opened in the right canvas (the cards carry no tag editor)
                if page.locator("#panel-view").get_attribute("aria-pressed") == "true":
                    page.locator("#panel-view").click()
                page.locator('#rows tr[data-t="T8"] .row-id').click()
                panel = page.locator("#panel-tags")
                expect(panel).to_be_visible()
                panel.locator("[data-tag-add]").click()
                with page.expect_response(lambda r: r.url.endswith("/api/threads/tags")) as done:
                    page.locator("#panel-tag-input").fill(" Fresh ")
                    page.locator("#panel-tag-input").press("Enter")
                assert done.value.ok, done.value.text()
                expect(panel.locator(".tag-pill")).to_have_text(["fresh×"])
                expect(page.locator('#rows tr[data-t="T8"] [data-tag-filter="fresh"]')).to_be_visible()
                expect(bar.locator('[data-tag-filter="fresh"] .n')).to_have_text("1")
                with page.expect_response(lambda r: r.url.endswith("/api/threads/tags")):
                    panel.locator('[data-tag-remove="fresh"]').click()
                expect(panel.locator(".tag-pill")).to_have_count(0)
                expect(page.locator('#rows tr[data-t="T8"] .tag-pill')).to_have_count(0)
                expect(bar.locator('[data-tag-filter="fresh"]')).to_have_count(0)
                self.command(op="flush")
                self.assertEqual(self.snapshot()["threads"]["T8"].get("tags"), [])
                self.no_overflow(page)

                # a tagged thread from the new-thread form
                page.locator("#new-thread").click()
                page.locator("#nt-msg").fill("tagged from the form FAKE-SLOW 30")
                page.locator("#nt-cwd").fill(folder)
                page.locator("#nt-runs").select_option("local")
                page.locator("#nt-tags").fill("Form-Tag, launch")
                with page.expect_response(lambda r: r.url.endswith("/api/threads/new")) as made:
                    page.locator("#nt-go").click()
                assert made.value.ok, made.value.text()
                self.assertEqual(made.value.json()["tags"], ["form-tag", "launch"])
                expect(self.open_bar(page).locator('[data-tag-filter="form-tag"]')).to_be_visible()
                bar.locator('[data-tag-filter="launch"] .n').wait_for()
                expect(bar.locator('[data-tag-filter="launch"] .n')).to_have_text("2")
                page.locator('[data-f="all"]').click()
                self.open_bar(page).locator('[data-tag-filter="form-tag"]').click()
                self.assertEqual(len(self.shown(page)), 1)
                if SHOTS:
                    page.screenshot(path=f"{SHOTS}/new-{width}.png")
                self.no_overflow(page)
            finally:
                browser.close()
        self.assertEqual(problems, [])

    def test_desktop(self):
        self.exercise(1440, 900)

    def test_phone(self):
        self.exercise(390, 844)
