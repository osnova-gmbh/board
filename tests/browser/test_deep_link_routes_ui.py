"""Clean app routes in the address: #app/settings/<tab> opens the settings canvas app on that tab, next to the boards,
threads and stats routes; a typed or pasted link works on load and on hashchange, an unknown app or tab opens nothing
and leaves the page as it was. Desktop and phone."""
import os
import sys
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ui_e2e import OUT, build, capture, server


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
def test_app_routes_in_the_address(tmp_path, width, height):
    OUT.mkdir(parents=True, exist_ok=True)
    build(tmp_path)
    problems = []
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(viewport={"width": width, "height": height})
        page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: problems.append(str(e)))
        page.goto(url + "/#app/settings/appearance")
        expect(page.locator("#who")).to_be_visible()
        expect(page.locator('[data-settings-tab="appearance"]')).to_have_attribute("aria-selected", "true")
        expect(page.locator("#settings-appearance")).to_be_visible()
        assert page.evaluate("location.hash") == "#app/settings/appearance"
        assert page.evaluate("document.querySelectorAll('dialog[open]').length") == 0, "settings is an app, not a pop-up"
        capture(page, [], f"deep-link-settings-appearance-{width}.png", "settings app on its appearance tab")

        for tab in ("engines", "general"):
            page.evaluate(f"location.hash = '#app/settings/{tab}'")
            expect(page.locator(f'[data-settings-tab="{tab}"]')).to_have_attribute("aria-selected", "true")
            expect(page.locator(f"#settings-{tab}")).to_be_visible()

        page.evaluate("location.hash = '#app/boards/all'")
        expect(page.locator("body")).to_have_attribute("data-main-view", "boards")
        expect(page.locator("#who")).to_be_hidden()
        page.evaluate("location.hash = '#app/threads/needs'")   # the alias of the "needs you" tab
        expect(page.locator("body")).to_have_attribute("data-main-view", "threads")
        expect(page.locator('.threads-tabs .tab[data-f="need"]')).to_have_attribute("aria-selected", "true")
        page.evaluate("location.hash = '#app/stats/morning-report'")
        expect(page.locator("#dash-morning")).to_be_visible()
        assert page.evaluate("document.querySelectorAll('dialog[open]').length") == 0

        # an unknown app or tab does nothing: the stats app stays open and visible, and settings never opens
        stats_hash = page.evaluate("location.hash")
        for bad in ("#app/nowhere/all", "#app/settings/unknown", "#app/boards/nope", "#app/threads/nope"):
            page.evaluate(f"location.hash = '{bad}'")
            expect(page.locator("body")).to_have_attribute("data-main-view", "stats")
            expect(page.locator("#dash")).to_be_visible()
            expect(page.locator("#who")).to_be_hidden()
            assert page.evaluate("location.hash") == bad or page.evaluate("location.hash") == stats_hash
        browser.close()
    assert problems == []
