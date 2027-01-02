"""Real-server Playwright checks of the plugins Canvas App: a bridge button opens the app, built on the shared canvas skeleton.

- the bridge gains a fifth item, plugins, with the same size and vanish-on-hover dot as its siblings and no line of its own
- tabs installed / available / health: an installed drop-in plugin lists with its descriptor and status, can be disabled,
  configured and uninstalled (after a confirm); a built-in plugin lists as available and can be enabled; a plugin is
  installed from a path; health shows the counts
- a string setting keeps its text (``001`` stays ``001``); an uninstall whose settings cleanup fails says so, and a
  second uninstall finishes it; available is captured with its install form, and an enabled built-in moves to installed
- 1440x900 and 390x844: 0 console or page errors, 0px horizontal overflow; with BOARD_RECORD_UAT=1 a video of each
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))

from test_ui_e2e import OUT, capture, server, theme_contrast


def _watch(page, errors, tag):
    page.on("pageerror", lambda exc: errors.append(f"{tag} pageerror: {exc}"))
    page.on("console", lambda msg: errors.append(f"{tag} console: {msg.text}") if msg.type == "error" else None)


def _overflow(page):
    return page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")


RECORD = os.getenv("BOARD_RECORD_UAT") == "1"     # motion: a video per viewport, where ffmpeg is installed


def _context_opts(url, width, height, video_dir):
    opts = {"base_url": url, "viewport": {"width": width, "height": height}}
    if RECORD:
        opts.update(record_video_dir=str(video_dir), record_video_size={"width": width, "height": height})
    return opts


def test_plugins_canvas_app_desktop_and_mobile(tmp_path):
    OUT.mkdir(parents=True, exist_ok=True)
    shutil.copytree(ROOT / "plugins" / "template", tmp_path / "plugins" / "my-plugin")   # a drop-in, found at start
    shots: list[dict] = []
    with server(tmp_path, claude=tmp_path / "absent-claude") as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        errors: list[str] = []
        try:
            video = OUT / "plugins-app-video"
            desk = browser.new_context(**_context_opts(url, 1440, 900, video / "desktop"))
            page = desk.new_page()
            _watch(page, errors, "desktop")
            page.goto("/#ORCH")
            btn = page.locator("#view-plugins")
            expect(btn).to_have_attribute("aria-label", "plugins")
            me = btn.bounding_box()
            assert abs(me["width"] - 36) < 0.5 and abs(me["height"] - 36) < 0.5, me      # a 36x36 .key
            assert "key" in btn.get_attribute("class").split()
            assert btn.evaluate("e=>getComputedStyle(e).borderTopWidth") == "0px"     # no box or line of its own
            assert page.locator("#view-plugins .bridge-dot").count() == 1
            btn.click()
            app = page.locator("#plugins-view")
            expect(app).to_be_visible()
            expect(btn).to_have_attribute("aria-pressed", "true")
            assert page.evaluate("document.body.dataset.mainView") == "plugins"
            expect(page.locator(".table-container")).to_be_hidden()
            assert app.locator('[role="tab"]').evaluate_all("els=>els.map(e=>e.dataset.cvTab)") == ["installed", "available", "health"]

            # installed: the drop-in, with its descriptor, configure form, disable and uninstall
            row = app.locator('.cv-row[data-plugin-id="my-plugin"]')
            expect(row).to_be_visible(timeout=15000)
            row.locator("[data-cvp-details]").click()
            expect(row.locator(".cv-dl")).to_contain_text("0.1.0")
            cfg = row.locator("[data-cvp-config]")
            for typed in ("hello", "0012", "false"):        # a string setting round-trips exactly: no number, no boolean
                cfg = app.locator('.cv-row[data-plugin-id="my-plugin"] [data-cvp-config]')
                cfg.locator('input[name="label"]').fill(typed)
                with page.expect_response(lambda r: r.url.endswith("/api/plugins/config") and r.ok):
                    cfg.locator('button[type="submit"]').click()
                expect(page.locator("#cvp-status")).to_contain_text("Saved settings")
                saved = json.loads(page.evaluate("fetch('/api/plugins?id=my-plugin').then(r=>r.text())"))
                assert saved["plugin"]["settings"]["label"] == typed, saved
                assert json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))["plugins"]["my-plugin"]["label"] == typed
                expect(app.locator('.cv-row[data-plugin-id="my-plugin"] input[name="label"]')).to_have_value(typed)
            capture(page, shots, "plugins-app-installed.png", "plugins installed")
            assert _overflow(page) == 0
            row.locator("[data-cvp-toggle]").click()
            expect(page.locator("#cvp-status")).to_contain_text("my-plugin enabled")
            expect(app.locator('.cv-row[data-plugin-id="my-plugin"] [data-cvp-toggle]')).to_have_text("disable")

            # health
            app.locator('[data-cv-tab="health"]').click()
            expect(app.locator(".cv-nums")).to_be_visible()
            capture(page, shots, "plugins-app-health.png", "plugins health")

            # available: a built-in that is off, next to the install form; enabling it moves it to installed
            app.locator('[data-cv-tab="available"]').click()
            expect(app.locator("#cvp-install-form")).to_be_visible()
            expect(app.locator('[data-cv-tab="available"]')).to_have_attribute("aria-selected", "true")
            off = app.locator(".cv-row[data-plugin-id]").first
            expect(off).to_be_visible()
            builtin = off.get_attribute("data-plugin-id")
            capture(page, shots, "plugins-app-available.png", "plugins available with the install form")
            assert _overflow(page) == 0
            with page.expect_response(lambda r: r.url.endswith("/api/plugins/toggle") and r.ok):
                off.locator("[data-cvp-toggle]").click()
            expect(page.locator("#cvp-status")).to_contain_text(f"{builtin} enabled")
            expect(app.locator(f'.cv-row[data-plugin-id="{builtin}"]')).to_have_count(0)
            app.locator('[data-cv-tab="installed"]').click()
            expect(app.locator(f'.cv-row[data-plugin-id="{builtin}"] [data-cvp-toggle]')).to_have_text("disable")
            capture(page, shots, "plugins-app-enabled-builtin.png", "plugins installed after enabling a built-in")

            # uninstall while the settings file cannot be read: the page says the settings remain, and a second
            # uninstall, once the file is readable again, finishes the cleanup
            settings_file = tmp_path / "settings.json"
            good = settings_file.read_text(encoding="utf-8")
            settings_file.write_text("{ not json", encoding="utf-8")
            app.locator('.cv-row[data-plugin-id="my-plugin"] [data-cvp-uninstall]').click()
            with page.expect_response(lambda r: r.url.endswith("/api/plugins/uninstall") and r.status == 500):
                app.locator('[data-cvp-uninstall][data-sure]').click()
            expect(app.locator(".canvas-err")).to_contain_text("settings could not be cleared")
            expect(app.locator(".canvas-err")).to_contain_text("uninstall it again to retry")
            expected = [e for e in errors if "status of 500" in e]            # the browser logs the refused uninstall
            assert len(expected) == 1, errors
            errors.remove(expected[0])
            assert not (tmp_path / "plugins" / "my-plugin").exists()
            capture(page, shots, "plugins-app-uninstall-retry.png", "plugins uninstall with settings left behind")
            settings_file.write_text(good, encoding="utf-8")
            app.locator('.cv-row[data-plugin-id="my-plugin"] [data-cvp-uninstall]').click()
            with page.expect_response(lambda r: r.url.endswith("/api/plugins/uninstall") and r.ok):
                app.locator('[data-cvp-uninstall][data-sure]').click()
            expect(app.locator('.cv-row[data-plugin-id="my-plugin"]')).to_have_count(0)
            assert "my-plugin" not in json.loads(settings_file.read_text(encoding="utf-8")).get("plugins", {})
            app.locator('[data-cv-tab="available"]').click()
            app.locator("#cvp-install-spec").fill(str(ROOT / "plugins" / "template"))
            with page.expect_response(lambda r: r.url.endswith("/api/plugins/install") and r.ok):
                app.locator("#cvp-install-btn").click()
            app.locator('[data-cv-tab="installed"]').click()
            expect(app.locator('.cv-row[data-plugin-id="my-plugin"]')).to_be_visible()
            capture(page, shots, "plugins-app-installed-again.png", "plugins installed again")
            assert _overflow(page) == 0

            # leaving and the shortcut
            btn.click()
            expect(app).to_be_hidden()
            page.keyboard.press("4")
            expect(app).to_be_visible()

            phone = browser.new_context(**_context_opts(url, 390, 844, video / "phone"), has_touch=True, is_mobile=True)
            mob = phone.new_page()
            _watch(mob, errors, "mobile")
            mob.goto("/#ORCH")
            mob.locator("#view-plugins").tap()
            expect(mob.locator("#plugins-view")).to_be_visible()
            expect(mob.locator('#plugins-view .cv-row[data-plugin-id="my-plugin"]')).to_be_visible(timeout=15000)
            capture(mob, shots, "plugins-app-mobile.png", "plugins mobile")
            assert _overflow(mob) == 0
            assert mob.locator("#view-plugins").evaluate("e=>e.classList.contains('key')")
            mob.locator('#plugins-view [data-cv-tab="available"]').tap()
            expect(mob.locator("#cvp-install-form")).to_be_visible()
            mob.locator("#cvp-install-form").evaluate("el => el.scrollIntoView({block: 'center', behavior: 'instant'})")
            capture(mob, shots, "plugins-app-available-mobile.png", "plugins available mobile with the install form")
            assert _overflow(mob) == 0
            size = mob.locator("#view-plugins").bounding_box()
            assert abs(size["width"] - 36) < 0.5 and abs(size["height"] - 36) < 0.5, size
            desk.close()
            phone.close()                  # closing a context writes its video
            if RECORD:
                assert list((video / "desktop").glob("*.webm")) and list((video / "phone").glob("*.webm"))
        finally:
            browser.close()
        assert errors == [], errors


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_plugins_cold_start(tmp_path, width, height, theme):
    """Observe actual module execution across discovery, first view and a second HTTP read."""
    plugin = tmp_path / "plugins" / "my-plugin"
    shutil.copytree(ROOT / "plugins" / "template", plugin)
    marker = tmp_path / "imports.txt"
    # Keep the template's future imports first. Append so repeated imports remain observable.
    with (plugin / "plugin.py").open("a", encoding="utf-8") as source:
        source.write(f'\nwith open({str(marker)!r}, "a", encoding="utf-8") as log:\n    log.write("I")\n')

    OUT.mkdir(parents=True, exist_ok=True)
    prefix = f"plugin-startup-{width}-{theme}"
    viewport = {"width": width, "height": height}
    phone = width == 390
    errors: list[str] = []
    shots: list[dict] = []
    with server(tmp_path, claude=tmp_path / "absent-claude") as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        context = browser.new_context(
            base_url=url, viewport=viewport, is_mobile=phone, has_touch=phone,
            record_video_dir=OUT / prefix if os.getenv("BOARD_RECORD_UAT") == "1" else None,
            record_video_size=viewport if os.getenv("BOARD_RECORD_UAT") == "1" else None,
        )
        try:
            page = context.new_page()
            _watch(page, errors, prefix)
            requests: list[str] = []
            page.on("request", lambda r: requests.append(r.method) if r.url == f"{url}/api/plugins" else None)
            page.goto(f"/?theme={theme}#ORCH")
            assert page.evaluate("document.documentElement.classList.contains('dark')") == (theme == "dark")
            button = page.locator("#view-plugins")
            expect(button).to_be_in_viewport(ratio=1)
            expect(page.locator("#plugins-view")).to_be_hidden()
            assert _overflow(page) == 0
            capture(page, shots, f"{prefix}-board.png", "cold board")
            # A tap can scroll the bridge out from under the fixed composer. Check before tapping.
            assert button.evaluate("""button => {
                const r = button.getBoundingClientRect();
                return button.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
            }"""), "the plugins button is covered at startup"
            assert requests == []
            assert not marker.exists(), "discovery imported the drop-in before opening plugins"

            with page.expect_response("**/api/plugins") as response:
                if phone:
                    button.tap()
                else:
                    button.click()
            assert response.value.ok
            item = next(p for p in response.value.json()["plugins"] if p["id"] == "my-plugin")
            assert item["loaded"] and item["status"]["ok"] and not item["enabled"]
            assert requests == ["GET"]
            assert marker.read_text(encoding="utf-8") == "I"
            row = page.locator('#plugins-view .cv-row[data-plugin-id="my-plugin"]')
            expect(row).to_be_visible()
            if not phone:
                page.mouse.move(0, 0)  # Keep the hover tooltip off the first plugin title.
            if phone:
                # The fixed composer can cover tabs that still intersect the viewport.
                page.locator("#plugins-view .canvas-tabs").evaluate(
                    "el => el.scrollIntoView({block: 'start', behavior: 'instant'})")
            expect(page.locator("#cvp-reload")).to_be_in_viewport(ratio=1)
            assert _overflow(page) == 0
            theme_contrast(page, '#plugins-view .canvas-tabs .tab[aria-selected="true"] .cv-id')
            capture(page, shots, f"{prefix}-installed.png", "plugins first use")
            row.scroll_into_view_if_needed()
            expect(row.locator(".cv-title strong")).to_be_in_viewport(ratio=1)
            expect(row.locator("[data-cvp-toggle]")).to_be_in_viewport(ratio=1)
            if phone:
                capture(page, shots, f"{prefix}-drop-in.png", "plugins scrolled to drop-in")

            again = page.request.get("/api/plugins?id=my-plugin")
            assert again.ok and again.json()["plugin"]["status"]["ok"]
            assert marker.read_text(encoding="utf-8") == "I"
        finally:
            context.close()
            browser.close()
        assert errors == []
