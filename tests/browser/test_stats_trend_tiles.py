"""The stats' decisions-per-thread trend and its four KPI tiles on a real board process, at desktop and phone sizes: the
trend is drawn from GET /api/stats (always in view, under the tiles) with one marker per active bucket and date labels
that never overlap, the four tiles are exactly the same size, and the page never stays on a stale-snapshot notice."""
from __future__ import annotations

import json
import math
import os
import sys
import time
from itertools import pairwise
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
    """Two work threads a day for fourteen days; three decisions reach the owner per thread in the earlier week, one in
    the last. The last day has runs in several two-hour spans, for the day view."""
    now = time.time()
    runs, decisions = [], []
    for day in range(14):
        at = now - (14 - day) * DAY + 3 * 3600
        for k in range(2):
            tid = f"W{day}{k}"
            runs.append({"ev": "start", "run": f"r{day}{k}", "thread": tid, "kind": "work", "engine": "claude",
                         "model": "opus", "at": at + k})
            runs.append({"ev": "end", "run": f"r{day}{k}", "end": at + 600 + k, "outcome": "answered"})
            for n in range(3 if day < 7 else 1):
                decisions.append({"thread": tid, "decision": "ask-user", "at": stamp(at + 60 + n)})
    for span in range(4):
        at = now - (span * 2 + 1) * 3600
        tid = f"H{span}"
        runs.append({"ev": "start", "run": f"h{span}", "thread": tid, "kind": "work", "engine": "claude", "at": at})
        decisions.append({"thread": tid, "decision": "ask-user", "at": stamp(at + 30)})
    (data / "usage.jsonl").write_text("".join(json.dumps(r) + "\n" for r in runs), encoding="utf-8")
    (data / "decisions.jsonl").write_text("".join(json.dumps(d) + "\n" for d in decisions), encoding="utf-8")


def open_stats(page) -> None:
    def scorecard(response):
        return response.url.split("?", 1)[0].endswith("/api/stats") and response.ok and bool(response.json().get("scorecard"))

    with page.expect_response(scorecard, timeout=60000):
        page.locator("#dash-open").click()
    expect(page.locator(".sc-grid > details")).to_have_count(4)
    expect(page.locator("#dash-body")).not_to_have_attribute("aria-busy", "true")


def boxes(page, selector):
    return page.locator(selector).evaluate_all("els => els.map(e => { const r = e.getBoundingClientRect(); "
                                               "return {x: r.x, y: r.y, w: r.width, h: r.height}; })")


def check_tiles(page):
    tiles = boxes(page, ".sc-grid > details")
    assert len(tiles) == 4
    for tile in tiles[1:]:
        assert abs(tile["w"] - tiles[0]["w"]) <= 2 and abs(tile["h"] - tiles[0]["h"]) <= 2, tiles
    for kicker in ("North star · output", "North star · autonomy", "Efficiency · cost", "Quality · CI"):
        expect(page.locator(".sc-grid > details .sc-kicker").filter(has_text=kicker)).to_have_count(1)
    expect(page.locator(".sc-grid > details summary .sc-line")).to_have_count(4)
    formula = page.locator("[data-decisions-formula]")      # the owner-burden formula is on the tile itself
    expect(formula).to_contain_text("0 owner clicks/answers + ")
    expect(formula).to_contain_text("open escalations awaiting you")
    expect(formula).to_contain_text("automated completions/parks excluded")
    # the "more" line sits at the bottom of every tile, at the same height across a row
    more = boxes(page, ".sc-grid > details summary .sc-more")
    rows: dict[int, list[float]] = {}
    for tile, line in zip(tiles, more, strict=True):
        rows.setdefault(round(tile["y"]), []).append(line["y"] + line["h"])
        assert tile["y"] + tile["h"] - (line["y"] + line["h"]) < 20
    for bottoms in rows.values():
        assert max(bottoms) - min(bottoms) <= 2


def check_trend(page, points: int):
    trend = page.locator('section.sc-trend[data-evidence="decisionsTrend"]')
    expect(trend).to_be_visible()
    expect(trend.locator("h3")).to_have_text("Decisions per thread · trend")
    # directly under the tiles, never inside a closed drawer
    assert trend.evaluate("el => el.previousElementSibling.classList.contains('sc-grid') && !el.closest('details')")
    svg = trend.locator("svg.sc-trend-svg")
    expect(svg).to_be_visible()
    markup = svg.evaluate("el => el.outerHTML")
    assert "NaN" not in markup and "undefined" not in markup and "Infinity" not in markup
    expect(svg.locator("circle.sc-td")).to_have_count(points)
    expect(svg.locator("circle.sc-td title").first).to_contain_text("decisions per thread")
    expect(svg.locator("path.sc-tl")).not_to_have_count(0)
    labels = boxes(page, ".sc-trend svg .sc-tx")
    assert len(labels) >= 2
    labels.sort(key=lambda b: b["x"])
    for a, b in pairwise(labels):
        assert a["x"] + a["w"] <= b["x"] + 0.5, labels          # no two date labels overlap
    plot = boxes(page, ".sc-trend svg")[0]
    section = boxes(page, ".sc-trend")[0]
    assert plot["x"] >= section["x"] - 0.5 and plot["x"] + plot["w"] <= section["x"] + section["w"] + 0.5
    return trend


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
def test_trend_and_equal_kpi_tiles_from_the_live_board(tmp_path, width, height):
    seed(tmp_path)
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": width, "height": height})
        page.goto("/")
        open_stats(page)
        week = page.request.get("/api/stats?period=week&scorecard=1").json()
        trend_data = week["scorecard"]["decisionsTrend"]
        assert trend_data["bucketCount"] == 14 and trend_data["direction"] == "down"
        active = sum(1 for p in trend_data["points"] if p["threads"] and p["decisionsPerThread"] is not None)
        trend = check_trend(page, active)
        expect(trend.locator(".sc-trend-sum")).to_have_class("sc-trend-sum sc-down")
        expect(trend.locator(".sc-tp")).to_have_count(1)            # the previous week's dashed line
        check_tiles(page)
        expect(page.locator(".sc > p").first).not_to_contain_text("stale snapshot")
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        page.locator(".sc-grid").scroll_into_view_if_needed()
        tag = "desktop" if width > 600 else "phone"
        page.screenshot(path=OUT / f"stats-trend-tiles-{tag}.png", animations="disabled")
        trend.screenshot(path=OUT / f"stats-trend-{tag}.png", animations="disabled")

        # opening one tile's drawer grows that tile only; its closed neighbours keep their size
        closed = boxes(page, ".sc-grid > details")
        page.locator(".sc-grid > details").nth(2).locator("summary").click()
        expect(page.locator(".sc-grid > details").nth(2)).to_have_attribute("open", "")
        after = boxes(page, ".sc-grid > details")
        assert after[2]["h"] > closed[2]["h"]
        assert abs(after[3]["h"] - after[2]["h"]) > 2 or width <= 600
        page.locator(".sc-grid > details").nth(2).locator("summary").click()
        check_tiles(page)

        # the day view: twelve two-hour spans
        with page.expect_response(lambda r: "period=day" in r.url and r.url.split("?", 1)[0].endswith("/api/stats") and r.ok):
            page.locator('[data-dash-period="day"]').first.click()
        day = page.request.get("/api/stats?period=day&scorecard=1").json()["scorecard"]["decisionsTrend"]
        assert day["bucketCount"] == 12 and all(p["to"] - p["from"] == 7200 for p in day["points"])
        active = sum(1 for p in day["points"] if p["threads"] and p["decisionsPerThread"] is not None)
        assert active >= 2
        check_trend(page, active)
        check_tiles(page)
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        assert math.isfinite(day["current"])
        browser.close()
