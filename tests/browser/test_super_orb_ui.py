"""Real-server Playwright playtest of the Super ORB (the send/stop button of the Super composer) in full-screen
Super mode, at 1440x900 and 390x844, with a .webm video and screenshots for a vision critique:
- full-screen Super comes back from the board's saved preference, with the composer and ORB in view
- an empty ORB click sends nothing
- a click sends the box: the ORB turns to stop while Super answers, then shows the sent check and back to send
- while a message is still on its way, a second one queues; a click on the stop ORB stops waiting, clears the queue
  (the queued message never reaches the board) and gives the ORB back as send
- after a stop the next message goes out normally and is answered
- 0 page errors and 0px horizontal overflow
Output goes to BOARD_SUPER_ORB_OUT (a folder) when set, else to the e2e output folder.
"""
from __future__ import annotations

import contextlib
import os
import re
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))

from board.db import SqliteBoardStore
from test_ui_e2e import OUT, server

ORB_OUT = Path(os.environ.get("BOARD_SUPER_ORB_OUT") or OUT / "super-orb")


def _seed(data: Path) -> None:
    work = data / "work"
    work.mkdir(parents=True, exist_ok=True)
    SqliteBoardStore(data / "board.db").write_state({
        "threads": {"ORCH": {"id": "ORCH", "title": "orchestrator", "driver": "board", "engine": "claude",
                             "run": "idle", "status": "need", "cwd": str(work)}},
        "messages": [],
        "permissions": [],
    })


def _user_texts(page) -> list[str]:
    body = page.evaluate("fetch('/api/super/chat?limit=200').then(r => r.json())")
    return [m["text"] for m in body["messages"] if m["role"] == "user"]


def _is_chat_post(r) -> bool:
    return r.url.endswith("/api/super/chat") and r.request.method == "POST"


def _play(browser, url: str, width: int, height: int) -> dict:
    tag = f"{width}x{height}"
    shots = ORB_OUT / "shots"
    video_dir = ORB_OUT / "video" / tag
    context = browser.new_context(base_url=url, viewport={"width": width, "height": height},
                                  record_video_dir=str(video_dir), record_video_size={"width": width, "height": height})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(f"pageerror: {exc}"))
    posts: list[str] = []
    page.on("request", lambda r: posts.append(r.post_data or "")
            if r.url.endswith("/api/super/chat") and r.method == "POST" else None)
    try:
        page.add_init_script("localStorage.setItem('board.view', 'chat')")
        with page.expect_response(lambda r: "/api/super/chat" in r.url and r.request.method == "GET" and r.ok):
            page.goto("/")
        orb, box = page.locator("#super-orb"), page.locator("#super-msg")
        full = page.locator("#full-super")
        if full.get_attribute("aria-pressed") != "true":          # the first viewport turns it on, the next inherits it
            with page.expect_response(lambda r: r.url.endswith("/api/super/full-screen") and r.ok):
                full.click()
        expect(full).to_have_attribute("aria-pressed", "true", timeout=20000)
        expect(page.locator("body")).to_have_class(re.compile(r"\bfull-super\b"))
        expect(orb).to_be_visible()
        expect(orb).to_be_enabled()
        expect(box).to_have_attribute("placeholder", "write to Super")
        page.screenshot(path=shots / f"orb-{tag}-1-open.png", animations="disabled")

        # an empty click sends nothing
        orb.click()
        page.wait_for_timeout(300)
        assert posts == [], posts

        # a click sends the box and Super answers: stop while in flight, then the sent check, then send again
        box.fill("status")
        with page.expect_response(lambda r: _is_chat_post(r) and r.ok):
            orb.click()
        expect(page.locator("#super-chat .message.super").last).to_contain_text("working")
        expect(box).to_have_value("")
        expect(orb).to_have_attribute("data-mode", "play")
        expect(orb).to_have_attribute("aria-label", "Send to Super")
        expect(orb).to_have_attribute("data-state", "idle", timeout=5000)

        # hold the next message on its way to the board: the ORB is a stop button until Super answers
        held = []
        page.route("**/api/super/chat", lambda route: held.append(route) if route.request.method == "POST"
                   else route.continue_())
        delivery = page.locator("#super-delivery")
        box.fill("status held")
        orb.click()
        expect(orb).to_have_attribute("data-mode", "stop")
        expect(orb).to_have_attribute("data-state", "sending")
        assert (orb.get_attribute("aria-label") or "").startswith("Stop waiting"), orb.get_attribute("aria-label")
        expect(delivery).to_be_in_viewport()
        expect(delivery).to_have_text("Sending\nstatus held")
        page.screenshot(path=shots / f"orb-{tag}-sending.png", animations="disabled")
        box.fill("status queued")
        box.press("Enter")
        expect(box).to_have_value("")
        expect(delivery).to_have_text("Sending · 1 queued\nstatus held\nQueued: status queued")
        expect(delivery).to_be_in_viewport()
        expect(page.locator("#p-sub")).not_to_contain_text("queued")
        page.screenshot(path=shots / f"orb-{tag}-2-stop.png", animations="disabled")
        assert len(held) == 1, "the queued message waits its turn behind the one in flight"

        # stop: the wait ends, the queue is cleared, the ORB is a send button again
        orb.click()
        expect(orb).to_have_attribute("data-mode", "play")
        expect(orb).to_have_attribute("aria-label", "Send to Super")
        expect(orb).to_have_attribute("data-state", "idle")
        expect(delivery).to_have_text("Stopped waiting. Super may still finish. Queue cleared.\nstatus held")
        expect(delivery).to_be_in_viewport()
        expect(page.locator("#p-sub")).not_to_contain_text("Stopped waiting")
        page.screenshot(path=shots / f"orb-{tag}-3-stopped.png", animations="disabled")
        page.unroute("**/api/super/chat")
        for route in held:
            with contextlib.suppress(Exception):   # the page already gave this request up
                route.abort()
        page.wait_for_timeout(400)
        texts = _user_texts(page)
        assert "status queued" not in texts, texts
        assert "status held" not in texts, texts
        assert sum("status queued" in p for p in posts) == 0, posts

        # after a stop the next message goes out and is answered as usual
        box.fill("round")
        with page.expect_response(lambda r: _is_chat_post(r) and r.ok):
            orb.click()
        expect(page.locator("#super-chat .message.user").last).to_contain_text("round")
        expect(page.locator("#super-chat .message.super").last).to_contain_text("Round:")
        expect(orb).to_have_attribute("data-mode", "play")
        assert _user_texts(page)[-2:] == ["status", "round"]
        expect(delivery).to_have_text("Super answered.")
        expect(page.locator("#p-sub")).not_to_contain_text("Super answered.")
        dims = page.evaluate("({sw: document.documentElement.scrollWidth, iw: window.innerWidth})")
        page.screenshot(path=shots / f"orb-{tag}-4-after.png", animations="disabled")
        expect(delivery).to_be_hidden()
        page.screenshot(path=shots / f"orb-{tag}-recovered.png", animations="disabled")
        # Release two actual POSTs in order. The second becomes the only pending turn.
        held.clear()
        page.route("**/api/super/chat", lambda route: held.append(route) if route.request.method == "POST"
                   else route.continue_())
        box.fill("status")
        orb.click()
        box.fill("round")
        box.press("Enter")
        expect(delivery).to_contain_text("1 queued")
        held[0].continue_()
        expect(delivery).to_have_text("Sending\nround")
        expect(orb).to_have_attribute("data-mode", "stop")
        held[1].continue_()
        expect(delivery).to_have_text("Super answered.")
        expect(delivery).to_be_hidden()
        assert _user_texts(page)[-2:] == ["status", "round"]
    finally:
        video = page.video
        context.close()
    path = Path(video.path()) if video else None
    return {"tag": tag, "errors": errors, "overflow": max(0, dims["sw"] - dims["iw"]), "video": path}


def test_super_orb_sends_stops_and_recovers_in_full_screen(tmp_path):
    (ORB_OUT / "shots").mkdir(parents=True, exist_ok=True)
    _seed(tmp_path)
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        try:
            runs = [_play(browser, url, 1440, 900), _play(browser, url, 390, 844)]
        finally:
            browser.close()
    for run in runs:
        assert run["errors"] == [], run
        assert run["overflow"] == 0, run
        assert run["video"] and run["video"].is_file() and run["video"].stat().st_size > 1000, run
        for step in ("1-open", "2-stop", "3-stopped", "4-after"):
            shot = ORB_OUT / "shots" / f"orb-{run['tag']}-{step}.png"
            assert shot.is_file() and shot.stat().st_size > 0, shot
