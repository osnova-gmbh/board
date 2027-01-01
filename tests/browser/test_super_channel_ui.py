"""Real-server Playwright check of the primary Super channel in the left rail, at 1440x900 and 390x844:
- ORCH's row carries the channel pill; switching it shows Super's calm header instead of ORCH's chatter
- orchestrator chatter (events, review rounds, routine inbox reports) stays behind the noise counter
- a critical orchestrator report shows as an alert; the left-rail composer writes to Super (POST /api/super/chat)
- the orchestrator drawer spawns a cloud orchestrator (POST /api/super/orchestrators/spawn)
- a thread row goes back to that thread's own conversation
- 0 console/page errors and 0px horizontal overflow
Screenshots go to BOARD_SUPER_SHOTS (a folder) when set, else to the e2e output folder.
"""
from __future__ import annotations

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

SHOTS = Path(os.environ.get("BOARD_SUPER_SHOTS") or OUT)
CHATTER = ("Events (board, 10:00): T42 rests", "Review round (board, 10:05): 3 reviews", "CI watch (board, 10:07): green")


def _stamp(secs: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(secs))


def _seed(data: Path) -> None:
    now = time.time()
    work = data / "work"
    work.mkdir(parents=True, exist_ok=True)
    messages = [
        {"id": f"m_orch_{i}", "thread": "ORCH", "state": "answered", "text": text, "by_orch": True,
         "orch_kind": kind, "at": _stamp(now - 600 + i), "answer": "noted", "summary": "noted"}
        for i, (text, kind) in enumerate(zip(CHATTER, ("events", "review-round", "ci-watch"), strict=True))
    ]
    SqliteBoardStore(data / "board.db").write_state({
        "threads": {
            "ORCH": {"id": "ORCH", "title": "orchestrator", "driver": "board", "engine": "claude", "run": "idle",
                     "status": "need", "cwd": str(work)},
            "T42": {"id": "T42", "uuid": "00000000-0000-4000-8000-000000000042", "kind": "work", "driver": "board",
                    "engine": "claude", "run": "idle", "status": "need", "title": "Ship the quiet Super channel",
                    "goal": "Verify the Super channel", "cwd": str(work), "updated": _stamp(now)},
        },
        "messages": messages,
        "permissions": [],
    })


def _api(page, method: str, path: str, body: dict | None = None) -> dict:
    return page.evaluate(
        """async ([method, path, body]) => {
            const r = await fetch(path, {method, headers: {'Content-Type': 'application/json'},
              body: body ? JSON.stringify(body) : undefined});
            return {status: r.status, body: await r.json()};
        }""",
        [method, path, body],
    )


def _no_overflow(page, width: int) -> None:
    dims = page.evaluate("({sw: document.documentElement.scrollWidth, iw: window.innerWidth})")
    assert dims["sw"] <= width, dims


def _walk(browser, url: str, width: int, height: int, errors: list[str]) -> None:
    tag = f"{width}x{height}"
    context = browser.new_context(base_url=url, viewport={"width": width, "height": height})
    page = context.new_page()
    page.add_init_script("localStorage.setItem('board.view', 'chat')")
    page.on("pageerror", lambda exc: errors.append(f"{tag} pageerror: {exc}"))
    page.on("console", lambda msg: errors.append(f"{tag} console: {msg.text}") if msg.type == "error" else None)

    page.goto("/#ORCH")
    pill = page.locator("#superchannel-pill")
    expect(pill).to_be_visible(timeout=20000)
    expect(pill).to_have_text("channel: orch")
    conv = page.locator("#conv")
    expect(conv).to_contain_text("Events (board, 10:00)")       # ORCH's own conversation, chatter and all

    # orchestrators report: two routine ones (noise) and one critical one (an alert for the user)
    for sev, text in (("info", "batch 2 of 4 green"), ("warning", "one slow review"), ("critical", f"deploy blocked {tag}")):
        res = _api(page, "POST", "/api/super/inbox", {"sender": "ORCH", "message": text, "severity": sev})
        assert res["status"] == 200, res

    with page.expect_response(lambda r: "/api/super/chat" in r.url and r.request.method == "GET" and r.ok):
        pill.click()
    expect(pill).to_have_text("channel: super")
    expect(pill).to_have_attribute("aria-pressed", "true")
    head = page.locator("#super-head")
    expect(head).to_be_visible()
    expect(head).to_contain_text("super · shadow")
    expect(page.locator("#super-need")).to_contain_text("real escalation")
    expect(page.locator("#super-noise")).to_contain_text("orchestrator updates tucked away")
    noise = int(page.locator("#super-noise").inner_text().split()[0])
    assert noise >= 2, noise
    for chatter in CHATTER:
        expect(conv).not_to_contain_text(chatter.split(":")[0])
    expect(page.locator(".super-alert").first).to_contain_text(f"deploy blocked {tag}")
    _no_overflow(page, width)
    page.screenshot(path=SHOTS / f"super-channel-{tag}.png", animations="disabled")

    # the left-rail composer writes to Super
    box = page.locator("#msg")
    expect(box).to_have_attribute("placeholder", "write to Super")
    box.fill("status")
    with page.expect_response(lambda r: r.url.endswith("/api/super/chat") and r.request.method == "POST" and r.ok):
        box.press("Enter")
    chat = page.locator("#super-chat")
    expect(chat.locator(".message.user").last).to_contain_text("status")
    expect(chat.locator(".message.super").last).to_contain_text("working")
    expect(box).to_have_value("")
    for chatter in CHATTER:
        expect(conv).not_to_contain_text(chatter.split(":")[0])

    # the drawer spawns a cloud orchestrator
    with page.expect_response(lambda r: "/api/orchestrators" in r.url and r.ok):
        page.locator("#orchdrawer-key").click()
    drawer = page.locator("#panel-orch-drawer")
    expect(drawer).to_be_visible()
    expect(drawer.locator("[data-spawn-orch]")).to_be_visible()
    drawer.locator("#orch-spawn-where").select_option("cloud")
    drawer.locator("#orch-spawn-summary").fill(f"cloud pool {tag}")
    with page.expect_response(lambda r: r.url.endswith("/api/super/orchestrators/spawn") and r.ok) as resp:
        drawer.locator("[data-spawn-orch]").click()
    made = resp.value.json()["orchestrators"][0]
    assert made["where"] == "cloud" and made["cloud"] is True, made
    row = drawer.locator(f'[data-orch-row="{made["orch_id"]}"]')
    expect(row).to_be_visible()
    expect(row).to_contain_text("cloud")
    expect(row).to_contain_text(f"cloud pool {tag}")
    _no_overflow(page, width)
    page.screenshot(path=SHOTS / f"super-channel-spawn-{tag}.png", animations="disabled")

    # a thread row goes back to that thread's own conversation
    if width >= 900:
        page.locator('.tab[data-f="all"]').click()
        page.locator('#rows tr[data-t="T42"]').click()
    else:
        page.goto("/#T42")
    expect(page.locator("#panel-thread")).to_have_text("T42", timeout=20000)
    expect(pill).to_be_hidden()
    expect(page.locator("#super-head")).to_have_count(0)
    assert page.locator("#msg").get_attribute("placeholder") != "write to Super"
    _no_overflow(page, width)
    context.close()


def test_super_channel_in_the_left_rail_desktop_and_mobile(tmp_path):
    SHOTS.mkdir(parents=True, exist_ok=True)
    _seed(tmp_path)
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        errors: list[str] = []
        try:
            _walk(browser, url, 1440, 900, errors)
            _walk(browser, url, 390, 844, errors)
        finally:
            browser.close()
        assert errors == [], errors
