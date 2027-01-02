"""Real-server Playwright check of the Super-anchored left panel, at 1440x900 and 390x844:
- the left panel always talks to Super: no channel pill, Super's calm header, a composer that writes to Super
- ORCH's conversation (its chatter included) opens in the right canvas, never in the left panel
- orchestrator chatter (events, review rounds, routine inbox reports) stays behind Super's noise counter
- a critical orchestrator report shows as an alert; the left composer writes to Super (POST /api/super/chat)
- the orchestrator drawer spawns a cloud orchestrator (POST /api/super/orchestrators/spawn)
- a thread opens as a second tab in the right canvas; the tabs switch and close, the left panel stays on Super
- screens mode shows the cards alone: no chat keys, no thread meta, no right canvas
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

    with page.expect_response(lambda r: "/api/super/chat" in r.url and r.request.method == "GET" and r.ok):
        page.goto("/#ORCH")
    expect(page.locator("#superchannel-pill")).to_have_count(0)
    head = page.locator("#super-head")
    expect(head).to_be_visible(timeout=20000)
    expect(head).to_contain_text("super · shadow")
    left = page.locator("#super-conv")
    box = page.locator("#super-msg")
    expect(box).to_have_attribute("placeholder", "write to Super")

    # ORCH's own conversation opens in the right canvas, chatter and all; the left panel never shows it
    rchat = page.locator("#rchat")
    expect(rchat).to_be_visible()
    expect(page.locator("#panel-thread")).to_have_text("ORCH")
    conv = page.locator("#conv")
    expect(conv).to_contain_text("Events (board, 10:00)")
    for chatter in CHATTER:
        expect(left).not_to_contain_text(chatter.split(":")[0])
    if width >= 900:
        panel = page.locator('.panel[data-anchor="supervisor"]').bounding_box()
        bridge = page.locator("#bridge").bounding_box()
        pane = rchat.bounding_box()
        assert panel["x"] < bridge["x"] < pane["x"], (panel, bridge, pane)
        assert abs(bridge["x"] + bridge["width"] - pane["x"]) <= 1, "the right canvas starts at the bridge"

    # orchestrators report: two routine ones (noise) and one critical one (an alert for the user)
    for sev, text in (("info", "batch 2 of 4 green"), ("warning", "one slow review"), ("critical", f"deploy blocked {tag}")):
        res = _api(page, "POST", "/api/super/inbox", {"sender": "ORCH", "message": text, "severity": sev})
        assert res["status"] == 200, res

    # the left composer writes to Super; its answer carries the fresh header, noise count and alerts
    box.fill("status")
    with page.expect_response(lambda r: r.url.endswith("/api/super/chat") and r.request.method == "POST" and r.ok):
        box.press("Enter")
    chat = page.locator("#super-chat")
    expect(chat.locator(".message.user").last).to_contain_text("status")
    expect(chat.locator(".message.super").last).to_contain_text("working")
    expect(box).to_have_value("")
    expect(page.locator("#super-need")).to_contain_text("real escalation")
    expect(page.locator("#super-noise")).to_contain_text("orchestrator updates tucked away")
    noise = int(page.locator("#super-noise").inner_text().split()[0])
    assert noise >= 2, noise
    for chatter in CHATTER:
        expect(left).not_to_contain_text(chatter.split(":")[0])
    expect(page.locator(".super-alert").first).to_contain_text(f"deploy blocked {tag}")
    assert page.locator("#msg").get_attribute("placeholder") != "write to Super"   # the right canvas writes to ORCH
    _no_overflow(page, width)
    page.screenshot(path=SHOTS / f"super-channel-{tag}.png", animations="disabled")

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
    page.locator("#orchdrawer-key").click()
    expect(drawer).to_be_hidden()

    # a thread opens as a second tab in the right canvas; the left panel stays on Super
    if width >= 900:
        page.locator('.tab[data-f="all"]').click()
        page.locator('#rows tr[data-t="T42"]').click()
    else:
        page.evaluate("location.hash = '#T42'")
    expect(page.locator("#panel-thread")).to_have_text("T42", timeout=20000)
    tabs = page.locator("#rchat-tabs [data-rchat-tab]")
    expect(tabs).to_have_count(2)
    expect(page.locator('#rchat-tabs [data-rchat-tab="T42"]')).to_have_attribute("aria-selected", "true")
    # WCAG 2.5.8: every tab and its close key is at least 24x24 CSS px, the close key most of all (it sits next to the tab)
    for key in page.locator("#rchat-tabs button").all():
        box_ = key.bounding_box()
        assert box_ and box_["width"] >= 24 and box_["height"] >= 24, (key.get_attribute("aria-label") or key.inner_text(), box_)
    expect(head).to_be_visible()
    expect(box).to_have_attribute("placeholder", "write to Super")
    assert page.locator("#msg").get_attribute("placeholder") != "write to Super"
    _no_overflow(page, width)
    page.screenshot(path=SHOTS / f"super-channel-tabs-{tag}.png", animations="disabled")
    page.locator('#rchat-tabs [data-rchat-tab="ORCH"]').click()
    expect(page.locator("#panel-thread")).to_have_text("ORCH")
    expect(head).to_be_visible()
    page.locator('#rchat-tabs [data-rchat-close="T42"]').click()
    expect(tabs).to_have_count(1)
    page.locator("#rchat-close").click()
    expect(rchat).to_be_hidden()
    expect(head).to_be_visible()
    _no_overflow(page, width)

    # screens: only the cards and the essential navigation
    page.locator("#panel-view").click()
    expect(page.locator("#scr-feed")).to_be_visible()
    for gone in ("#cleankey", "#compactkey", "#runkey", "#panel-meta", "#rchat", "#super-pane", "#superchannel-pill"):
        expect(page.locator(gone)).to_be_hidden()
    expect(page.locator("#bridge")).to_be_visible()
    _no_overflow(page, width)
    page.screenshot(path=SHOTS / f"super-channel-screens-{tag}.png", animations="disabled")
    page.locator("#panel-view").click()
    expect(page.locator("#super-pane")).to_be_visible()
    with page.expect_response("**/api/super/full-screen") as saved:
        page.locator("#full-super").click()
    assert saved.value.ok
    expect(page.locator("#full-super")).to_have_attribute("aria-pressed", "true")
    _no_overflow(page, width)
    page.screenshot(path=SHOTS / f"full-{width}.png", animations="disabled")
    page.evaluate("localStorage.removeItem('board.fullSuper')")
    page.reload()
    expect(page.locator("#full-super")).to_have_attribute("aria-pressed", "true")
    with page.expect_response("**/api/super/full-screen") as restored:
        page.keyboard.press("Alt+Shift+f")
    assert restored.value.ok
    expect(page.locator("#full-super")).to_have_attribute("aria-pressed", "false")
    # Full-Screen from the screens view: Super's box is hidden there, so the keyboard lands on the visible text box,
    # never on <body>; leaving Full-Screen keeps the board's screens
    expect(page.locator("#super-msg")).to_be_focused()
    page.locator("#panel-view").click()
    expect(page.locator("#super-pane")).to_be_hidden()
    with page.expect_response("**/api/super/full-screen") as entered:
        page.keyboard.press("Alt+Shift+f")
    assert entered.value.ok
    expect(page.locator("#full-super")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#msg")).to_be_focused()
    expect(page.locator("#msg")).to_be_visible()
    _no_overflow(page, width)
    page.screenshot(path=SHOTS / f"full-screens-{width}.png", animations="disabled")
    with page.expect_response("**/api/super/full-screen") as left_full:
        page.keyboard.press("Alt+Shift+f")
    assert left_full.value.ok
    expect(page.locator("#full-super")).to_have_attribute("aria-pressed", "false")
    expect(page.locator("#scr-feed")).to_be_visible()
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
