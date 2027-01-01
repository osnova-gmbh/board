"""The morning report card in the shipped page over a real server: the button beside the view switch opens the
management card with its four counts, tag pills that slice the report, the decision points first with live quick
actions (snooze and retry here), then retried & merged and merged. Desktop (1440x900) and phone (390x844); no console or
page errors and no sideways overflow. BOARD_MORNING_SHOTS=<folder> keeps screenshots."""
import os
import sys
import time
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_relay_live import RelayBoard

SHOTS = os.getenv("BOARD_MORNING_SHOTS", "")


def iso(hours_ago):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - hours_ago * 3600))


def pr(n, state, **extra):
    return {"repo": "acme/shop", "number": n, "pr": n, "state": state, "verified": True,
            "url": f"https://github.com/acme/shop/pull/{n}", **extra}


GREEN = [{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}]
RED = [{"name": "ci", "status": "COMPLETED", "conclusion": "FAILURE"}]


class MorningReportBrowser(RelayBoard):
    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        rows = {
            "T5": ("forgotten work thread", ["ops"], None, 50, "need"),
            "T6": ("green and ready", ["web", "launch"], pr(6, "OPEN", statusCheckRollup=GREEN, mergeable="MERGEABLE"), 1, "need"),
            "T7": ("checks failing", ["api"], pr(7, "OPEN", statusCheckRollup=RED), 2, "need"),
            "T8": ("clean merge", ["web"], pr(8, "MERGED", mergedAt=iso(2)), 2, "done"),
            "T9": ("merged after a reopen", ["api"], pr(9, "MERGED", mergedAt=iso(3)), 3, "done"),
        }
        for tid, (title, tags, binding, age, status) in rows.items():
            t = seed["threads"].setdefault(tid, {"id": tid, "goal": "g", "run": "idle", "driver": "board", "cwd": str(self.data)})
            t.pop("hold", None)
            t.update(title=title, tags=tags, status=status, updated=iso(age), engine="claude", whereShort="shop")
            if binding:
                t["pr"] = binding
        seed["threads"]["T9"]["reopenedAt"] = iso(5)

    def no_overflow(self, page):
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "page scrolls sideways"
        for selector in ("#morning-report-view", "#mr-body", "#mr-kpis", "#mr-tags"):
            assert page.locator(selector).evaluate("el=>el.hidden||el.scrollWidth<=el.clientWidth+1"), selector

    def exercise(self, width, height):
        problems = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
            try:
                page = browser.new_page(viewport={"width": width, "height": height})
                page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: problems.append(str(e)))
                page.goto(self.origin)
                button = page.locator(".canvas-head #morning-report-btn")
                expect(button).to_be_visible()
                with page.expect_response(lambda r: "/api/morning-report" in r.url) as got:
                    button.click()
                assert got.value.ok, got.value.text()
                card = page.locator("#morning-report-view")
                expect(card).to_be_visible()
                kpis = card.locator("#mr-kpis")
                expect(kpis.locator('[data-kpi="merged"] b')).to_have_text("1")
                expect(kpis.locator('[data-kpi="retried_merged"] b')).to_have_text("1")
                expect(kpis.locator('[data-kpi="not_merged"] b')).to_have_text("2")
                expect(kpis.locator('[data-kpi="stale"] b')).to_have_text("1")
                for sec in ("not_merged", "stale", "retried_merged", "merged"):
                    expect(card.locator(f'[data-mr-sec="{sec}"]')).to_be_visible()
                names = card.locator("[data-mr-sec]").evaluate_all("els=>els.map(e=>e.dataset.mrSec)")
                self.assertEqual(names, ["not_merged", "stale", "retried_merged", "merged"], "decision points come first")
                green = card.locator('[data-mr-id="pr:acme/shop#6"]')
                expect(green.locator('[data-mr-act="merge"]')).to_be_visible()
                expect(card.locator('[data-mr-id="pr:acme/shop#9"]')).to_contain_text("thread reopened")
                self.no_overflow(page)
                if SHOTS:
                    page.screenshot(path=f"{SHOTS}/morning-{width}.png")

                # tag pills slice the report, a second click shows every tag again
                bar = card.locator("#mr-tags")
                expect(bar.locator('[data-mr-tag="api"] .n')).to_have_text("2")
                with page.expect_response(lambda r: "tag=api" in r.url):
                    bar.locator('[data-mr-tag="api"]').click()
                expect(bar.locator('[data-mr-tag="api"]')).to_have_attribute("aria-pressed", "true")
                expect(card.locator(".mr-item")).to_have_count(2)
                expect(kpis.locator('[data-kpi="merged"] b')).to_have_text("0")
                expect(kpis.locator('[data-kpi="retried_merged"] b')).to_have_text("1")
                if SHOTS:
                    page.screenshot(path=f"{SHOTS}/morning-api-{width}.png")
                with page.expect_response(lambda r: "/api/morning-report" in r.url and "tag=" not in r.url):
                    bar.locator('[data-mr-tag="api"]').click()
                expect(card.locator(".mr-item")).to_have_count(5)

                # snooze: settles on the row and the decision point drops off
                red = card.locator('[data-mr-id="pr:acme/shop#7"]')
                with page.expect_response(lambda r: r.url.endswith("/api/morning-report/action")) as done:
                    red.locator('[data-mr-act="snooze"]').click()
                assert done.value.ok, done.value.text()
                self.assertEqual(done.value.json()["action"], "snooze")
                expect(red.locator(".mr-state")).to_contain_text("snoozed until")
                expect(red.locator("[data-mr-act]")).to_have_count(0)
                expect(card.locator("#mr-sum")).to_contain_text("2 decision points")

                # retry on the stale thread: the board nudges it
                stale = card.locator('[data-mr-id="thread:T5"]')
                with page.expect_response(lambda r: r.url.endswith("/api/morning-report/action")) as again:
                    stale.locator('[data-mr-act="retry"]').click()
                assert again.value.ok, again.value.text()
                body = again.value.json()
                self.assertEqual((body["action"], body["item_id"], body["ok"]), ("retry", "thread:T5", True))
                expect(stale.locator(".mr-state")).to_contain_text("retry · done")
                expect(card.locator("#mr-foot")).to_contain_text("retry")
                self.no_overflow(page)
                if SHOTS:
                    page.screenshot(path=f"{SHOTS}/morning-acted-{width}.png")

                # the snooze is kept: a reload of the card still shows it
                card.locator("#mr-close").click()
                expect(card).to_be_hidden()
                with page.expect_response(lambda r: "/api/morning-report" in r.url):
                    button.click()
                expect(card.locator('[data-mr-id="pr:acme/shop#7"] .mr-state')).to_contain_text("snoozed until")
                self.command(op="flush")
                self.assertTrue(self.snapshot()["threads"]["T7"].get("snoozeUntil"))
            finally:
                browser.close()
        self.assertEqual(problems, [])

    def test_desktop(self):
        self.exercise(1440, 900)

    def test_phone(self):
        self.exercise(390, 844)
