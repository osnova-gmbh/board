"""The stats view's cycle-time & 1M-token burn-rate section and its subscription quota & reset horizon summary, on a
real board process: the page reads GET /api/stats/cycle-times and GET /api/quota from a data folder seeded with
threads, a run ledger and quota readings, and an empty data folder shows "not measured" instead of numbers."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))

from board.db import SqliteBoardStore
from test_ui_e2e import OUT, server

BASE = 1_767_225_600
SIZES = ("tiny", "small", "medium", "large", "hierarchical")


def stamp(secs: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(secs))


def work_thread(n: int, **facts) -> dict:
    return {"id": f"T{n}", "uuid": f"00000000-0000-4000-8000-{n:012d}", "kind": "work", "status": "done",
            "title": f"measured work {n}", "requestedAt": BASE, "receivedAt": BASE + 60, "outcome": "closed", **facts}


def seed(data: Path) -> float:
    """Three closed work threads (two with tier and triaged size, one without), their runs, and four accounts' usage."""
    now = time.time()
    threads = {"T5": work_thread(5, firstStartedAt=BASE + 120, closedAt=BASE + 720),
               "T6": work_thread(6, firstStartedAt=BASE + 300, closedAt=BASE + 1200),
               "T7": work_thread(7, closedAt=BASE + 900),
               "T8": {"id": "T8", "uuid": "00000000-0000-4000-8000-000000000008", "kind": "work", "status": "need",
                      "title": "parked for a reset", "engine": "claude", "run": "idle", "cwd": str(data),
                      "parked": {"on": "quota-reset", "msg": "m8", "at": stamp(now)},
                      "limit": {"rest": "quota-reset", "msg": "m8", "at": stamp(now), "until": stamp(now + 5 * 3600),
                                "what": "quota-reset", "why": "every build subscription is Red or out"}}}
    quota = {"claude": {"five_hour": {"window": "five_hour", "used": 97.0, "resets": stamp(now + 3 * 3600), "at": stamp(now),
                                      "status": "allowed_warning", "basis": "subscription_allowance"}},
             "codex": {"primary": {"window": "primary", "used": 20.0, "resets": stamp(now + 2 * 3600), "at": stamp(now),
                                   "status": "", "basis": "subscription_allowance"}},
             "pi": {"primary": {"window": "primary", "used": 85.0, "resets": "", "at": stamp(now),
                                "status": "", "basis": "subscription_allowance"}}}
    messages = [{"id": "m8", "thread": "T8", "state": "queued", "text": "continue after the reset", "from": "board",
                 "at": stamp(now)}]
    SqliteBoardStore(data / "board.db").write_state({
        "threads": threads, "messages": messages, "permissions": [], "quota": quota,
        "accounts": {"antigravity": {"until": stamp(now + 5 * 3600), "why": "usage limit"}}})
    runs = [{"ev": "start", "run": "a", "thread": "T5", "serviceTier": "priority", "size": "small", "sizeSource": "triage",
             "kind": "work", "at": BASE + 120},
            {"ev": "end", "run": "a", "end": BASE + 420, "tokens": 200_000, "outcome": "answered"},
            {"ev": "start", "run": "b", "thread": "T6", "serviceTier": "normal", "size": "large", "sizeSource": "triage",
             "kind": "work", "at": BASE + 300},
            {"ev": "end", "run": "b", "end": BASE + 900, "tokens": 500_000, "outcome": "answered"},
            {"ev": "start", "run": "c", "thread": "T7", "kind": "work", "at": BASE + 300}]
    (data / "usage.jsonl").write_text("".join(json.dumps(r) + "\n" for r in runs), encoding="utf-8")
    return now


def stand_in(data: Path) -> Path:
    """A real program named claude that never runs here: it makes claude a build engine this machine can start."""
    program = data / "bin" / ("claude.exe" if os.name == "nt" else "claude")
    program.parent.mkdir()
    if os.name == "nt":
        program.write_bytes(Path(sys.executable).read_bytes())
    else:
        program.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        program.chmod(0o755)
    return program


def open_stats(page):
    with page.expect_response(lambda r: r.url.split("?", 1)[0].endswith("/api/quota") and r.ok, timeout=30000):
        page.locator("#dash-open").click()
    expect(page.locator("#dash")).to_be_visible()
    page.locator(".stats-tabs").get_by_role("tab", name="latency").click()      # cycle times and quota sit on the latency tab
    section = page.locator('[data-cy="cycles"]')
    expect(section.locator(".cy-grid")).to_be_visible(timeout=20000)
    expect(page.locator('[data-cy="quota"] h3')).to_be_visible()
    return section


def cell(page, tier: str, size: str):
    return page.locator(f'[data-cy="cycles"] [data-cy-tier="{tier}"] [data-cy-cell="{tier}|{size}"]')


def test_cycle_times_and_quota_render_measured_numbers_from_the_live_board(tmp_path):
    seed(tmp_path)
    # Pool cycling keeps the parked thread waiting for a reset: its only build engine, claude, is Red.
    with server(tmp_path, settings={"continuity": {"enabled": True, "pool_cycling": True, "order": {"work": ["claude"]}}}, claude=stand_in(tmp_path)) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": 1440, "height": 1000})
        page.goto("/")
        report = page.request.get("/api/stats/cycle-times").json()
        quota = page.request.get("/api/quota").json()
        groups = {(g["serviceTier"], g["complexity"]): g for g in report["groups"]}
        assert set(groups) == {("priority", "small"), ("normal", "large"), ("unreported", "unreported")}
        section = open_stats(page)

        # Overall stages come straight from the report: end to end 15 / 20 min over 3 threads; the parked one is open.
        end = page.locator('[data-cy-stage-row="endToEnd"] td')
        stages = report["stages"]["endToEnd"]
        assert (stages["n"], stages["unreported"], stages["median"], stages["p90"]) == (3, 1, 15, 20)
        expect(end).to_have_text(["End to end", "15 min", "20 min", "3", "1"])
        expect(page.locator('[data-cy-stage-row="startToFirstPr"] td').nth(1)).to_have_text("not measured")
        expect(section.locator(".cy-sum")).to_contain_text("4 threads · 4 episodes")

        # Every tier × complexity cell is present; measured ones show the report's numbers, the rest say so.
        expect(section.locator(".cy-grid thead th")).to_have_text(["Service tier", *SIZES, "unreported"])
        for tier in ("ultrafast", "priority", "normal", "unreported"):
            expect(section.locator(f'[data-cy-tier="{tier}"] td.cy-cell')).to_have_count(len(SIZES) + 1)
        small = cell(page, "priority", "small")
        burn = groups["priority", "small"]["burn"]["minutesPerMillionTokens"]
        assert (burn["n"], burn["unreported"], burn["median"]) == (1, 0, 25)
        expect(small).to_contain_text("per 1M tokens 25 min median · p90 25 min")
        expect(small).to_contain_text("End to end 12 min median · p90 12 min")
        expect(small).to_contain_text("n 1 · unreported 0")
        expect(small).to_contain_text("1 thread · 1 of 1 runs measured")
        expect(cell(page, "normal", "large")).to_contain_text("per 1M tokens 20 min")
        unreported = cell(page, "unreported", "unreported")
        expect(unreported.locator(".cy-dist").first).to_contain_text("not measured")
        expect(unreported.locator(".cy-dist").first).to_contain_text("n 0 · unreported 1")
        expect(unreported).to_contain_text("0 of 1 runs measured")
        for tier, size in (("ultrafast", "tiny"), ("priority", "hierarchical"), ("normal", "small")):
            expect(cell(page, tier, size)).to_have_class("cy-cell cy-empty")
            expect(cell(page, tier, size)).to_have_text("not measured")
            expect(cell(page, tier, size)).not_to_contain_text("min")

        # The stage picker re-renders the grid for another stage and is kept across a reload.
        section.locator("[data-cy-stage]").select_option("requestToStart")
        expect(small).to_contain_text("Request → start 2 min")
        page.reload()     # the stats stay open across a reload (sessionStorage), and so does the chosen stage
        expect(page.locator("[data-cy-stage]")).to_have_value("requestToStart", timeout=20000)

        # Quota: level, used %, next reset with its source, burn-soon and parked work, as GET /api/quota says.
        accounts = quota["accounts"]
        assert (accounts["claude"]["level"], accounts["codex"]["level"], accounts["antigravity"]["level"]) == ("red", "green", "out")
        assert accounts["codex"]["burnSoon"] and not accounts["claude"]["burnSoon"]
        assert accounts["claude"]["resetSource"] == "live" and quota["parkedWorkCount"] == 1
        box = page.locator('[data-cy="quota"]')
        claude = box.locator('[data-cy-account="claude"] td')
        expect(claude.nth(1)).to_have_text("red")
        expect(claude.nth(2)).to_have_text("97% five_hour")
        expect(claude.nth(3)).to_contain_text(accounts["claude"]["nextExpectedReset"][:16].replace("T", " ") + " UTC")
        expect(claude.nth(3)).to_contain_text("live · in 3 h")
        expect(box.locator('[data-cy-account="claude"] .cy-burn')).to_have_count(0)
        codex = box.locator('[data-cy-account="codex"] td')
        expect(codex.nth(0)).to_contain_text("burn soon")
        expect(codex.nth(1)).to_have_text("green")
        expect(codex.nth(2)).to_have_text("20% primary")
        expect(box.locator('[data-cy-account="antigravity"] td').nth(1)).to_have_text("out")
        expect(box.locator('[data-cy-account="antigravity"] td').nth(2)).to_have_text("not measured")
        expect(box.locator('[data-cy-account="pi"] td').nth(1)).to_have_text("yellow")
        expect(box.locator(".cy-parked")).to_have_attribute("data-cy-parked", "1")
        expect(box.locator(".cy-parked")).to_contain_text("1 work thread parked until a build subscription resets")
        page.locator('[data-cy="cycles"]').scroll_into_view_if_needed()
        page.screenshot(path=OUT / "stats-cycles-quota.png", full_page=True, animations="disabled")
        browser.close()


def test_empty_board_shows_not_measured_and_no_parked_work(tmp_path):
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": 390, "height": 844})
        page.goto("/")
        report = page.request.get("/api/stats/cycle-times").json()
        quota = page.request.get("/api/quota").json()
        assert report["groups"] == [] and report["threads"] == 0
        section = open_stats(page)
        expect(section.locator(".cy-sum")).to_contain_text("0 threads · 0 episodes")
        cells = section.locator("td.cy-cell")
        expect(cells).to_have_count(3 * len(SIZES))       # the three service tiers, nothing invented beyond them
        expect(section.locator("td.cy-empty")).to_have_count(3 * len(SIZES))
        for row in section.locator("[data-cy-stage-row]").all():
            tds = row.locator("td")
            expect(tds.nth(1)).to_have_text("not measured")
            expect(tds.nth(2)).to_have_text("not measured")
            expect(tds.nth(3)).to_have_text("0")
        assert not section.locator(".cy-grid b").count()   # no bold figure anywhere: nothing was measured
        box = page.locator('[data-cy="quota"]')
        expect(box.locator(".cy-parked")).to_have_count(0)
        assert quota["parkedWorkCount"] == 0
        for name, account in quota["accounts"].items():
            row = box.locator(f'[data-cy-account="{name}"] td')
            expect(row.nth(1)).to_have_text(account["level"])
            expect(row.nth(2)).to_have_text("not measured")
            if not account["nextExpectedReset"]:
                expect(row.nth(3)).to_have_text("no reset known")
        if not quota["accounts"]:
            expect(box).to_contain_text("no subscription accounts measured yet")
        # On a phone the wide grid scrolls inside its box instead of widening the page.
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        section.scroll_into_view_if_needed()
        page.screenshot(path=OUT / "stats-cycles-quota-empty-phone.png", full_page=True, animations="disabled")
        browser.close()


def test_cloud_vm_line_shows_the_daily_launches_the_measured_limit_and_where_work_goes(tmp_path):
    from board import agy_vm_limit as vm
    usage = tmp_path / vm.FILE_NAME
    for _ in range(3):
        vm.record_launch(path=usage)
    vm.record_limit_hit("Failed to send message: daily remote sandbox compute limit reached", path=usage)
    vm.record_concurrent_hit("resource_exhausted: reached its running-environment limit", path=usage)
    with server(tmp_path, settings={"agy_cloud_vm": {"overflow_policy": "park"}}) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": 390, "height": 844})
        page.goto("/")
        agy = page.request.get("/api/quota").json()["agyCloudVm"]
        assert (agy["launches"], agy["limitHit"], agy["limitHitCount"], agy["overflowTarget"]) == (3, True, 3, "park_until_reset")
        open_stats(page)
        line = page.locator('[data-cy="quota"] .cy-vm')
        expect(line).to_have_attribute("data-cy-vm", "park_until_reset")
        expect(line).to_contain_text(f"Cloud VMs (Antigravity, Pacific day {agy['pacificDay']}): 3 launched")
        expect(line).to_contain_text("limit hit at 3 launches")
        expect(line).to_contain_text("new work: parked until reset")
        expect(line).to_contain_text("resets " + agy["resetAt"][:16].replace("T", " ") + " UTC")
        env = line.locator(".cy-vm-env")
        expect(env).to_contain_text("Environment cap reached at " + agy["concurrentHitAt"][:16].replace("T", " ") + " UTC")
        expect(env).to_contain_text("retry after " + agy["concurrentRetryAt"][:16].replace("T", " ") + " UTC")
        expect(env).to_contain_text("clean up finished or cancelled Antigravity environments")
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        line.scroll_into_view_if_needed()
        page.screenshot(path=OUT / "stats-quota-cloud-vms.png", full_page=False, animations="disabled")
        browser.close()
