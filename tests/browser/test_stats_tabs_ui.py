"""The stats canvas app on a real board process, at desktop (1440x900) and phone (390x844): it uses the shared tab
skeleton with its own tabs (overview, performance, quality, latency, morning report) and never the thread tabs. Each
tab shows only its own sections, the morning report draws in place (no pop-up, no toolbar button), the tab survives a
reload, and nothing scrolls sideways or logs an error."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "tests" / "fixtures"))

from test_stats_trend_tiles import open_stats, seed
from test_ui_e2e import OUT, capture, server

TABS = ["overview", "performance", "quality", "latency", "morning report", "routes"]
OWN = {"overview": ["decisionsTrend"], "performance": ["measures", "tokens", "delivery"], "quality": ["leading"],
       "latency": ["cycle"]}


def visible_evidence(page) -> set[str]:
    return set(page.locator("#dash-body [data-evidence]").evaluate_all(
        "els=>els.filter(e=>e.offsetParent!==null).map(e=>e.dataset.evidence)"))


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
def test_stats_own_tabs_and_inline_morning_report(tmp_path, width, height):
    seed(tmp_path)
    problems: list[str] = []
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": width, "height": height})
        page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: problems.append(str(e)))
        page.goto("/")
        expect(page.locator(".threads-tabs")).to_be_visible()
        open_stats(page)
        tabs = page.locator(".stats-tabs")
        expect(tabs).to_be_visible()
        expect(page.locator(".threads-tabs")).to_be_hidden()
        assert tabs.locator(".tab").all_inner_texts() == TABS
        for label in ("needs you", "working", "paused", "done"):
            expect(page.locator(".toolbar").get_by_role("tab", name=label).filter(visible=True)).to_have_count(0)
        assert page.locator("#morning-report-btn, #morning-report-view, dialog.mr").count() == 0

        for name, own in OWN.items():
            tabs.get_by_role("tab", name=name).click()
            expect(tabs.get_by_role("tab", name=name)).to_have_attribute("aria-selected", "true")
            expect(page.locator("#dash-morning")).to_be_hidden()
            shown = visible_evidence(page)
            for evidence in own:
                assert evidence in shown, (name, shown)
            others = {e for k, v in OWN.items() if k != name for e in v}
            assert not (shown & others), (name, shown & others)
            assert page.evaluate("document.documentElement.scrollWidth") <= width, name
            tag = "desktop" if width > 600 else "phone"
            page.screenshot(path=OUT / f"stats-tab-{name}-{tag}.png", animations="disabled")

        tabs.get_by_role("tab", name="morning report").click()
        expect(page.locator("#dash-morning")).to_be_visible()
        expect(page.locator("#dash-body")).to_be_hidden()
        expect(page.locator("#mr-kpis [data-kpi]")).to_have_count(7)
        assert page.locator("dialog[open]").count() == 0
        assert page.evaluate("document.documentElement.scrollWidth") <= width

        expect(page).to_have_url(url.rstrip("/") + "/#plugin/stats/morning-report")
        # Performance and latency have already rendered outside #dash-body.
        page.goto("/#plugin/stats/routes")
        expect(tabs.get_by_role("tab", name="routes")).to_have_attribute("aria-selected", "true")
        route = page.locator("#dash-routes [data-route]").first
        expect(route).to_be_visible()
        expect(page.locator("#pf-performance")).to_be_hidden()
        expect(page.locator("#pf-latency")).to_be_hidden()
        expect(page.locator("#dash-morning")).to_be_hidden()
        page.locator(".toolbar").evaluate("el => el.scrollIntoView({block: 'start', behavior: 'instant'})")
        expect(route).to_be_in_viewport()
        capture(page, [], f"stats-tab-routes-{tag}.png", "routes after visiting stats tabs")
        page.go_back()
        expect(page.locator("#dash-morning")).to_be_visible()
        page.evaluate("location.hash = 'plugin/stats/quality'")
        expect(page.locator("#dash")).to_have_attribute("data-tab", "quality")
        page.go_back()
        expect(page.locator("#dash-morning")).to_be_visible()
        page.reload()
        expect(page.locator(".stats-tabs").get_by_role("tab", name="morning report")).to_have_attribute("aria-selected", "true")
        expect(page.locator("#dash-morning")).to_be_visible()
        expect(page.locator("#mr-kpis [data-kpi]")).to_have_count(7)

        page.locator("#view-threads").click()
        expect(page.locator(".threads-tabs")).to_be_visible()
        expect(page.locator(".stats-tabs")).to_be_hidden()
        # A fresh session must open the report without saved stats state or a click.
        direct = browser.new_page(base_url=url, viewport={"width": width, "height": height})
        with direct.expect_response(lambda r: "/api/morning-report?" in r.url) as report:
            direct.goto("/#plugin/stats/morning-report")
        assert report.value.ok
        expect(direct.locator(".stats-tabs [aria-selected=true]")).to_have_text("morning report")
        expect(direct.locator("#mr-kpis [data-kpi]")).to_have_count(7)
        expect(direct.locator("dialog[open], #morning-report-btn, dialog.mr")).to_have_count(0)
        browser.close()
    assert problems == []
