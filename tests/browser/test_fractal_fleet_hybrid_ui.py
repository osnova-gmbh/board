"""Real-server Playwright verification that the Threads view renders only the clean list.

A live Board with the base ORCH, two scoped orchestrators (orch-alpha, orch-beta) and several threads:
- no list / tiles / columns / split switcher exists, and #fleet-canvas stays hidden, even when a browser saved
  a non-list view in localStorage before the page loaded
- the left-rail header has no session / attach, cards or engine buttons (on ORCH and on a work thread)
- the leftmost Supervisor panel stays fixed, visible and has no collapse control
- 1440x900 and 390x844: 0 console errors, 0 page errors, 0 HTTP >= 400 responses, 0px horizontal overflow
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


def _stamp(secs: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(secs))


def _thread(tid: str, title: str, status: str, work: Path, now: float, **extra) -> dict:
    return {
        "id": tid, "uuid": f"00000000-0000-4000-8000-{int(tid[1:]):012d}", "kind": "work",
        "driver": "board", "engine": "claude", "run": "idle", "status": status, "title": title,
        "goal": f"Goal for {title}", "cwd": str(work), "updated": _stamp(now), **extra,
    }


def _seed(data: Path) -> None:
    now = time.time()
    work = data / "work"
    work.mkdir(parents=True, exist_ok=True)
    threads = {
        "ORCH": {"id": "ORCH", "title": "orchestrator", "driver": "board", "engine": "claude",
                 "run": "idle", "status": "need", "cwd": str(work)},
        "T61": _thread("T61", "Route scoped decisions", "need", work, now),
        "T62": _thread("T62", "Harden settle flow", "need", work, now - 60),
        "T63": _thread("T63", "Beta lane release notes", "need", work, now - 120),
        "T64": _thread("T64", "Quiet leaf one", "waiting", work, now - 180, startWhen={"conds": [{"thread": "T61", "is": "done"}], "by": "you", "set": _stamp(now)}),
        "T65": _thread("T65", "Quiet leaf two", "waiting", work, now - 240, startWhen={"conds": [{"thread": "T61", "is": "done"}], "by": "you", "set": _stamp(now)}),
        "T66": _thread("T66", "Quiet leaf three", "waiting", work, now - 300, startWhen={"conds": [{"thread": "T61", "is": "done"}], "by": "you", "set": _stamp(now)}),
    }
    db = SqliteBoardStore(data / "board.db")
    db.write_state({
        "threads": threads,
        "messages": [
            {"id": "m-orch-1", "thread": "ORCH", "state": "done", "by": "you", "at": _stamp(now - 50),
             "text": "Keep the release lane calm."},
            {"id": "m-orch-2", "thread": "ORCH", "state": "done", "at": _stamp(now - 40), "text": "status",
             "answer": "Two scoped orchestrators own the alpha and beta lanes.", "answeredAt": _stamp(now - 30)},
        ],
        "permissions": [],
    })
    db.upsert_result_card({
        "card_id": "rc-t61-fleet", "thread_id": "T61", "turn_id": "turn-1", "kind": "review",
        "title": '<img src=x onerror="window.__xss=1"> Alpha lane verdict',
        "summary": "Ready to settle <script>window.__xss=2</script> from the drawer.",
        "status": "open",
        "artifacts": [
            {"kind": "link", "label": "report", "ref": "https://example.com/alpha"},
            {"kind": "link", "label": "bad", "ref": "javascript:alert(1)"},
        ],
        "actions": [], "created_at": _stamp(now),
    })


def _spawn(page, oid: str, tids: list[str]) -> None:
    res = page.evaluate(
        """async ([oid, tids]) => {
            const r = await fetch('/api/orchestrators/spawn', {method: 'POST', headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({orch_id: oid, scope_thread_ids: tids, summary: oid + ' lane'})});
            return {ok: r.ok, body: await r.json()};
        }""",
        [oid, tids],
    )
    assert res["ok"], res


def _watch(page, errors: list[str], tag: str) -> None:
    page.on("pageerror", lambda exc: errors.append(f"{tag} pageerror: {exc}"))
    page.on("console", lambda msg: errors.append(f"{tag} console: {msg.text}") if msg.type == "error" else None)
    page.on("response", lambda r: errors.append(f"{tag} http {r.status}: {r.url}") if r.status >= 400 else None)


def _no_overflow(page, width: int) -> None:
    sizes = page.evaluate("({sw: document.documentElement.scrollWidth, iw: window.innerWidth})")
    assert sizes["sw"] <= width and sizes["iw"] == width, sizes


def _panel_box(page) -> dict:
    box = page.locator('.panel[data-anchor="supervisor"]').bounding_box()
    assert box and box["width"] > 200, box
    return box


def _assert_clean_list(page, width: int) -> None:
    for sel in (".canvas-head", ".canvas-switch", "button[data-canvas]", "#attachkey", "#cardskey", "#enginekey",
                ".panel [data-fc-collapse]"):
        assert page.locator(sel).count() == 0, sel
    expect(page.locator("#fleet-canvas")).to_be_hidden()
    expect(page.locator("#rows")).to_be_visible()
    expect(page.locator('.panel[data-anchor="supervisor"]')).to_be_visible()
    assert _panel_box(page)["x"] < 40
    _no_overflow(page, width)


def test_threads_view_renders_only_the_list_desktop_and_phone(tmp_path):
    OUT.mkdir(parents=True, exist_ok=True)
    _seed(tmp_path)
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        errors: list[str] = []

        # --- desktop 1440x900, with a non-list view saved by an earlier version of the page ---
        context = browser.new_context(base_url=url, viewport={"width": 1440, "height": 900})
        page = context.new_page()
        page.add_init_script("localStorage.setItem('board.view', 'chat'); localStorage.setItem('board.canvas', 'split')")
        _watch(page, errors, "desktop")
        page.goto("/#ORCH")
        expect(page.locator("#panel-meta")).to_be_visible(timeout=20000)
        _spawn(page, "orch-alpha", ["T61", "T62"])
        _spawn(page, "orch-beta", ["T63"])
        _assert_clean_list(page, 1440)
        assert page.evaluate("document.body.dataset.fleetCanvas") == "list"
        page.screenshot(path=OUT / "threads-list-orch-1440.png", animations="disabled")

        page.goto("/#T61")
        expect(page.locator("#panel-thread")).to_have_text("T61", timeout=20000)
        _assert_clean_list(page, 1440)
        page.screenshot(path=OUT / "threads-list-work-1440.png", animations="disabled")
        context.close()

        # --- phone 390x844 ---
        m_context = browser.new_context(base_url=url, viewport={"width": 390, "height": 844})
        mpage = m_context.new_page()
        mpage.add_init_script("localStorage.setItem('board.view', 'chat'); localStorage.setItem('board.canvas', 'split')")
        _watch(mpage, errors, "phone")
        mpage.goto("/#ORCH")
        expect(mpage.locator("#panel-meta")).to_be_visible(timeout=20000)
        _assert_clean_list(mpage, 390)
        mpage.goto("/#T61")
        expect(mpage.locator("#panel-thread")).to_have_text("T61", timeout=20000)
        _assert_clean_list(mpage, 390)
        mpage.screenshot(path=OUT / "threads-list-work-390.png", animations="disabled")
        m_context.close()
        browser.close()
        assert not errors, errors
