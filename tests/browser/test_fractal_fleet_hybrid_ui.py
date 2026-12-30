"""Real-server Playwright verification of the fleet canvas (Option A tiles + Option B inspection drawer hybrid).

A live Board with the base ORCH, two scoped orchestrators (orch-alpha, orch-beta) and several threads:
- the leftmost Supervisor panel stays fixed, visible and has no collapse control across every interaction
- fractal tiles render left to right (4x root, 2x active/alert, 1x leaves) with no "healthy" text and no pill bar
- clicking a tile, a column thread or a result card opens the right-side inspection drawer without moving the panel
- orchestrator chat columns collapse sideways into slim rails independently and expand back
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

PALETTE = {"#faf9f5", "#f3f1ea", "#181a18", "#2f4f3e", "#b5692c", "#b3402f"}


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


def _hit(a: dict, b: dict) -> bool:
    return a["x"] < b["x"] + b["width"] and b["x"] < a["x"] + a["width"] and a["y"] < b["y"] + b["height"] and b["y"] < a["y"] + a["height"]


def _header_clear_of_drawer(page) -> None:
    """The open drawer sits below the header bar: no header control is covered, and each stays clickable."""
    drawer = page.locator("#fc-inspect").bounding_box()
    header = page.locator(".toolbar").bounding_box()
    assert drawer and header and drawer["y"] >= header["y"] + header["height"], (drawer, header)
    for sel in ("#accept-done", "#dash-open", "#new-thread", "#theme-toggle", "#menu-btn"):
        box = page.locator(sel).bounding_box()
        assert box and box["width"] > 0 and not _hit(box, drawer), (sel, box, drawer)
        covered = page.evaluate(
            "([sel]) => { const r = document.querySelector(sel).getBoundingClientRect();"
            " const e = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);"
            " return !!e && (e === document.querySelector(sel) || document.querySelector(sel).contains(e)); }",
            [sel],
        )
        assert covered, f"{sel} is covered by another element"


def _table_clear_of_drawer(page) -> None:
    drawer = page.locator("#fc-inspect").bounding_box()
    for sel in (".table-container", "#fleet-canvas"):
        box = page.locator(sel).bounding_box()
        assert drawer and box and box["x"] + box["width"] <= drawer["x"] + 0.5, (sel, box, drawer)


def test_fleet_canvas_tiles_columns_drawer_desktop_and_phone(tmp_path):
    OUT.mkdir(parents=True, exist_ok=True)
    _seed(tmp_path)
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        errors: list[str] = []

        # --- desktop 1440x900 ---
        context = browser.new_context(base_url=url, viewport={"width": 1440, "height": 900})
        page = context.new_page()
        page.add_init_script("localStorage.setItem('board.view', 'chat')")
        _watch(page, errors, "desktop")
        page.goto("/#ORCH")
        expect(page.locator("#panel-meta")).to_be_visible(timeout=20000)
        _spawn(page, "orch-alpha", ["T61", "T62"])
        _spawn(page, "orch-beta", ["T63"])

        # The list stays the default canvas: the table and its tabs are untouched.
        expect(page.locator('[data-canvas="list"]')).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#fleet-canvas")).to_be_hidden()
        expect(page.locator("#rows")).to_be_visible()
        anchor = _panel_box(page)
        assert anchor["x"] < 40, anchor
        assert page.locator(".panel [data-fc-collapse]").count() == 0

        # Option A tiles: 4x root left, 2x middle, 1x leaves right; no "healthy" text, no pill bar.
        page.locator('[data-canvas="tiles"]').click()
        canvas = page.locator("#fleet-canvas")
        expect(canvas).to_be_visible()
        expect(canvas.locator('[data-fc-tile="orch-alpha"]')).to_be_visible(timeout=10000)
        expect(canvas.locator('[data-fc-tile="orch-beta"]')).to_be_visible()
        assert canvas.locator(".fc-tile").count() >= 6
        assert "healthy" not in canvas.inner_text().lower()
        assert canvas.locator(".pill, .pills, [class*='summary']").count() == 0
        x4 = canvas.locator(".fc-x4").first.bounding_box()
        x2 = canvas.locator(".fc-x2").first.bounding_box()
        x1 = canvas.locator(".fc-x1").first.bounding_box()
        assert x4 and x2 and x1 and x4["x"] < x2["x"] < x1["x"], (x4, x2, x1)
        assert x4["width"] * x4["height"] > x2["width"] * x2["height"] > x1["width"] * x1["height"]
        tones = canvas.locator(".fc-dot").evaluate_all(
            "els => [...new Set(els.map(e => getComputedStyle(e).backgroundColor))]")
        hexes = {"#" + "".join(f"{int(v):02x}" for v in t[t.index("(") + 1:t.index(")")].split(",")[:3]) for t in tones}
        assert hexes <= PALETTE, hexes
        _no_overflow(page, 1440)
        page.screenshot(path=OUT / "fleet-canvas-tiles-1440.png", animations="disabled")

        # Option B drawer: a tile opens the right-side inspection drawer; the Supervisor panel does not move.
        page.locator('[data-fc-tile="T61"]').click()
        drawer = page.locator("#fc-inspect")
        expect(drawer).to_be_visible()
        expect(drawer.locator(".fc-ins-h")).to_contain_text("T61")
        expect(drawer).to_contain_text("Alpha lane verdict")
        assert page.evaluate("window.__xss || 0") == 0
        assert drawer.locator('a[href="https://example.com/alpha"]').count() == 1
        assert drawer.locator('a[href^="javascript:"]').count() == 0
        expect(drawer.locator("#fc-steer-msg")).to_be_visible()
        dbox = drawer.bounding_box()
        assert dbox and dbox["x"] > anchor["x"] + anchor["width"] and dbox["x"] + dbox["width"] <= 1440, dbox
        assert _panel_box(page) == anchor
        _header_clear_of_drawer(page)
        _table_clear_of_drawer(page)
        _no_overflow(page, 1440)
        page.screenshot(path=OUT / "fleet-canvas-drawer-1440.png", animations="disabled")
        with page.expect_response(lambda r: "/api/cards/rc-t61-fleet/settle" in r.url and r.ok):
            drawer.locator('[data-fc-settle="rc-t61-fleet"][data-fc-status="settled"]').click()
        expect(drawer.locator(".fc-ins-note")).to_have_text("settled.")
        expect(drawer.locator('[data-fc-settle="rc-t61-fleet"]')).to_have_count(0)
        page.locator("#fc-ins-close").click()
        expect(drawer).to_be_hidden()

        # Orchestrator chat columns: each collapses into a slim rail on its own and expands back.
        page.locator('[data-canvas="columns"]').click()
        cols = page.locator("#fc-cols")
        for cid in ("base", "orch-alpha", "orch-beta"):
            expect(cols.locator(f'[data-fc-col="{cid}"]')).to_be_visible()
        expect(cols.locator('[data-fc-col="base"]')).to_contain_text("Two scoped orchestrators own")
        widths = {c: cols.locator(f'[data-fc-col="{c}"]').bounding_box()["width"] for c in ("base", "orch-alpha", "orch-beta")}
        assert min(widths.values()) >= 200, widths
        cols.locator('[data-fc-collapse="orch-alpha"]').click()
        alpha = cols.locator('[data-fc-col="orch-alpha"]')
        expect(alpha).to_have_class("fc-col fc-rail")
        assert alpha.bounding_box()["width"] <= 50
        expect(alpha.locator(".fc-col-t")).to_have_text("orch-alpha")
        expect(alpha.locator(".fc-dot")).to_be_visible()
        assert cols.locator('[data-fc-col="orch-beta"]').bounding_box()["width"] >= 200
        assert cols.locator('[data-fc-col="base"]').bounding_box()["width"] >= 200
        cols.locator('[data-fc-collapse="base"]').click()
        assert cols.locator('[data-fc-col="base"]').bounding_box()["width"] <= 50
        assert cols.locator('[data-fc-col="orch-beta"]').bounding_box()["width"] >= 200
        assert _panel_box(page) == anchor
        page.screenshot(path=OUT / "fleet-canvas-columns-rails-1440.png", animations="disabled")
        cols.locator('[data-fc-collapse="orch-alpha"]').click()
        cols.locator('[data-fc-collapse="base"]').click()
        expect(alpha).to_have_class("fc-col")
        assert alpha.bounding_box()["width"] >= 200
        expect(alpha.locator('[data-fc-tile="T62"]')).to_be_visible()

        # A column's thread opens the same drawer.
        cols.locator('[data-fc-col="orch-beta"] [data-fc-tile="T63"]').click()
        expect(drawer.locator(".fc-ins-h")).to_contain_text("T63")
        assert _panel_box(page) == anchor
        _header_clear_of_drawer(page)
        _table_clear_of_drawer(page)
        for body in cols.locator(".fc-col-b").all():
            box = body.bounding_box()
            sizes = body.evaluate("e => ({ov: getComputedStyle(e).overflowY, pb: parseFloat(getComputedStyle(e).paddingBottom)})")
            assert sizes["ov"] == "auto" and sizes["pb"] >= 12, sizes
            body.evaluate("e => { e.scrollTop = e.scrollHeight; }")
            last = body.evaluate(
                "e => { const k = e.lastElementChild; if (!k) return null; const a = k.getBoundingClientRect(), b = e.getBoundingClientRect();"
                " return {gap: b.bottom - a.bottom}; }")
            assert last is None or last["gap"] >= 8, (box, last)
        page.screenshot(path=OUT / "fleet-canvas-columns-drawer-1440.png", animations="disabled")
        page.keyboard.press("Escape")
        expect(drawer).to_be_hidden()

        # Split shows both; the choice persists across a reload.
        page.locator('[data-canvas="split"]').click()
        expect(page.locator("#fc-tiles")).to_be_visible()
        expect(page.locator("#fc-cols")).to_be_visible()
        page.reload()
        expect(page.locator('[data-canvas="split"]')).to_have_attribute("aria-pressed", "true", timeout=20000)
        expect(page.locator('#fc-cols [data-fc-col="orch-beta"]')).to_be_visible(timeout=10000)
        assert _panel_box(page) == anchor
        _no_overflow(page, 1440)
        page.screenshot(path=OUT / "fleet-canvas-split-1440.png", full_page=True, animations="disabled")
        context.close()

        # --- phone 390x844 ---
        m_context = browser.new_context(base_url=url, viewport={"width": 390, "height": 844})
        mpage = m_context.new_page()
        mpage.add_init_script("localStorage.setItem('board.view', 'chat'); localStorage.setItem('board.canvas', 'split')")
        _watch(mpage, errors, "phone")
        mpage.goto("/#ORCH")
        expect(mpage.locator("#panel-meta")).to_be_visible(timeout=20000)
        expect(mpage.locator('#fc-tiles [data-fc-tile="orch-alpha"]')).to_be_visible(timeout=10000)
        expect(mpage.locator('.panel[data-anchor="supervisor"]')).to_be_visible()
        _no_overflow(mpage, 390)
        icons = [mpage.locator(sel).bounding_box() for sel in ("#theme-toggle", "#menu-btn")]
        for tab in mpage.locator(".toolbar .tab").all():
            tb = tab.bounding_box()
            assert tb and tb["width"] > 0 and tb["x"] >= 0 and tb["x"] + tb["width"] <= 390, tb
            assert not any(_hit(tb, ib) for ib in icons), (tb, icons)
            assert tab.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
            full = tab.evaluate("e => { const r = e.getBoundingClientRect(), p = e.parentElement.getBoundingClientRect(); return r.right <= p.right + 0.5; }")
            assert full, tb
        mpage.locator(".toolbar").scroll_into_view_if_needed()
        mpage.evaluate("window.scrollBy(0, 220)")
        mpage.screenshot(path=OUT / "fleet-canvas-header-390.png", animations="disabled")
        mpage.evaluate("window.scrollTo(0, 0)")
        for tile in mpage.locator(".fc-tile").all():
            b = tile.bounding_box()
            assert b and b["x"] >= 0 and b["x"] + b["width"] <= 390 and b["height"] >= 44, b
        mpage.locator('#fc-tiles [data-fc-tile="T62"]').scroll_into_view_if_needed()
        mpage.locator('#fc-tiles [data-fc-tile="T62"]').click()
        m_drawer = mpage.locator("#fc-inspect")
        expect(m_drawer).to_be_visible()
        mbox = m_drawer.bounding_box()
        assert mbox and mbox["x"] >= 0 and mbox["x"] + mbox["width"] <= 390 and mbox["y"] + mbox["height"] <= 845, mbox
        _no_overflow(mpage, 390)
        mpage.screenshot(path=OUT / "fleet-canvas-drawer-390.png", animations="disabled")
        mpage.locator("#fc-ins-close").click()
        expect(m_drawer).to_be_hidden()
        m_cols = mpage.locator("#fc-cols")
        m_cols.locator('[data-fc-collapse="orch-alpha"]').scroll_into_view_if_needed()
        m_cols.locator('[data-fc-collapse="orch-alpha"]').click()
        rail = m_cols.locator('[data-fc-col="orch-alpha"]').bounding_box()
        beta = m_cols.locator('[data-fc-col="orch-beta"]').bounding_box()
        assert rail and rail["height"] <= 50 and beta and beta["height"] >= 200, (rail, beta)
        _no_overflow(mpage, 390)
        mpage.screenshot(path=OUT / "fleet-canvas-columns-390.png", full_page=True, animations="disabled")
        m_cols.locator('[data-fc-collapse="orch-alpha"]').click()
        assert m_cols.locator('[data-fc-col="orch-alpha"]').bounding_box()["height"] >= 200
        m_context.close()
        browser.close()
        assert not errors, errors
