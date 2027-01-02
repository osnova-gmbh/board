"""Real-server Playwright check of the System Health card.

- the built-in plugin is on by default and its row shows the admission decision that holds local work
- a RAM threshold above this machine's free memory pauses new local work, and the row says why
- 1440x900 and 390x844: 0 console or page errors, 0px horizontal overflow
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE))

from test_ui_e2e import OUT, server


def test_system_health_card_shows_the_cooldown_at_desktop_and_phone_width(tmp_path):
    settings = {"health_guard": {"min_ram_free_mb": 999999999, "max_load_per_cpu": 0},
                "plugins": {"morning-pr-report": {"enabled": False}}}
    overrides = {"BOARD_PLUGINS": "1"}
    with server(tmp_path, settings=settings, claude=tmp_path / "absent-claude", overrides=overrides) as (url, _), \
            sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        OUT.mkdir(parents=True, exist_ok=True)
        errors: list[str] = []
        try:
            for tag, width, height in (("desktop", 1440, 900), ("mobile", 390, 844)):
                page = browser.new_page(base_url=url, viewport={"width": width, "height": height})
                page.on("pageerror", lambda exc, tag=tag: errors.append(f"{tag} pageerror: {exc}"))
                page.on("console", lambda msg, tag=tag: errors.append(f"{tag} console: {msg.text}")
                        if msg.type == "error" else None)
                page.goto("/")
                expect(page.locator("#menu-btn")).to_be_attached(timeout=20000)
                page.locator("#menu-btn").click()
                with page.expect_response(lambda r: r.url.endswith("/api/plugins") and r.ok):
                    page.locator('#who [data-settings-tab="plugins"]').click()
                row = page.locator('[data-plugin-id="system-health"]')
                expect(row).to_be_visible(timeout=20000)
                expect(row.locator("[data-plugin-toggle]")).to_be_checked()
                deadline = time.monotonic() + 30       # a slow first sample finishes in the background
                while not (report := page.request.get("/api/health/system").json()).get("sampled_at"):
                    assert time.monotonic() < deadline, report
                    time.sleep(0.2)
                assert report["running"] and not report["stale"], report
                page.locator("#plugins-reload").click()           # the row then shows that first reading
                expect(page.locator("#plugins-status")).to_contain_text("Reloaded plugins")
                line = row.locator(".plugin-card-line")
                if report["ram_free_mb"] is not None:
                    assert report["admission"]["state"] == "pause", report
                    expect(line).to_contain_text("New local work paused: free RAM")
                else:
                    expect(line).to_contain_text(report["admission"]["reason"] or "Hardware ready for local work")
                expect(line).to_contain_text("CPU temperature (C)")
                row.scroll_into_view_if_needed()
                sizes = page.evaluate("({sw: document.documentElement.scrollWidth, iw: window.innerWidth})")
                assert sizes["sw"] <= width and sizes["iw"] == width, sizes
                box = line.bounding_box()
                assert box and box["x"] >= 0 and box["x"] + box["width"] <= width, box
                page.screenshot(path=str(OUT / f"system-health-card-{tag}.png"), animations="disabled")
                page.close()
        finally:
            browser.close()
        assert errors == [], errors
