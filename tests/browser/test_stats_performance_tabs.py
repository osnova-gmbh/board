"""The stats' performance and latency tabs on a real board process, at desktop and phone sizes and in the light and the
classic dark theme: the tabs switch, the charts are inline SVG drawn from GET /api/stats/performance and /api/stats/tokens,
hovering (or focusing) a bar or a point shows its tooltip, nothing is fetched from another origin, and the page never
scrolls sideways."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))

from test_ui_e2e import OUT, server

DAY = 86400


def stamp(secs: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(secs))


def seed(data: Path) -> None:
    now = time.time()
    runs, decisions = [], []
    for day in range(6):
        for k, (engine, outcome) in enumerate((("claude", "answered"), ("codex", "failed"), ("claude", "answered"))):
            at = now - day * DAY - 3600 * (k + 1)
            rid = f"r{day}{k}"
            runs.append({"ev": "start", "run": rid, "thread": f"W{day}{k}", "kind": "work", "engine": engine, "model": "m1", "at": at})
            runs.append({"ev": "end", "run": rid, "end": at + 120 + 30 * k, "outcome": outcome,
                         "use": {"m1": {"in": 1000, "out": 400, "cw": 200, "cr": 5000, "usd": 0.5}}})
        for n in range(4):
            decisions.append({"thread": f"W{day}0", "decision": "continue", "source": "engine", "engine_secs": 2 + n * 3 + day,
                              "at": stamp(now - day * DAY - 1800 - n)})
    (data / "usage.jsonl").write_text("".join(json.dumps(r) + "\n" for r in runs), encoding="utf-8")
    (data / "decisions.jsonl").write_text("".join(json.dumps(d) + "\n" for d in decisions), encoding="utf-8")


def open_tab(page, tab: str) -> None:
    page.locator("#dash-open").click()
    with page.expect_response(lambda r: r.url.split("?", 1)[0].endswith("/api/stats/performance") and r.ok, timeout=60000):
        page.locator(f'[data-stab-go="{tab}"]').click()
    expect(page.locator(f"#pf-{tab} svg.pf-svg").first).to_be_visible()


def hover_shows_tip(page, hits, contains: str, index: int = 2) -> None:
    hit = hits.nth(index)
    hit.evaluate("el => el.scrollIntoView({block: 'center'})")
    hit.hover(force=True)
    tip = page.locator(".pf-tip:visible")
    expect(tip).to_be_visible()
    expect(tip).to_contain_text(contains)
    box, svg = tip.bounding_box(), tip.locator("xpath=..").bounding_box()
    assert box and svg and box["x"] >= svg["x"] - 1 and box["x"] + box["width"] <= svg["x"] + svg["width"] + 1
    page.mouse.move(0, 0)
    expect(tip).to_be_hidden()


@pytest.mark.parametrize("width,height,theme", [(1440, 900, "light"), (390, 844, "light"), (1440, 900, "dark"), (390, 844, "dark")])
def test_performance_and_latency_tabs_from_the_live_board(tmp_path, width, height, theme):
    seed(tmp_path)
    foreign: list[str] = []
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": width, "height": height})
        page.on("request", lambda r: foreign.append(r.url) if not r.url.startswith(url) and not r.url.startswith("data:") else None)
        if theme == "dark":
            page.add_init_script("localStorage.setItem('theme', 'dark')")
        page.goto("/")
        open_tab(page, "performance")
        expect(page.locator('[data-stab-go="performance"]')).to_have_attribute("aria-selected", "true")
        expect(page.locator("#pf-latency")).to_be_hidden()
        perf = page.request.get("/api/stats/performance?period=week").json()
        assert len(perf["buckets"]) == 7 and sum(b["started"] for b in perf["buckets"]) == 18
        assert {e["engine"] for e in perf["engines"]} == {"claude", "codex"}
        box = page.locator("#pf-performance")
        expect(box.locator("rect.pf-ok").first).to_be_visible()
        expect(box.locator("rect.pf-bad").first).to_be_visible()
        expect(box.locator("svg.pf-rows")).to_have_count(2)          # tokens and spend, engine health
        expect(box).to_contain_text("engine health")
        expect(box).to_contain_text("codex")
        if theme == "dark":
            assert page.evaluate("document.documentElement.classList.contains('dark')")
        markup = box.evaluate("el => el.innerHTML")
        assert "NaN" not in markup and "undefined" not in markup and "Infinity" not in markup
        hover_shows_tip(page, page.locator("#pf-performance svg.pf-svg").first.locator(".pf-hit"), "started")
        hover_shows_tip(page, page.locator("#pf-performance svg.pf-rows").nth(1).locator(".pf-hit"), "failed", 1)
        tag = f"{'desktop' if width > 600 else 'phone'}-{theme}"
        page.screenshot(path=OUT / f"stats-performance-{tag}.png", animations="disabled", full_page=False)

        with page.expect_response(lambda r: r.url.split("?", 1)[0].endswith("/api/stats/performance") and r.ok):
            page.locator('[data-stab-go="latency"]').click()
        box = page.locator("#pf-latency")
        expect(box).to_be_visible()
        expect(page.locator("#pf-performance")).to_be_hidden()
        expect(box.locator("svg.pf-svg polyline.pf-p95")).not_to_have_count(0)
        expect(box.locator('[data-pf-val="p50"]')).not_to_have_text("–")
        expect(box.locator('[data-pf-val="p95"]')).not_to_have_text("–")
        hover_shows_tip(page, page.locator("#pf-latency svg.pf-svg .pf-hit"), "p50")
        page.locator("#pf-latency svg.pf-svg .pf-hit").nth(1).focus()            # the keyboard shows it too
        expect(page.locator(".pf-tip:visible")).to_contain_text("p95")
        page.screenshot(path=OUT / f"stats-latency-{tag}.png", animations="disabled", full_page=False)

        page.locator('[data-stab-go="overview"]').click()
        expect(page.locator("#dash-body")).to_be_visible()
        expect(box).to_be_hidden()
        page.locator('[data-stab-go="performance"]').click()      # and the tab is kept when the page reloads itself
        page.reload()
        expect(page.locator("#pf-performance svg.pf-svg").first).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        assert foreign == [], foreign
        browser.close()
