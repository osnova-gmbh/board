"""Real-server Playwright checks of the bridge: the clean 52px middle bar between the panel and the workspace.

- the bar holds four icon buttons, top to bottom: boards, threads, stats, and settings anchored at the bottom; the top
  bar has no stats or gear button of its own any more
- at rest every icon is invisible (opacity 0); hover, tab focus, up/down and the shortcuts 1 / 2 / 3 / "," reveal them
  with dark-ink pill tooltips
- the bar draws no lines (no top or bottom hairline); its buttons are 36x36, the size of the panel's keys
- the active view is marked by a small forest-green dot (a circle, not a bar), centred on the active button at rest;
  when the icons are revealed the dot stays in place and fades out
- boards uses the threads' tab bar design with one tab, offers "new board" (never "new thread") and lists this board as
  a card, with no thread rows in it; new board opens its own form and starts a setup thread
- the search box and the tags filter sit inline in the action bar; no filter row under the status tabs
- 1440x900 and 390x844 (the bar becomes a sticky seam strip between chat and workspace): 0 console or page errors,
  0px horizontal overflow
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

ICONS = ("#view-boards", "#view-threads", "#dash-open", "#menu-btn")


def _stamp(secs: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(secs))


def _seed(data: Path) -> None:
    now = time.time()
    work = data / "work"
    work.mkdir(parents=True, exist_ok=True)

    def thread(tid: str, title: str, status: str, tags: list[str]) -> dict:
        return {"id": tid, "uuid": f"00000000-0000-4000-8000-{int(tid[1:]):012d}", "kind": "work", "driver": "board",
                "engine": "claude", "run": "idle", "status": status, "title": title, "goal": f"Goal for {title}",
                "cwd": str(work), "updated": _stamp(now), "tags": tags}

    SqliteBoardStore(data / "board.db").write_state({
        "threads": {
            "ORCH": {"id": "ORCH", "title": "orchestrator", "driver": "board", "engine": "claude", "run": "idle",
                     "status": "need", "cwd": str(work)},
            "T71": thread("T71", "Bridge rollout", "need", ["launch"]),
            "T72": thread("T72", "Settle the inbox", "need", ["launch", "ops"]),
            "T73": thread("T73", "Quiet research", "need", []),
        },
        "messages": [], "permissions": [],
    })


def _watch(page, errors: list[str], tag: str) -> None:
    page.on("pageerror", lambda exc: errors.append(f"{tag} pageerror: {exc}"))
    page.on("console", lambda msg: errors.append(f"{tag} console: {msg.text}") if msg.type == "error" else None)


def _opacity(page, sel: str) -> float:
    return float(page.locator(f"{sel} svg").evaluate("el=>getComputedStyle(el).opacity"))


def _icons_settle(page, want: float) -> None:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if all(abs(_opacity(page, s) - want) < 0.01 for s in ICONS):
            return
        time.sleep(0.05)
    raise AssertionError({s: _opacity(page, s) for s in ICONS})


def _tip(page, sel: str) -> tuple[str, float]:
    got = page.locator(sel).evaluate("el=>{const s=getComputedStyle(el,'::after');return [s.content,s.opacity,s.backgroundColor,s.borderRadius]}")
    return got[0].strip('"'), float(got[1])


def _dot(page, sel: str) -> dict:
    return page.locator(f"{sel} .bridge-dot").evaluate(
        "el=>{const s=getComputedStyle(el),r=el.getBoundingClientRect();return {w:r.width,h:r.height,o:+s.opacity,bg:s.backgroundColor,rad:s.borderRadius}}")


def _no_overflow(page, width: int) -> None:
    sizes = page.evaluate("({sw: document.documentElement.scrollWidth, iw: window.innerWidth})")
    assert sizes["sw"] <= width and sizes["iw"] == width, sizes


def _visible_rows(page) -> list[str]:
    return [r.get_attribute("data-t") for r in page.locator("#rows tr[data-t]").all() if r.is_visible()]


def test_hairline_bridge_desktop(tmp_path):
    OUT.mkdir(parents=True, exist_ok=True)
    _seed(tmp_path)
    with server(tmp_path, claude=tmp_path / "absent-claude") as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        errors: list[str] = []
        try:
            page = browser.new_page(base_url=url, viewport={"width": 1440, "height": 900})
            _watch(page, errors, "desktop")
            page.goto("/#ORCH")
            expect(page.locator('#rows tr[data-t="T71"]')).to_be_visible(timeout=20000)
            page.mouse.move(900, 600)

            # four buttons in order, settings at the bottom; none of them left in the top bar
            bridge = page.locator("#bridge")
            order = bridge.locator(".bridge-btn").evaluate_all("els=>els.map(e=>e.getAttribute('aria-label'))")
            assert order == ["boards", "threads", "stats", "board settings"], order
            assert page.locator(".toolbar #dash-open, .toolbar #menu-btn").count() == 0
            assert "fractal" not in page.locator("body").inner_text().lower()
            bb = bridge.bounding_box()
            assert bb and abs(bb["width"] - 56) < 0.5, bb
            key = page.locator(".panel .key").first.bounding_box()
            for sel in ICONS:
                btn = page.locator(sel).bounding_box()
                assert abs(btn["width"] - 36) < 0.5 and abs(btn["height"] - 36) < 0.5, (sel, btn)
                assert abs(btn["width"] - key["width"]) < 0.5 and abs(btn["height"] - key["height"]) < 0.5, (sel, btn, key)
            settings = page.locator("#menu-btn").bounding_box()
            stats = page.locator("#dash-open").bounding_box()
            assert settings["y"] > bb["y"] + bb["height"] * 0.8 > stats["y"], (settings, stats, bb)

            # no lines: the bar draws neither a top nor a bottom hairline
            panel = page.locator('.panel[data-anchor="supervisor"]').bounding_box()
            lines = bridge.evaluate("el=>[getComputedStyle(el,'::before').content,getComputedStyle(el,'::after').content]")
            assert lines == ["none", "none"], lines
            assert abs(panel["x"] + panel["width"] - bb["x"]) <= 0.5, "the bridge starts where the panel ends"

            # at rest: every icon invisible, the active view still marked by its small green dot
            _icons_settle(page, 0)
            dot = _dot(page, "#view-threads")
            assert dot["o"] == 1 and dot["w"] == dot["h"] <= 8 and dot["rad"] == "50%", dot
            rest = page.locator("#view-threads .bridge-dot").bounding_box()
            btn = page.locator("#view-threads").bounding_box()
            assert abs((rest["y"] + rest["height"] / 2) - (btn["y"] + btn["height"] / 2)) < 0.6, (rest, btn)
            assert dot["bg"] == page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--green')").strip() or dot["bg"] == "rgb(59, 89, 72)", dot
            assert _dot(page, "#view-boards")["o"] == 0
            page.screenshot(path=OUT / "bridge-rest-1440.png", animations="disabled")

            # hover reveals the icons and a dark-ink pill tooltip
            page.locator("#view-boards").hover()
            _icons_settle(page, 1)
            time.sleep(0.3)
            # revealed: the dot fades out where it is, never sliding under the icon
            assert _dot(page, "#view-threads")["o"] == 0, _dot(page, "#view-threads")
            hover = page.locator("#view-threads .bridge-dot").bounding_box()
            assert abs(hover["y"] - rest["y"]) < 0.6, (hover, rest)
            text, op = _tip(page, "#view-boards")
            assert text == "boards · 1" and op == 1, (text, op)
            page.screenshot(path=OUT / "bridge-hover-1440.png", animations="disabled")
            page.mouse.move(900, 600)
            _icons_settle(page, 0)

            # keyboard: tab focus reveals, up/down walk the bar
            page.locator("#view-threads").focus()
            page.keyboard.press("Shift+Tab")
            page.keyboard.press("Tab")
            _icons_settle(page, 1)
            assert _dot(page, "#view-threads")["o"] == 0
            page.keyboard.press("ArrowDown")
            assert page.evaluate("document.activeElement.id") == "dash-open"
            page.keyboard.press("ArrowDown")
            assert page.evaluate("document.activeElement.id") == "menu-btn"
            page.keyboard.press("ArrowUp")
            assert page.evaluate("document.activeElement.id") == "dash-open"
            page.evaluate("document.activeElement.blur()")
            _icons_settle(page, 0)

            # shortcut 1: boards, with the threads' tab bar design and "new board" as its action
            page.keyboard.press("1")
            _icons_settle(page, 1)   # a shortcut shows the bar for a moment
            expect(page.locator("#view-boards")).to_have_attribute("aria-pressed", "true")
            expect(page.locator(".boards-tabs")).to_be_visible()
            expect(page.locator(".boards-tabs .tab")).to_have_count(1)
            expect(page.locator(".boards-tabs .tab")).to_have_text("all boards1")
            expect(page.locator(".threads-tabs")).to_be_hidden()
            assert page.locator(".boards-tabs .tab").evaluate("el=>el.className") == page.locator(".threads-tabs .tab").first.evaluate("el=>el.className")
            assert page.locator(".boards-tabs .tab").evaluate("el=>getComputedStyle(el).backgroundColor") == \
                page.locator(".threads-tabs .tab[aria-selected=true]").evaluate("el=>getComputedStyle(el).backgroundColor")
            expect(page.locator("#new-board")).to_be_visible()
            expect(page.locator("#new-board")).to_have_text("new board")
            expect(page.locator("#new-thread")).to_be_hidden()
            expect(page.locator("#finder")).to_be_hidden()
            expect(page.locator(".table-container")).to_be_hidden()
            cards = page.locator("#boards-row .board-card")
            expect(cards).to_have_count(1)
            assert cards.locator("tr, [data-t]").count() == 0, "threads never appear among the boards"
            expect(cards.first).to_contain_text("this board")
            expect(cards.first.locator(".board-nums dd").first).to_have_text("3")
            page.mouse.move(900, 600)
            _icons_settle(page, 0)
            dot = _dot(page, "#view-boards")
            assert dot["o"] == 1 and _dot(page, "#view-threads")["o"] == 0
            page.screenshot(path=OUT / "bridge-boards-1440.png", animations="disabled")

            # new board: its own form, which starts a setup thread tagged "boards"
            page.locator("#new-board").click()
            expect(page.locator("#nb")).to_be_visible()
            expect(page.locator("#nb-h")).to_have_text("new board")
            expect(page.locator("#nb-go")).to_have_text("create board")
            page.screenshot(path=OUT / "bridge-new-board-1440.png", animations="disabled")
            expect(page.locator("#nb-backend")).to_have_value("vps")
            expect(page.locator("#nb-size")).to_be_visible()
            expect(page.locator("#nb-sandbox")).to_be_hidden()
            page.locator("#nb-backend").select_option("sandbox")
            expect(page.locator("#nb-sandbox")).to_be_visible()
            expect(page.locator("#nb-size")).to_be_hidden()
            page.screenshot(path=OUT / "bridge-new-board-sandbox-1440.png", animations="disabled")
            page.locator("#nb-backend").select_option("vps")
            page.locator("#nb-size").select_option("medium")
            page.locator("#nb-name").fill("research")
            page.locator("#nb-cwd").fill(str(tmp_path / "work"))
            page.locator("#nb-notes").fill("a second board for long studies")
            with page.expect_response(lambda r: r.url.endswith("/api/threads/new")) as made:
                page.locator("#nb-go").click()
            assert made.value.ok, made.value.text()
            assert made.value.json()["tags"] == ["boards"], made.value.json()
            sent = made.value.request.post_data_json
            assert sent["provision"] == {"name": "research", "backend": "vps", "role": "standalone", "cwd": str(tmp_path / "work"),
                                         "notes": "a second board for long studies", "size": "medium"}, sent
            expect(page.locator("#nb")).to_be_hidden()

            # 2: threads again, with the search box and the tags filter inline in the action bar
            page.keyboard.press("2")
            expect(page.locator("#view-threads")).to_have_attribute("aria-pressed", "true")
            expect(page.locator(".table-container")).to_be_visible()
            expect(page.locator("#filter-bar")).to_be_hidden()
            finder = page.locator("#finder").bounding_box()
            tabs = page.locator(".threads-tabs").bounding_box()
            assert abs((finder["y"] + finder["height"] / 2) - (tabs["y"] + tabs["height"] / 2)) < 24, (finder, tabs)
            page.locator("#thread-search").fill("inbox")
            assert [t for t in _visible_rows(page) if t != "ORCH"] == ["T72"]
            page.keyboard.press("3")   # typing in the search box never switches the view
            expect(page.locator("#thread-search")).to_have_value("inbox3")
            page.locator("#thread-search").fill("")
            page.evaluate("document.activeElement.blur()")

            # 3: stats; ",": the settings app, opened by the bottom icon of the bar
            page.keyboard.press("3")
            expect(page.locator("#dash")).to_be_visible()
            expect(page.locator("#dash-open")).to_have_attribute("aria-pressed", "true")
            page.keyboard.press("2")
            expect(page.locator("#dash")).to_be_hidden()
            page.keyboard.press(",")
            # settings is a canvas app in the workspace, not a dropdown: "," opens it, "," again goes back to the threads
            expect(page.locator("#who")).to_be_visible()
            expect(page.locator("#menu-btn")).to_have_attribute("aria-pressed", "true")
            assert page.locator("#board-menu[role=menu], dialog[open]").count() == 0
            workspace = page.locator(".workspace").bounding_box()
            app = page.locator("#who").bounding_box()
            assert app["x"] >= workspace["x"] - 1 and app["x"] + app["width"] <= workspace["x"] + workspace["width"] + 1, (app, workspace)
            page.keyboard.press(",")
            expect(page.locator("#who")).to_be_hidden()
            _no_overflow(page, 1440)

            # deep app links: #app/<app>/<tab> (or #<app>/<tab>) opens a canvas app straight on a tab, no pop-up
            def strips():
                return page.evaluate("[...document.querySelectorAll('.toolbar .tabs, #who .tabs')].filter(e=>e.offsetParent).map(e=>[...e.classList].find(c=>/^(threads|boards|stats|settings)-tabs$/.test(c)))")
            page.goto("/#app/stats/latency")
            expect(page.locator('.stats-tabs [data-stab-go="latency"]')).to_have_attribute("aria-selected", "true")
            expect(page.locator("#dash-open")).to_have_attribute("aria-pressed", "true")
            assert strips() == ["stats-tabs"], strips()
            page.goto("/#app/stats/morning-report")
            expect(page.locator("#dash-morning")).to_be_visible()
            page.goto("/#app/settings/appearance")
            expect(page.locator("#who")).to_be_visible()
            expect(page.locator('[data-settings-tab="appearance"]')).to_have_attribute("aria-selected", "true")
            expect(page.locator("#theme-toggle")).to_be_visible()
            assert strips() == ["settings-tabs"], strips()
            assert page.locator("dialog[open]").count() == 0
            page.goto("/#app/boards/all")
            expect(page.locator("#boards-row .board-card")).to_have_count(1)
            assert strips() == ["boards-tabs"], strips()
            page.goto("/#threads/done")
            expect(page.locator('.threads-tabs [data-f="done"]')).to_have_attribute("aria-selected", "true")
            assert strips() == ["threads-tabs"], strips()
            # the short form lands on the canonical link; a link followed from a chat opens its app too
            assert page.evaluate("location.hash") == "#app/threads/done"
            page.evaluate("location.hash = 'app/stats/quality'")
            expect(page.locator('.stats-tabs [data-stab-go="quality"]')).to_have_attribute("aria-selected", "true")
            page.screenshot(path=OUT / "bridge-deeplink-stats-1440.png", animations="disabled")
            _no_overflow(page, 1440)
        finally:
            browser.close()
    assert errors == [], errors


def test_hairline_bridge_phone_seam_strip(tmp_path):
    OUT.mkdir(parents=True, exist_ok=True)
    _seed(tmp_path)
    with server(tmp_path, claude=tmp_path / "absent-claude") as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        errors: list[str] = []
        try:
            page = browser.new_page(base_url=url, viewport={"width": 390, "height": 844}, has_touch=True)
            _watch(page, errors, "phone")
            page.goto("/#ORCH")
            expect(page.locator('#rows tr[data-t="T71"]')).to_be_attached(timeout=20000)
            bridge = page.locator("#bridge")
            panel = page.locator('.panel[data-anchor="supervisor"]').bounding_box()
            workspace = page.locator(".workspace").bounding_box()
            bb = bridge.bounding_box()
            # a horizontal seam strip between the chat panel and the workspace, icons shown (touch has no hover)
            assert bb["height"] <= 48 and bb["width"] > 300, bb
            assert panel["y"] + panel["height"] <= bb["y"] + 1 and bb["y"] + bb["height"] <= workspace["y"] + 1, (panel, bb, workspace)
            _icons_settle(page, 1)
            assert page.locator(".toolbar #dash-open, .toolbar #menu-btn").count() == 0
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            time.sleep(0.2)
            assert abs(bridge.bounding_box()["y"]) <= 1, "the strip stays at the top while the list scrolls"
            page.screenshot(path=OUT / "bridge-phone-sticky-390.png", animations="disabled")
            _no_overflow(page, 390)
            page.locator("#view-boards").tap()
            expect(page.locator("#boards-row .board-card")).to_have_count(1)
            expect(page.locator("#new-board")).to_be_visible()
            page.screenshot(path=OUT / "bridge-phone-boards-390.png", animations="disabled")
            _no_overflow(page, 390)
            page.locator("#view-threads").tap()
            expect(page.locator(".table-container")).to_be_visible()
            page.locator("#menu-btn").tap()
            expect(page.locator("#who")).to_be_visible()
            box = page.locator("#who").bounding_box()
            assert box["x"] >= 0 and box["x"] + box["width"] <= 390, box
            _no_overflow(page, 390)
        finally:
            browser.close()
    assert errors == [], errors
