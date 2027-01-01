"""Low-resolution full-app Playwright walkthrough for nightly UAT and Gemini video critique.

Covers the four core Board surfaces in one continuous WebM recording (640x360):
1. Main tabs (`needs you`, `working`, `waiting`, `done`, `all`, and `stats`).
2. Settings canvas app across all five tabs (`general`, `engines`, `federation`, `plugins`, `appearance`).
3. Screens card view (`#panel-view` toggle + card navigation).
4. Live thread messaging (`#msg` + `#orb` against the real HTTP server and stand-in agent).
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "tests" / "browser"))
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))

from scale_state_500 import build
from test_ui_e2e import OUT, _merge_manifest_media, _update_manifest, check_log, checkout_revision, server

WALKTHROUGH_VIEWPORT = {"width": 1280, "height": 720}
WALKTHROUGH_VIDEO_SIZE = {"width": 640, "height": 360}
WEBM_MAGIC = b"\x1a\x45\xdf\xa3"


def _pause(page: Any, record: bool, ms: int = 250) -> None:
    if record:
        page.wait_for_timeout(ms)


def _snap(page: Any, out_dir: Path, screenshots: list[dict[str, Any]], record: bool, name: str, view: str) -> None:
    if not record:
        return
    path = out_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=path)
    screenshots.append({
        "path": path.relative_to(OUT.resolve()).as_posix(),
        "view": view,
        "viewport": page.viewport_size,
    })


def test_nightly_low_res_full_app_walkthrough(tmp_path: Path) -> None:
    """Walk main tabs, Settings, Screens, and live messaging, recording a 640x360 WebM walkthrough."""
    build(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    state_path = tmp_path / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["threads"]["T505"].update(cwd=str(work), engine="claude", status="working", run="idle", complete=False, needs="")
    state["threads"]["T514"]["waitFor"] = {
        "text": "it is 01 Jan 2099, 00:00",
        "conds": [{"at": "2099-01-01T00:00:00Z"}],
        "set": state["threads"]["T514"]["updated"],
    }
    state_path.write_text(json.dumps(state), encoding="utf-8")

    record = os.getenv("BOARD_RECORD_WALKTHROUGH") == "1" or os.getenv("BOARD_RECORD_UAT") == "1"
    walkthrough_dir = OUT.resolve() / "walkthrough"
    raw_video_dir = tmp_path / "walkthrough-raw"
    if record:
        walkthrough_dir.mkdir(parents=True, exist_ok=True)
        raw_video_dir.mkdir(parents=True, exist_ok=True)

    from continuity.stand_in import make_claude

    ctl = tmp_path / "provider.json"
    ctl.write_text(json.dumps({"dir": str(tmp_path / "provider")}), encoding="utf-8")

    errors: list[Any] = []
    screenshots: list[dict[str, Any]] = []
    sections_visited: list[str] = []

    with server(
        tmp_path,
        claude=make_claude(tmp_path / "bin"),
        overrides={"FAKE_CLAUDE_CTL": str(ctl)},
    ) as (url, log), sync_playwright() as pw:
        env = os.environ.copy()
        if sys.platform == "linux":
            env.setdefault("FONTCONFIG_FILE", str(Path(__file__).with_name("fonts.conf")))
        browser = pw.chromium.launch(env=env, executable_path=os.getenv("BOARD_CHROMIUM"))
        ctx_kwargs: dict[str, Any] = {
            "base_url": url,
            "viewport": WALKTHROUGH_VIEWPORT,
        }
        if record:
            ctx_kwargs["record_video_dir"] = str(raw_video_dir)
            ctx_kwargs["record_video_size"] = WALKTHROUGH_VIDEO_SIZE
        ctx = browser.new_context(**ctx_kwargs)
        page = ctx.new_page()
        page.set_default_timeout(8000)
        page.on("pageerror", lambda exc: errors.append(f"pageerror: {exc}"))
        page.on("console", lambda msg: errors.append(f"console: {msg.text}") if msg.type == "error" else None)
        page.on("response", lambda r: errors.append(f"http {r.status}: {r.url}") if r.status >= 400 else None)

        video_obj = page.video
        raw_video_path: Path | None = None
        try:
            response = page.goto("/", wait_until="domcontentloaded")
            assert response is not None and response.status == 200
            page.locator("#rows tr[data-t]").first.wait_for()
            _pause(page, record, 300)

            # 1. Main tabs (+ stats view toggle)
            for tab_key in ("need", "working", "waiting", "done", "all"):
                tab = page.locator(f'.tabs button[data-f="{tab_key}"]')
                tab.click()
                expect(tab).to_have_attribute("aria-selected", "true")
                _pause(page, record, 220)
            _snap(page, walkthrough_dir, screenshots, record, "01_main_tabs.png", "walkthrough-main-tabs")

            dash_btn = page.locator("#dash-open")
            dash_btn.click()
            expect(dash_btn).to_have_attribute("aria-pressed", "true")
            expect(page.locator("#dash")).to_be_visible()
            _pause(page, record, 250)
            page.locator("#view-threads").click()   # the hairline bridge: threads leaves the stats
            expect(dash_btn).to_have_attribute("aria-pressed", "false")
            expect(page.locator("#dash")).to_be_hidden()
            page.locator('.tabs button[data-f="need"]').click()
            expect(page.locator('.tabs button[data-f="need"]')).to_have_attribute("aria-selected", "true")
            sections_visited.append("main_tabs")

            # 2. Settings canvas app across all five tabs
            page.locator("#menu-btn").click()
            dialog = page.locator("#who")
            expect(dialog).to_be_visible()
            for tab_id, panel_id in (
                ("tab-general", "settings-general"),
                ("tab-engines", "settings-engines"),
                ("tab-federation", "settings-federation"),
                ("tab-plugins", "settings-plugins"),
                ("tab-appearance", "settings-appearance"),
            ):
                page.locator(f"#{tab_id}").click()
                expect(page.locator(f"#{tab_id}")).to_have_attribute("aria-selected", "true")
                expect(page.locator(f"#{panel_id}")).to_be_visible()
                _pause(page, record, 220)
            _snap(page, walkthrough_dir, screenshots, record, "02_settings.png", "walkthrough-settings")
            page.locator("#menu-btn").click()
            expect(dialog).to_be_hidden()
            sections_visited.append("settings")

            # 3. Screens card view
            toggle = page.locator("#panel-view")
            if toggle.get_attribute("data-view") == "screens":
                toggle.click()
            expect(toggle).to_have_attribute("data-view", "chat")
            expect(page.locator("#screens")).to_be_visible()
            feed = page.locator("#scr-feed")
            expect(feed.locator(".scr").first).to_be_visible()
            _pause(page, record, 250)
            if feed.locator(".scr").count() > 1:
                feed.press("ArrowRight")
                _pause(page, record, 220)
            _snap(page, walkthrough_dir, screenshots, record, "03_screens.png", "walkthrough-screens")
            toggle.click()
            expect(toggle).to_have_attribute("data-view", "screens")
            expect(page.locator("#screens")).to_be_hidden()
            sections_visited.append("screens")

            # 4. Live messaging in conversation panel
            page.locator('.tabs button[data-f="all"]').click()
            expect(page.locator('.tabs button[data-f="all"]')).to_have_attribute("aria-selected", "true")
            row_t505 = page.locator('#rows tr[data-t="T505"] .row-name')
            row_t505.click()
            expect(page.locator("#panel-thread")).to_contain_text("T505")
            composer = page.locator("#msg")
            expect(composer).to_be_enabled()
            ping = "Nightly walkthrough check: confirm messaging and layout."
            composer.fill(ping)
            _pause(page, record, 200)
            with page.expect_response("**/api/send") as send_resp:
                page.locator("#orb").click()
            assert send_resp.value.status == 200
            sent_msg = send_resp.value.json()["message"]
            assert sent_msg["thread"] == "T505"
            # Replying to a Needs You thread may return chat focus to ORCH; re-open T505 to show the live reply.
            row_t505.click()
            expect(page.locator("#panel-thread")).to_contain_text("T505")
            conv = page.locator("#conv")
            expect(conv).to_contain_text(ping, timeout=10000)
            expect(page.locator(f'#conv .who [data-copy="{sent_msg["id"]}"][data-kind="a"]')).to_be_attached(timeout=12000)
            _pause(page, record, 350)
            _snap(page, walkthrough_dir, screenshots, record, "04_messaging.png", "walkthrough-messaging")
            sections_visited.append("messaging")

            assert not errors, f"Browser errors during walkthrough: {errors}"
            check_log(log)
        finally:
            ctx.close()
            if record and video_obj is not None:
                raw_video_path = Path(video_obj.path()).resolve()
        browser.close()

    assert sections_visited == ["main_tabs", "settings", "screens", "messaging"]

    if record:
        assert raw_video_path is not None, "Playwright video recording was not created"
        assert raw_video_path.is_file() and raw_video_path.stat().st_size > 0
        final_video = walkthrough_dir / "full-app-walkthrough.webm"
        shutil.copy2(raw_video_path, final_video)
        header = final_video.read_bytes()[:4]
        assert header == WEBM_MAGIC, f"Expected WebM EBML header, got {header!r}"

        rel_video = final_video.relative_to(OUT.resolve()).as_posix()
        meta = {
            "video": rel_video,
            "viewport": WALKTHROUGH_VIEWPORT,
            "videoSize": WALKTHROUGH_VIDEO_SIZE,
            "bytes": final_video.stat().st_size,
            "sections": sections_visited,
            "screenshots": screenshots,
        }
        (walkthrough_dir / "walkthrough.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

        def _update(manifest: dict[str, Any]) -> None:
            manifest.setdefault("revision", checkout_revision())
            manifest["walkthrough"] = {
                "video": rel_video,
                "videoSize": WALKTHROUGH_VIDEO_SIZE,
                "sections": sections_visited,
            }
            _merge_manifest_media(manifest, screenshots=screenshots, videos=[rel_video])

        _update_manifest(_update)
