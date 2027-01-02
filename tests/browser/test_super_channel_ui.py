"""Super end to end: a real board (server.py, real board.db) with a stand-in Claude CLI, driven by Playwright at
1440x900 and 390x844, video recorded.

- the left panel is Super's: the deck opens on Super's card, the chat's label, header and composer say Super; no
  "orchestrator", "oversee the board's threads", "write to the orchestrator" or "open the chat" in either
- a message typed in the left panel runs on the SUPER row through the same runner as ORCH (the same CLI, the board's
  MCP server, ORCH's toolkit in its prompt) and Super's answer shows in the panel
- ORCH's per-thread events (50 of them) go to ORCH; none of them reaches Super
- the daemon check-in refuses to interrupt a running Super turn, and goes out once Super is idle
- the bridge tip never covers the active tab, no "enter sends" hint is left over, the phone orb's ring is concentric
- 0 console or page errors
Screenshots and videos go to BOARD_SUPER_SHOTS (a folder) when set, else to the e2e output folder.
"""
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

SHOTS = Path(os.environ.get("BOARD_SUPER_SHOTS") or OUT)
LEFTOVERS = ("orchestrator", "oversee the board's threads", "write to the orchestrator", "open the chat")
EVENTS = 50


def _stamp(secs: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(secs))


def _provider(data: Path) -> str:
    """A stand-in Claude CLI: it logs how it was started and what it was told, then answers. A message with "slow" in
    it takes a few seconds, so the test can act while Super's turn runs."""
    from continuity.stand_in import make_python_cli
    script = data / "fake_claude.py"
    script.write_text(
        "import json, os, pathlib, sys, time\n"
        "args = sys.argv[1:]\n"
        "prompt = ''\n"
        "if '--append-system-prompt-file' in args:\n"
        "    prompt = pathlib.Path(args[args.index('--append-system-prompt-file') + 1]).read_text(encoding='utf-8')\n"
        "message = json.loads(sys.stdin.readline())\n"
        "text = message['message']['content'][0]['text']\n"
        "thread = os.environ.get('BOARD_THREAD', '')\n"
        "for a in args:\n"
        "    if '\"BOARD_THREAD\": \"' in a:\n"
        "        thread = a.split('\"BOARD_THREAD\": \"', 1)[1].split('\"', 1)[0]\n"
        "with pathlib.Path(__file__).with_suffix('.calls').open('a', encoding='utf-8') as log:\n"
        "    log.write(json.dumps({'thread': thread, 'prompt': prompt, 'text': text}) + '\\n')\n"
        "print(json.dumps({'type': 'user', 'isReplay': True, 'uuid': message['uuid'], 'message': message['message']}), flush=True)\n"
        "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'sess-' + thread}), flush=True)\n"
        "if 'slow' in text:\n"
        "    time.sleep(6)\n"
        "reply = ('Super here: handed to ORCH, nothing needs you.' if thread == 'SUPER' else 'ORCH noted the events.')\n"
        "print(json.dumps({'type': 'result', 'subtype': 'success', 'result': reply, 'session_id': 'sess-' + thread,"
        " 'user_message_uuids': [message['uuid']]}), flush=True)\n",
        encoding="utf-8")
    return make_python_cli(data / "provider-bin", script, name="claude")


def _seed(data: Path) -> None:
    now = time.time()
    work = data / "work"
    work.mkdir(parents=True, exist_ok=True)
    pending = [{"thread": "T42", "title": "worker", "decision": "ask-user", "line": f"T42 event {n}", "at": now - 3600,
                "level": "info"} for n in range(EVENTS)]
    SqliteBoardStore(data / "board.db").write_state({
        "threads": {
            "ORCH": {"id": "ORCH", "title": "orchestrator", "driver": "board", "engine": "claude", "run": "idle",
                     "status": "need", "cwd": str(work)},
            "T42": {"id": "T42", "uuid": "00000000-0000-4000-8000-000000000042", "kind": "work", "driver": "board",
                    "engine": "claude", "run": "idle", "status": "need", "title": "a worker thread",
                    "goal": "make noise", "cwd": str(work), "updated": _stamp(now)},
        },
        "messages": [],
        "permissions": [],
        "orchEvents": {"pending": pending, "sent": []},
    })


def _calls(data: Path) -> list[dict]:
    f = data / "fake_claude.calls"
    return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []


def _api(page, method: str, path: str, body: dict | None = None) -> dict:
    return page.evaluate(
        """async ([method, path, body]) => {
            const r = await fetch(path, {method, headers: {'Content-Type': 'application/json'},
              body: body ? JSON.stringify(body) : undefined});
            return {status: r.status, body: await r.json()};
        }""",
        [method, path, body],
    )


def _super_chat(page) -> dict:
    return _api(page, "GET", "/api/super/chat?limit=60")["body"]


def _wait_idle(page, timeout: float = 30) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        chat = _super_chat(page)
        if not chat["busy"]:
            return chat
        time.sleep(0.2)
    raise AssertionError(_super_chat(page))


def _left_panel_is_super(page) -> None:
    expect(page.locator("#super-label")).to_have_text("Super")
    expect(page.locator("#super-msg")).to_have_attribute("placeholder", "write to Super")
    expect(page.locator("#super-pane")).to_be_visible()
    text = page.locator(".panel").inner_text().lower()
    for word in LEFTOVERS:
        assert word not in text, (word, text)
    placeholders = page.locator(".panel textarea").evaluate_all("els => els.map(e => e.placeholder.toLowerCase())")
    assert not any("orchestrator" in p for p in placeholders), placeholders
    expect(page.get_by_text("enter sends")).to_have_count(0)


def _deck_is_super(page) -> None:
    """The deck (the panel's default view): Super's card first, and the box under it writes to Super."""
    expect(page.locator("#scr-feed")).to_be_visible()
    first = page.locator("#scr-feed .scr").first
    expect(first.locator(".scr-id")).to_have_text("Super")
    expect(first.locator(".scr-name")).to_have_text("your chat")
    expect(page.locator("#msg")).to_have_attribute("placeholder", "write to Super")
    seen = (first.inner_text() + " " + page.locator("#scr-actions").inner_text()).lower()
    for word in LEFTOVERS:
        assert word not in seen, (word, seen)
    expect(page.get_by_text("enter sends")).to_have_count(0)


def _no_overflow(page, width: int) -> None:
    dims = page.evaluate("({sw: document.documentElement.scrollWidth, iw: window.innerWidth})")
    assert dims["sw"] <= width, dims


def _tip_clear_of_active_tab(page) -> None:
    page.locator("#view-boards").hover()
    page.wait_for_timeout(350)
    tip = page.locator("#view-boards").evaluate("""el => {
        const r = el.getBoundingClientRect(), s = getComputedStyle(el, '::after');
        const left = r.left + parseFloat(s.left), top = r.top + parseFloat(s.top);
        return {left, top, right: left + parseFloat(s.width), bottom: top + parseFloat(s.height),
                text: s.content, opacity: +s.opacity};
    }""")
    assert tip["text"].strip('"') == "boards · 1" and tip["opacity"] == 1, tip
    tab = page.locator(".threads-tabs .tab[aria-selected=true]").bounding_box()
    apart = tip["bottom"] <= tab["y"] + 0.5 or tip["top"] >= tab["y"] + tab["height"] - 0.5 \
        or tip["right"] <= tab["x"] or tip["left"] >= tab["x"] + tab["width"]
    assert apart, (tip, tab)
    page.mouse.move(700, 700)


def _walk(browser, url: str, data: Path, width: int, height: int, errors: list[str], *, full: bool) -> None:
    tag = f"{width}x{height}"
    opts: dict = {"base_url": url, "viewport": {"width": width, "height": height}}
    if os.getenv("BOARD_RECORD_UAT") == "1":            # .webm of the walk (needs Playwright's ffmpeg)
        opts.update(record_video_dir=str(SHOTS / f"super-video-{tag}"), record_video_size={"width": width, "height": height})
    context = browser.new_context(**opts)
    page = context.new_page()
    page.on("pageerror", lambda exc: errors.append(f"{tag} pageerror: {exc}"))
    page.on("console", lambda msg: errors.append(f"{tag} console: {msg.text}") if msg.type == "error" else None)
    page.goto("/")
    _deck_is_super(page)
    page.screenshot(path=SHOTS / f"super-deck-{tag}.png", animations="disabled")
    with page.expect_response(lambda r: "/api/super/chat" in r.url and r.request.method == "GET" and r.ok):
        page.locator("#panel-view").click()                 # the chat: Super's conversation fills the panel
    _left_panel_is_super(page)
    if width < 900:
        ring = page.locator("#super-orb").evaluate(
            "el => { const s = getComputedStyle(el, '::before'); return [s.top, s.right, s.bottom, s.left]; }")
        assert ring == ["-4px"] * 4, ring
    else:
        _tip_clear_of_active_tab(page)
    _no_overflow(page, width)
    page.screenshot(path=SHOTS / f"super-left-{tag}.png", animations="disabled")

    # the owner writes to Super in the left panel; Super's run answers there
    box = page.locator("#super-msg")
    answers = len([t for t in _super_chat(page)["messages"] if t["role"] == "super"])
    box.fill(f"hello Super {tag}")
    with page.expect_response(lambda r: r.url.endswith("/api/send") and r.request.method == "POST" and r.ok):
        box.press("Enter")
    expect(box).to_have_value("")
    chat = page.locator("#super-chat")
    expect(chat.locator(".message.user").last).to_contain_text(f"hello Super {tag}", timeout=20000)
    expect(chat.locator(".message.super")).to_have_count(answers + 1, timeout=30000)
    expect(chat.locator(".message.super").last).to_contain_text("Super here: handed to ORCH")
    call = next(c for c in reversed(_calls(data)) if f"hello Super {tag}" in c["text"])
    assert call["thread"] == "SUPER", call
    assert "You are SUPER, the owner's own chat" in call["prompt"], call["prompt"][:200]
    assert "TOOLKIT" in call["prompt"] and "You are the ORCHESTRATOR row" in call["prompt"], "ORCH's whole toolkit"
    _left_panel_is_super(page)
    page.screenshot(path=SHOTS / f"super-answered-{tag}.png", animations="disabled")

    if full:
        # ORCH's per-thread events were delivered to ORCH; none of them reached Super
        deadline = time.time() + 30
        while time.time() < deadline and not any(c["thread"] == "ORCH" and "T42 event" in c["text"] for c in _calls(data)):
            time.sleep(0.2)
        orch_calls = [c for c in _calls(data) if c["thread"] == "ORCH" and "T42 event" in c["text"]]
        assert orch_calls, _calls(data)
        assert all("T42 event" not in c["text"] for c in _calls(data) if c["thread"] == "SUPER")
        state = _api(page, "GET", "/api/state")["body"]
        super_texts = [m.get("text") or "" for m in state["messages"] if m.get("thread") == "SUPER"]
        assert not any("T42 event" in t for t in super_texts), super_texts
        expect(page.locator("#super-conv")).not_to_contain_text("T42 event")

        # the daemon check-in never interrupts a running turn, and goes out once Super is idle
        box.fill("slow: check the quotas")
        box.press("Enter")
        deadline = time.time() + 20
        while time.time() < deadline and not _super_chat(page)["busy"]:
            time.sleep(0.1)
        assert _super_chat(page)["busy"]
        busy_tick = _api(page, "POST", "/api/super/tick", {})
        assert busy_tick["status"] == 200 and busy_tick["body"]["sent"] is False, busy_tick
        assert busy_tick["body"]["reason"] == "busy", busy_tick
        page.screenshot(path=SHOTS / f"super-working-{tag}.png", animations="disabled")
        idle = _wait_idle(page)
        slow = [t for t in idle["messages"] if t["role"] == "super"]
        assert slow[-1]["text"].startswith("Super here"), idle["messages"]
        state = _api(page, "GET", "/api/state")["body"]
        slow_msg = next(m for m in state["messages"] if m.get("thread") == "SUPER" and "slow:" in (m.get("text") or ""))
        assert slow_msg["state"] == "answered" and not slow_msg.get("stoppedBy"), slow_msg
        tick = _api(page, "POST", "/api/super/tick", {})
        assert tick["body"]["sent"] is True, tick
        expect(page.locator("#super-chat .message.super-board").last).to_contain_text("Daemon check-in", timeout=20000)
        _wait_idle(page)
        assert any(c["thread"] == "SUPER" and "Daemon check-in" in c["text"] for c in _calls(data))
        expect(page.locator("#super-chat .message.super").last).to_contain_text("Super here", timeout=20000)
        _left_panel_is_super(page)
        page.screenshot(path=SHOTS / f"super-checkin-{tag}.png", animations="disabled")

    # the deck (screens) puts Super's card first, and it still says Super
    page.locator("#panel-view").click()
    _deck_is_super(page)
    page.screenshot(path=SHOTS / f"super-screens-{tag}.png", animations="disabled")
    page.locator("#panel-view").click()
    expect(page.locator("#super-pane")).to_be_visible()
    _no_overflow(page, width)
    context.close()


def test_super_is_orchs_chat_with_a_daemon(tmp_path):
    SHOTS.mkdir(parents=True, exist_ok=True)
    _seed(tmp_path)
    provider = _provider(tmp_path)
    settings = {"agents": "claude", "ci_watch": False, "settle_routine": False}
    with server(tmp_path, settings=settings, claude=provider) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        errors: list[str] = []
        try:
            _walk(browser, url, tmp_path, 1440, 900, errors, full=True)
            _walk(browser, url, tmp_path, 390, 844, errors, full=False)
        finally:
            browser.close()
        assert errors == [], errors
    assert (tmp_path / "board.db").exists()
    saved = SqliteBoardStore(tmp_path / "board.db").read_state()
    assert "SUPER" in saved["threads"], "Super's row and chat persist in board.db"
    assert any(m.get("thread") == "SUPER" and m.get("state") == "answered" for m in saved["messages"])
