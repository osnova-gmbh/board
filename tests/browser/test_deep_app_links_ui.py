"""Deep app links in the shipped page over a real server: #app/<app>/<tab> opens boards, threads, stats and settings
tabs; a green deep_link button on a thread in "needs you" (the daily morning report thread's "view report") opens
Stats > Morning report in place, with no dialog open, and sends nothing to the thread.
BOARD_DEEPLINK_SHOTS=<folder> keeps screenshots."""
import os
import re
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_relay_live import RelayBoard

from board import morning_report

SHOTS = os.getenv("BOARD_DEEPLINK_SHOTS", "")


class DeepAppLinksBrowser(RelayBoard):
    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        t = seed["threads"]["T5"]
        t.update(title="Morning Report", status="need", run="idle", options=[morning_report.view_report_option()])

    def open(self, browser, width, height, problems, hash=""):
        page = browser.new_page(viewport={"width": width, "height": height})
        page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: problems.append(str(e)))
        page.goto(self.origin + hash)
        expect(page.locator("#rows tr[data-t]").first).to_be_attached(timeout=20000)
        return page

    def no_dialog(self, page):
        self.assertEqual(page.locator("dialog[open]:not(.mr-inline)").count(), 0, "a pop-up is open")
        self.assertFalse(page.evaluate("!!document.querySelector('dialog:modal')"))

    def exercise(self, width, height):
        problems = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
            try:
                # the green button on the thread row drops the user into stats > morning report
                page = self.open(browser, width, height, problems)
                button = page.locator('#rows tr[data-t="T5"] button[data-deep-link="#app/stats/morning-report"]')
                expect(button).to_be_enabled()
                expect(button).to_have_class(re.compile(r"primary"))
                sent = []
                page.on("request", lambda r: sent.append(r.url) if r.method == "POST" and "/api/send" in r.url else None)
                button.click()
                expect(page.locator("body")).to_have_attribute("data-main-view", "stats")
                expect(page.locator('[data-dash-tab="morning-report"]')).to_have_attribute("aria-selected", "true")
                expect(page.locator("#dash-mr #morning-report-view")).to_be_visible()
                expect(page.locator("#dash-body")).to_be_hidden()
                expect(page.locator("#mr-sum")).not_to_have_text("loading the report…", timeout=20000)
                self.no_dialog(page)
                self.assertEqual(page.evaluate("location.hash"), "#app/stats/morning-report")
                self.assertEqual(sent, [], "a deep link must not message the thread")
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                if SHOTS:
                    page.screenshot(path=f"{SHOTS}/deep-morning-report-{width}.png")

                # the overview tab and leaving stats put the report away
                page.locator('[data-dash-tab="overview"]').click()
                expect(page.locator("#dash-body")).to_be_visible()
                expect(page.locator("#dash-mr")).to_be_hidden()
                page.evaluate("location.hash='#app/threads/working'")
                expect(page.locator("body")).to_have_attribute("data-main-view", "threads")
                expect(page.locator('.threads-tabs .tab[data-f="working"]')).to_have_attribute("aria-selected", "true")
                page.evaluate("location.hash='#app/boards/all'")
                expect(page.locator("body")).to_have_attribute("data-main-view", "boards")
                page.evaluate("location.hash='#app/threads/needs'")
                expect(page.locator('.threads-tabs .tab[data-f="need"]')).to_have_attribute("aria-selected", "true")
                expect(page.locator("body")).to_have_attribute("data-main-view", "threads")
                page.close()

                # a pasted link opens on load
                page = self.open(browser, width, height, problems, "#app/stats/morning-report")
                expect(page.locator("#dash-mr #morning-report-view")).to_be_visible()
                self.no_dialog(page)
                page.close()

                # settings opens its dialog at the named tab
                page = self.open(browser, width, height, problems, "#app/settings/appearance")
                expect(page.locator("#who")).to_be_visible(timeout=20000)
                expect(page.locator("#tab-appearance")).to_have_attribute("aria-selected", "true")
                expect(page.locator("#settings-appearance")).to_be_visible()
                page.locator('[data-theme-set="dark"]').click()
                self.assertTrue(page.evaluate("document.documentElement.classList.contains('dark')"))
                expect(page.locator('[data-theme-set="dark"]')).to_have_attribute("aria-pressed", "true")
                if SHOTS:
                    page.screenshot(path=f"{SHOTS}/deep-appearance-{width}.png")
                page.close()

                # an unknown route does nothing and breaks nothing
                page = self.open(browser, width, height, problems, "#app/stats/nowhere")
                expect(page.locator("body")).not_to_have_attribute("data-main-view", "stats")
                page.close()

                # the menu's morning report is still a dialog
                page = self.open(browser, width, height, problems)
                page.locator("#menu-btn").click()
                page.locator("#morning-report-btn").click()
                expect(page.locator("#morning-report-view")).to_be_visible()
                self.assertTrue(page.evaluate("!!document.querySelector('#morning-report-view:modal')"))
                page.close()
            finally:
                browser.close()
        self.assertEqual(problems, [])

    def test_desktop(self):
        self.exercise(1440, 900)

    def test_phone(self):
        self.exercise(390, 844)
