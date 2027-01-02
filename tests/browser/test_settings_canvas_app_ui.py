"""Real-server Playwright checks of the settings Canvas App.

- the gear on the bridge opens `settings` in the workspace canvas: no dialog, no dropdown menu
- the shared canvas tab skeleton: general, engines, federation, plugins, appearance
- the dark-mode switch lives in the appearance tab; the top toolbar has no moon or sun button
- 1440x900 and 390x844: 0 console or page errors, 0px horizontal overflow
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))

from test_ui_e2e import OUT, server
from test_plugins_standard_e2e import _write_standard_plugin_dir

TABS = ["general", "engines", "federation", "plugins", "appearance"]


def _watch(page, errors: list[str], tag: str) -> None:
    page.on("pageerror", lambda exc: errors.append(f"{tag} pageerror: {exc}"))
    page.on("console", lambda msg: errors.append(f"{tag} console: {msg.text}") if msg.type == "error" else None)


def _no_overflow(page, width: int) -> None:
    sizes = page.evaluate("({sw: document.documentElement.scrollWidth, iw: window.innerWidth})")
    assert sizes["sw"] <= width and sizes["iw"] == width, sizes


def _walk(page, errors, width: int, shot: str) -> None:
    page.goto("/")
    expect(page.locator("#menu-btn")).to_be_attached(timeout=20000)
    assert page.locator(".toolbar #theme-toggle, .toolbar .board-menu, #board-menu[role=menu]").count() == 0
    assert page.locator("dialog#who").count() == 0
    page.locator("#menu-btn").click()
    app = page.locator("#who")
    expect(app).to_be_visible(timeout=20000)
    assert app.evaluate("el => el.tagName.toLowerCase()") == "section"
    assert page.locator("dialog[open]").count() == 0
    assert page.locator("#menu-btn").get_attribute("aria-pressed") == "true"
    assert page.locator("#who .settings-tabs [role=tab]").evaluate_all("els => els.map(e => e.textContent.trim())") == TABS
    expect(page.locator("#settings-general")).to_be_visible()
    for tab in TABS:
        page.locator(f'#who [data-settings-tab="{tab}"]').click()
        expect(page.locator(f"#settings-{tab}")).to_be_visible()
        assert page.locator("#who .canvas-panel:visible").count() == 1
        _no_overflow(page, width)
    page.locator("#tab-federation").click()
    expect(page.locator("#fed-mode")).to_contain_text("Active mode")
    expect(page.locator("#fed-check")).to_have_text("Federation off")
    page.locator("#tab-plugins").click()
    row = page.locator('[data-plugin-id="telemetry-echo"]')
    toggle = row.locator("[data-plugin-toggle]")
    toggle.check()
    expect(toggle).to_be_enabled()
    expect(toggle).to_be_checked()
    row.locator("[data-configure]").click()
    field = row.get_by_label("prefix")
    field.fill(shot)
    row.get_by_text("Save settings").click()
    expect(row.locator("output")).to_have_text("Saved")
    _no_overflow(page, width)
    page.screenshot(path=str(OUT / f"plugin-{shot}.png"))
    toggle.uncheck()
    expect(toggle).to_be_enabled()
    expect(toggle).not_to_be_checked()
    row.locator("[data-configure]").click()
    expect(field).to_have_value(shot)
    expect(page.locator("dialog[open]")).to_have_count(0)
    page.locator('#who [data-settings-tab="general"]').click()
    expect(page.locator("#settings-runs .settings-field").first).to_be_visible(timeout=20000)
    # dark mode belongs to appearance
    page.locator('#who [data-settings-tab="appearance"]').click()
    switch = page.locator("#theme-toggle")
    expect(switch).not_to_be_checked()
    switch.check()
    expect(page.locator("html.dark")).to_have_count(1)
    assert page.evaluate("localStorage.getItem('theme')") == "dark"
    _no_overflow(page, width)
    OUT.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(OUT / f"settings-app-{shot}.png"))
    page.reload()
    page.locator("#menu-btn").click()
    page.locator('#who [data-settings-tab="appearance"]').click()
    expect(page.locator("#theme-toggle")).to_be_checked()
    page.locator("#theme-toggle").uncheck()
    expect(page.locator("html.dark")).to_have_count(0)
    # the gear again returns to the threads
    page.locator("#menu-btn").click()
    expect(app).to_be_hidden()
    expect(page.locator(".table-container")).to_be_visible()


def test_settings_canvas_app(tmp_path):
    _write_standard_plugin_dir(tmp_path / "plugins" / "telemetry-echo")
    with server(tmp_path, claude=tmp_path / "absent-claude") as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        OUT.mkdir(parents=True, exist_ok=True)
        errors: list[str] = []
        try:
            for tag, size, width in (("desktop", {"width": 1440, "height": 900}, 1440), ("mobile", {"width": 390, "height": 844}, 390)):
                page = browser.new_page(base_url=url, viewport=size)
                _watch(page, errors, tag)
                _walk(page, errors, width, tag)
                page.close()
        finally:
            browser.close()
        assert errors == [], errors
