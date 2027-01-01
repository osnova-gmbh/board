"""The two-layer morning report, a tab of the stats canvas, over a real server. Layer 1, scannable at once: the seven-tile KPI
strip with its change against the previous period, the plain-English feature bullets, the incidents. Layer 2, on click:
a bullet opens its pull requests, a board opens its threads, models, tokens, cost and the open decision points with live
quick actions (snooze and retry here); tag pills slice the decision points. Desktop (1440x900) and phone (390x844); no
console or page errors and no sideways overflow. BOARD_MORNING_SHOTS=<folder> keeps screenshots."""
import json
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


def run_row(run, tid, hours_ago, model, tokens, usd):
    at = time.time() - hours_ago * 3600
    return {"ev": "start", "run": run, "thread": tid, "at": at, "end": at + 300, "engine": "claude", "model": model, "kind": "work",
            "tokens": tokens, "use": {model: {"in": tokens - 100, "out": 100, "cw": 0, "cr": 0, "usd": usd}}}


class MorningReportBrowser(RelayBoard):
    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        rows = [run_row("r1", "T6", 3, "opus", 2000, 2.0), run_row("r2", "T7", 4, "sonnet", 1000, 0.5),
                run_row("r3", "T8", 2, "opus", 3000, 3.0), run_row("r0", "T8", 30, "opus", 1000, 1.0)]
        (self.data / "usage.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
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
        for selector in ("#dash-morning", "#mr-body", "#mr-kpis", "#mr-tags", ".mr-board-d"):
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
                expect(page.locator("#rows tr[data-t]").first).to_be_attached(timeout=20000)
                # no morning report button or menu item and no modal: the report is a tab of the stats canvas
                self.assertEqual(page.locator("#morning-report-btn, .morning-report-btn, #morning-report-view, dialog.mr").evaluate_all("els=>els.map(e=>e.outerHTML.slice(0,80))"), [])
                expect(page.locator(".threads-tabs")).to_be_visible()
                expect(page.locator(".stats-tabs")).to_be_hidden()
                page.locator("#dash-open").click()
                # the stats show their own tabs in the shared skeleton, never the thread tabs
                tabs = page.locator(".stats-tabs")
                expect(tabs).to_be_visible()
                expect(page.locator(".threads-tabs")).to_be_hidden()
                self.assertEqual(tabs.locator(".tab").all_inner_texts(), ["overview", "performance", "quality", "latency", "morning report"])
                for label in ("needs you", "working", "paused", "done"):
                    expect(page.locator(".toolbar").get_by_role("tab", name=label)).to_have_count(0)
                expect(tabs.get_by_role("tab", name="overview")).to_have_attribute("aria-selected", "true")
                for name in ("performance", "quality", "latency"):
                    tabs.get_by_role("tab", name=name).click()
                    expect(tabs.get_by_role("tab", name=name)).to_have_attribute("aria-selected", "true")
                    expect(page.locator("#dash-morning")).to_be_hidden()
                    expect(page.locator("#dash")).to_have_attribute("data-tab", name)
                with page.expect_response(lambda r: "/api/morning-report" in r.url) as got:
                    tabs.get_by_role("tab", name="morning report").click()
                assert got.value.ok, got.value.text()
                card = page.locator("#dash-morning")
                expect(card).to_be_visible()
                expect(page.locator("#dash-body")).to_be_hidden()
                # layer 1: the KPI strip, the feature bullets, the incidents
                kpis = card.locator("#mr-kpis")
                keys = kpis.locator("[data-kpi]").evaluate_all("els=>els.map(e=>e.dataset.kpi)")
                self.assertEqual(keys, ["boards", "launched", "completed", "decisionsPerThread", "threadsPerDay", "tokens", "costUsd"])
                expect(kpis.locator('[data-kpi="boards"] b')).to_have_text("1")
                expect(kpis.locator('[data-kpi="launched"] b')).to_have_text("3")
                expect(kpis.locator('[data-kpi="tokens"] b')).to_have_text("6.0k")
                expect(kpis.locator('[data-kpi="costUsd"] b')).to_have_text("$5.50")
                expect(kpis.locator('[data-kpi="launched"] .mr-delta')).to_contain_text("vs 1")
                expect(kpis.locator('[data-kpi="costUsd"] .mr-delta')).to_contain_text("vs $1.00")
                for k in keys:
                    expect(kpis.locator(f'[data-kpi="{k}"] .mr-delta')).to_be_visible()
                feats = card.locator("[data-mr-feat]")
                assert 1 <= feats.count() <= 7
                clean = feats.filter(has_text="Clean merge")
                expect(clean).to_be_visible()
                expect(clean.locator(".mr-refs")).to_be_hidden()
                inc = card.locator("[data-mr-inc]")
                expect(inc.filter(has_text="checks are failing")).to_have_count(1)
                expect(card.locator('[data-mr-inc="none"]')).to_have_count(0)
                self.no_overflow(page)
                assert card.locator("#mr-tags").evaluate("el=>el.scrollHeight<=el.clientHeight+1"), "tag rows are sliced"
                if SHOTS:
                    page.screenshot(path=f"{SHOTS}/morning-summary-{width}.png")

                # layer 2: a feature bullet opens its pull requests
                clean.locator(".mr-feat-btn").click()
                expect(clean.locator(".mr-feat-btn")).to_have_attribute("aria-expanded", "true")
                link = clean.locator('.mr-refs a[href="https://github.com/acme/shop/pull/8"]')
                expect(link).to_be_visible()
                expect(clean.locator(".mr-refs")).to_contain_text("thread T8")
                clean.locator(".mr-feat-btn").click()
                expect(clean.locator(".mr-refs")).to_be_hidden()

                # a board opens its breakdown with the decision points and their quick actions
                board = card.locator(".mr-board").first
                expect(board.locator(".mr-board-d")).to_be_hidden()
                board.locator(".mr-board-btn").click()
                detail = board.locator(".mr-board-d")
                expect(detail).to_be_visible()
                expect(detail.locator('[data-f="threads"]')).to_have_text("3")
                expect(detail.locator('[data-f="tokens"]')).to_have_text("6.0k")
                expect(detail.locator('[data-f="cost"]')).to_have_text("$5.50")
                expect(detail.locator(".mr-model")).to_have_count(2)
                expect(detail.locator(".mr-model").first).to_contain_text("opus")
                green = card.locator('[data-mr-id="pr:acme/shop#6"]')
                expect(green.locator('[data-mr-act="merge"]')).to_be_visible()
                expect(card.locator("[data-mr-act]").filter(has_text="merge")).to_have_count(1)
                expect(card.locator("#mr-pr-line")).to_contain_text("1 merged · 1 merged after retries · 2 open · 1 stale")
                self.no_overflow(page)
                if SHOTS:
                    page.screenshot(path=f"{SHOTS}/morning-{width}.png")

                # tag pills slice the decision points, a second click shows every tag again
                bar = card.locator("#mr-tags")
                expect(bar.locator('[data-mr-tag="api"] .n')).to_have_text("2")
                with page.expect_response(lambda r: "tag=api" in r.url):
                    bar.locator('[data-mr-tag="api"]').click()
                expect(bar.locator('[data-mr-tag="api"]')).to_have_attribute("aria-pressed", "true")
                expect(card.locator(".mr-item")).to_have_count(1)
                expect(detail).to_be_visible()
                with page.expect_response(lambda r: "/api/morning-report" in r.url and "tag=" not in r.url):
                    bar.locator('[data-mr-tag="api"]').click()
                expect(card.locator(".mr-item")).to_have_count(3)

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

                # the snooze is kept: leaving the tab and coming back still shows it
                tabs.get_by_role("tab", name="overview").click()
                expect(card).to_be_hidden()
                with page.expect_response(lambda r: "/api/morning-report" in r.url):
                    tabs.get_by_role("tab", name="morning report").click()
                expect(card.locator('[data-mr-id="pr:acme/shop#7"] .mr-state')).to_contain_text("snoozed until")
                self.command(op="flush")
                self.assertTrue(self.snapshot()["threads"]["T7"].get("snoozeUntil"))

                # a deep app link opens the stats app straight on the morning report, with no pop-up in between
                page.locator("#view-threads").click()
                expect(card).to_be_hidden()
                with page.expect_response(lambda r: "/api/morning-report" in r.url):
                    page.goto(self.origin + "/#app/stats/morning-report")
                expect(card).to_be_visible()
                expect(tabs.get_by_role("tab", name="morning report")).to_have_attribute("aria-selected", "true")
                self.assertEqual(page.evaluate("document.body.dataset.mainView"), "stats")
                self.no_overflow(page)
            finally:
                browser.close()
        self.assertEqual(problems, [])

    def test_desktop(self):
        self.exercise(1440, 900)

    def test_phone(self):
        self.exercise(390, 844)
