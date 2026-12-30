"""Tests for Option C Detachable Floating Orchestrator Window (Docked <-> Floating <-> Pop-Out)."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from http.client import HTTPConnection, HTTPException
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))


@contextmanager
def live_board_server(data: Path):
    """Start a real isolated Board server process on an ephemeral localhost port."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert port != 7820

    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    from provider_environment import isolate_provider_discovery
    isolate_provider_discovery(env, data)
    env.update(
        BOARD_PORT=str(port),
        BOARD_DATA=str(data),
        BOARD_SETTINGS=str(data / "settings.json"),
        BOARD_AUTHORITY=str(data / "authority.md"),
        BOARD_SELF_UPDATE="0",
        BOARD_CLEANUP="0",
        BOARD_NO_BROWSER="1",
        BOARD_PAGE_FROM_DISK="1",
        BOARD_POLICY=str(data / "policy.json"),
    )
    (data / "settings.json").write_text(
        json.dumps({"ci_watch": False, "settle_routine": False}), encoding="utf-8"
    )
    (data / "policy.json").write_text(json.dumps({"preset": "strict"}), encoding="utf-8")

    # Seed realistic ORCH + work threads so UI tests exercise real state.
    from board.db import SqliteBoardStore
    SqliteBoardStore(data / "board.db").write_state(
        {
            "threads": {
                "ORCH": {
                    "id": "ORCH",
                    "title": "orchestrator",
                    "driver": "board",
                    "engine": "claude",
                    "status": "need",
                    "run": "idle",
                    "updated": "2026-12-30T10:00:00Z",
                    "now": "watching 2 threads",
                },
                "T42": {
                    "id": "T42",
                    "title": "refactor queue backoff retries",
                    "goal": "stabilize queue sweep backoff",
                    "driver": "board",
                    "engine": "claude",
                    "status": "need",
                    "complete": True,
                    "run": "idle",
                    "updated": "2026-12-30T09:58:00Z",
                    "now": "all 42 tests green",
                    "needs": "accept or request changes",
                },
                "T51": {
                    "id": "T51",
                    "title": "quota reset horizon table polish",
                    "goal": "clarify quota reset table",
                    "driver": "board",
                    "engine": "codex",
                    "status": "working",
                    "run": "idle",
                    "updated": "2026-12-30T09:50:00Z",
                    "now": "running targeted tests",
                },
            },
            "messages": [
                {
                    "id": "m-orch-1",
                    "thread": "ORCH",
                    "principal": "user",
                    "text": "Status check on active threads?",
                    "at": "2026-12-30T09:59:00Z",
                    "state": "answered",
                    "answeredAt": "2026-12-30T09:59:30Z",
                    "answer": "T42 passed all checks and is ready to accept. T51 is running targeted tests.",
                }
            ],
            "permissions": [],
        }
    )

    log = data / f"stderr-{port}.log"
    with log.open("wb") as err, subprocess.Popen(
        [sys.executable, "-I", "server.py"], cwd=ROOT, env=env, stderr=err
    ) as proc:
        try:
            deadline = time.monotonic() + 45
            while proc.poll() is None and time.monotonic() < deadline:
                try:
                    with closing(HTTPConnection("127.0.0.1", port, timeout=1)) as conn:
                        conn.request("GET", "/api/health")
                        resp = conn.getresponse()
                        body = resp.read()
                        if resp.status == 200 and json.loads(body).get("ok"):
                            break
                except (OSError, HTTPException, ValueError):
                    pass
                time.sleep(0.15)
            else:
                raise AssertionError(f"Board server failed to start:\n{log.read_text('utf-8', 'replace')}")
            yield f"http://127.0.0.1:{port}", port
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def test_design_artifacts_present():
    design_dir = ROOT / "docs" / "design" / "floating-orchestrator"
    for name in ("option-a.svg", "option-b.svg", "option-c.svg", "comparison.svg", "prototype.html", "README.md"):
        p = design_dir / name
        assert p.is_file(), f"missing design artifact: {p}"
        assert p.stat().st_size > 300


def test_first_visit_cookie_handoff_preserves_floating_orch_query(tmp_path):
    with live_board_server(tmp_path) as (_url, port):
        with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
            conn.request("GET", "/?floating_orch=1&theme=dark&evil=ignored")
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 303
            loc = resp.getheader("Location")
            assert loc == "/?theme=dark&floating_orch=1"
            cookie = (resp.getheader("Set-Cookie") or "").split(";", 1)[0]
            assert cookie.startswith("board_session") and "=" in cookie

        with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
            conn.request("GET", "/?floating_orch=1", headers={"Cookie": cookie})
            resp = conn.getresponse()
            body = resp.read().decode("utf-8")
            assert resp.status == 200
            assert "floating-orch-popout" in body
            assert "orch-win-controls" in body


def test_floating_orchestrator_desktop_and_phone_e2e(tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    with live_board_server(tmp_path) as (base_url, _port):
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch()
            try:
                # --- Desktop 1440x900 ---
                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                page = ctx.new_page()
                errors = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.goto(base_url, wait_until="domcontentloaded")
                page.wait_for_selector('#orch-win-controls [data-orch-mode="floating"]', timeout=10000)

                # Starts docked
                assert not page.evaluate("document.body.classList.contains('orch-floating')")
                ws_docked = page.locator("main.workspace").bounding_box()["width"]
                assert ws_docked < 1150

                # Detach to Floating mode
                page.click('#orch-win-controls [data-orch-mode="floating"]')
                page.wait_for_selector("body.orch-floating")
                ws_floating = page.locator("main.workspace").bounding_box()["width"]
                assert ws_floating > ws_docked + 200, (ws_docked, ws_floating)

                panel = page.locator("#panel")
                box0 = panel.bounding_box()
                assert box0 is not None
                assert 0 <= box0["x"] <= 1440 - box0["width"] + 2
                assert 0 <= box0["y"] <= 900 - box0["height"] + 2

                # Drag header to move panel
                brand_box = page.locator("#panel-brand strong").bounding_box()
                cx = brand_box["x"] + brand_box["width"] / 2
                cy = brand_box["y"] + brand_box["height"] / 2
                page.mouse.move(cx, cy)
                page.mouse.down()
                page.mouse.move(cx - 220, cy + 80, steps=6)
                page.mouse.up()
                box_dragged = panel.bounding_box()
                assert abs((box_dragged["x"] - box0["x"]) + 220) < 35, (box0, box_dragged)
                assert abs((box_dragged["y"] - box0["y"]) - 80) < 35, (box0, box_dragged)

                # Resize via corner handle
                grip_box = page.locator("#orch-resize-handle").bounding_box()
                gx = grip_box["x"] + grip_box["width"] / 2
                gy = grip_box["y"] + grip_box["height"] / 2
                page.mouse.move(gx, gy)
                page.mouse.down()
                page.mouse.move(gx + 80, gy + 50, steps=6)
                page.mouse.up()
                box_resized = panel.bounding_box()
                assert box_resized["width"] >= box_dragged["width"] + 50
                assert box_resized["height"] >= box_dragged["height"] + 30

                # Verify persisted geometry survives reload
                saved = page.evaluate("JSON.parse(localStorage.getItem('board.floatingOrch') || '{}')")
                assert saved["mode"] == "floating"
                assert saved["minimized"] is False
                assert abs(saved["w"] - round(box_resized["width"])) <= 4

                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector("body.orch-floating")
                box_reloaded = page.locator("#panel").bounding_box()
                assert abs(box_reloaded["x"] - box_resized["x"]) <= 4
                assert abs(box_reloaded["y"] - box_resized["y"]) <= 4
                assert abs(box_reloaded["width"] - box_resized["width"]) <= 4

                # Minimize -> Pill -> Expand
                page.click('#orch-win-controls [data-orch-min="1"]')
                page.wait_for_selector("body.orch-minimized")
                assert page.locator("#orch-min-pill").is_visible()
                assert not page.locator("#panel").is_visible()
                page.click("#orch-min-expand")
                page.wait_for_selector("#panel", state="visible")
                assert not page.locator("#orch-min-pill").is_visible()

                # Pop-out window (/?floating_orch=1) + BroadcastChannel dock-back sync
                with page.expect_popup() as pop_info:
                    page.click('#orch-win-controls [data-orch-mode="popout"]')
                popup = pop_info.value
                popup.wait_for_load_state("domcontentloaded")
                assert "floating_orch=1" in popup.url
                assert popup.evaluate("document.documentElement.classList.contains('floating-orch-popout')")
                assert not popup.locator("main.workspace").is_visible()
                popup.wait_for_selector('#orch-win-controls [data-orch-mode="docked"]')
                assert page.evaluate("document.body.classList.contains('orch-popped-out')")
                assert page.locator("#orch-popout-banner").is_visible()

                # Dock back from pop-out via BroadcastChannel
                popup.click('#orch-win-controls [data-orch-mode="docked"]')
                page.wait_for_function("!document.body.classList.contains('orch-popped-out')", timeout=5000)
                assert not page.evaluate("document.body.classList.contains('orch-floating')")
                assert page.locator("#panel").is_visible()

                # Graceful fallback when browser blocks popups
                page.evaluate("window.open = () => null")
                page.click('#orch-win-controls [data-orch-mode="popout"]')
                page.wait_for_selector("body.orch-floating")
                assert "blocked" in (page.locator("#p-sub").text_content() or "").lower()

                # Alt+O shortcut toggles floating -> docked -> floating
                page.keyboard.press("Alt+o")
                page.wait_for_function("!document.body.classList.contains('orch-floating')")
                page.keyboard.press("Alt+o")
                page.wait_for_selector("body.orch-floating")
                page.keyboard.press("Alt+o")
                page.wait_for_function("!document.body.classList.contains('orch-floating')")

                assert not errors, f"desktop JS errors: {errors}"
                ctx.close()

                # --- Phone 390x844 ---
                pctx = browser.new_context(viewport={"width": 390, "height": 844})
                ppage = pctx.new_page()
                perrors = []
                ppage.on("pageerror", lambda exc: perrors.append(str(exc)))
                ppage.goto(base_url, wait_until="domcontentloaded")
                ppage.wait_for_selector('#orch-win-controls [data-orch-mode="floating"]', timeout=10000)

                # Zero horizontal overflow when docked
                assert ppage.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                # Pop-out button hidden on phone
                assert not ppage.locator('#orch-win-controls [data-orch-mode="popout"]').is_visible()

                # Float on phone -> bottom sheet within 390px
                ppage.click('#orch-win-controls [data-orch-mode="floating"]')
                ppage.wait_for_selector("body.orch-floating")
                pbox = ppage.locator("#panel").bounding_box()
                assert pbox is not None
                assert pbox["x"] >= 0 and pbox["x"] + pbox["width"] <= 391
                assert pbox["y"] >= 200 and pbox["y"] + pbox["height"] <= 845
                assert ppage.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

                # Minimize pill fits inside 390px
                ppage.click('#orch-win-controls [data-orch-min="1"]')
                ppage.wait_for_selector("body.orch-minimized")
                pill_box = ppage.locator("#orch-min-pill").bounding_box()
                assert pill_box is not None and pill_box["x"] >= 0 and pill_box["x"] + pill_box["width"] <= 391

                # Dock back
                ppage.click("#orch-min-dock")
                ppage.wait_for_function("!document.body.classList.contains('orch-floating')")
                assert not perrors, f"phone JS errors: {perrors}"
                pctx.close()
            finally:
                browser.close()
