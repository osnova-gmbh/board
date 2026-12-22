"""Real page, HTTP routes, disk and branch discovery. Only the GitHub transport is offline."""
import base64
import json
import os
import sys
import threading
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def test_file_reader(tmp_path, monkeypatch):
    monkeypatch.setenv("BOARD_PAGE_FROM_DISK", "1")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    monkeypatch.setenv("BOARD_DATA", str(tmp_path / "data"))
    for name in list(sys.modules):
        if name == "board" or name.startswith("board."):
            monkeypatch.delitem(sys.modules, name)
    from board import app, config, ghcalls, store, web
    assert config.DATA == tmp_path / "data"
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "local.md").write_text("# Local\n" + "line\n" * 150, encoding="utf-8")
    hostile = '# Branch\n<img src="https://bad.invalid/logo" onerror="alert(1)">\n<script>alert(2)</script>\n![x](https://bad.invalid/image) [run](javascript:alert(3))'
    (config.DATA / "own-branches").mkdir(parents=True, exist_ok=True)
    (config.DATA / "own-branches/T624.json").write_text('["feat/docs"]')

    def github(args, cwd, timeout):
        if "/git/trees/feat%2Fdocs?" in args[-1]:
            return 0, json.dumps({"tree": [{"mode": "100644", "type": "blob", "path": "docs/remote.md", "sha": "a"*40}]}), ""
        if "/git/blobs/" in args[-1]:
            return 0, json.dumps({"encoding": "base64", "content": base64.b64encode(hostile.encode()).decode()}), ""
        return 1, "", "offline"

    monkeypatch.setattr(ghcalls, "RUNNER", github)
    store.state["threads"]["T624"] = {"id":"T624", "title":"Reader", "driver":"board", "status":"need",
                                     "cwd":str(tmp_path), "cloudRepos":["o/r"]}
    answer = (r"See docs\local.md:100 and `docs\remote.md`. Missing docs\missing.md. "
              "[docs/local.md](https://example.org)\n```\ndocs\\local.md\n```")
    store.state["messages"].append({"thread":"T624", "id":"a", "text":"read", "state":"answered", "answer":answer,
                                    "summaryError":"offline", "at":store.now()})
    with app.Server(("127.0.0.1", 0), web.H) as server, sync_playwright() as pw:
        host = f"127.0.0.1:{server.server_port}"
        url = "http://" + host
        monkeypatch.setattr(web, "HOSTS", {host})
        monkeypatch.setattr(web, "ORIGINS", {url})
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        try:
            for width in (1280, 390):
                page = browser.new_page(viewport={"width":width, "height":760}, has_touch=width < 500)
                external = []
                page.on("request", lambda r, external=external: external.append(r.url) if "bad.invalid" in r.url else None)
                page.goto(url + "/#T624", wait_until="domcontentloaded")
                page.locator('[data-scr-open="T624"]').first.click()
                page.locator("#panel-view").click()
                chat = page.locator("#conv")
                local = chat.get_by_role("link", name=r"docs\local.md:100", exact=True)
                expect(local).to_be_visible()
                expect(chat.locator("pre [data-fpath],a [data-fpath]")).to_have_count(0)
                expect(chat.locator(".flink")).to_have_count(2)
                expect(chat).to_contain_text(r"docs\missing.md")
                expect(chat.locator('a[href="https://example.org"]')).to_have_count(1)
                before = chat.evaluate("e=>e.scrollTop")
                local.tap() if width < 500 else local.click()
                expect(page.locator(".fv-hit[data-n='100']")).to_be_in_viewport()
                page.locator("#fv-x").click()
                expect(local).to_be_focused()
                assert chat.evaluate("e=>e.scrollTop") == before
                chat.locator("code .flink").click()
                expect(page.locator("#fv-where")).to_contain_text("feat/docs")
                expect(page.locator(".fv-md h2")).to_have_text("Branch")
                expect(page.locator(".fv-md img,.fv-md script,.fv-md a,.fv-md iframe")).to_have_count(0)
                assert not external
                page.keyboard.press("Escape")
                expect(page.locator("#fv")).to_be_hidden()
                page.close()
        finally:
            browser.close()
            server.shutdown()


def test_file_reader_survives_redraw_and_out_of_order_responses(tmp_path, monkeypatch):
    """Cached file links stay clickable across live history redraws and stale /api/file replies never reopen #fv."""
    monkeypatch.setenv("BOARD_PAGE_FROM_DISK", "1")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    monkeypatch.setenv("BOARD_DATA", str(tmp_path / "data"))
    for name in list(sys.modules):
        if name == "board" or name.startswith("board."):
            monkeypatch.delitem(sys.modules, name)
    from board import app, config, ghcalls, store, web
    assert config.DATA == tmp_path / "data"
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "local.md").write_text("# Local\n" + "line\n" * 150, encoding="utf-8")
    hostile = '# Branch\n<img src="https://bad.invalid/logo" onerror="alert(1)">\n<script>alert(2)</script>\n![x](https://bad.invalid/image) [run](javascript:alert(3))'
    (config.DATA / "own-branches").mkdir(parents=True, exist_ok=True)
    (config.DATA / "own-branches/T624.json").write_text('["feat/docs"]')

    def github(args, cwd, timeout):
        if "/git/trees/feat%2Fdocs?" in args[-1]:
            return 0, json.dumps({"tree": [{"mode": "100644", "type": "blob", "path": "docs/remote.md", "sha": "a" * 40}]}), ""
        if "/git/blobs/" in args[-1]:
            return 0, json.dumps({"encoding": "base64", "content": base64.b64encode(hostile.encode()).decode()}), ""
        return 1, "", "offline"

    monkeypatch.setattr(ghcalls, "RUNNER", github)
    store.state["threads"]["T624"] = {"id": "T624", "title": "Reader", "driver": "board", "status": "need",
                                      "cwd": str(tmp_path), "cloudRepos": ["o/r"]}
    answer = "See docs/local.md:100 and `docs/remote.md`. Missing docs/missing.md."
    for idx in range(1, 4):
        store.state["messages"].append({"thread": "T624", "id": f"prev{idx}", "text": f"older {idx}",
                                        "state": "answered", "answer": f"Earlier reply {idx}", "summary": f"Earlier {idx}",
                                        "at": store.now()})
    store.state["messages"].append({"thread": "T624", "id": "a", "text": "read", "state": "answered", "answer": answer,
                                    "summaryError": "offline", "at": store.now()})

    store.flush()

    def wait_pending(page, pending):
        # A transport hold leaves the actual request intact. Unlike a handler
        # replacement, continuation below executes the production HTTP/DB path.
        import time
        deadline = time.monotonic() + 5
        while not pending and time.monotonic() < deadline:
            page.wait_for_timeout(20)
        assert pending, "the real history/file request was not observed"

    def release(pending):
        for route in list(pending):
            route.continue_()
        pending.clear()

    def history_transport(pending):
        def hold(route):
            pending.append(route)
        return hold

    def remote_transport(hold, pending):
        def forward(route):
            if hold[0] and "remote.md" in route.request.url:
                pending.append(route)
            else:
                route.continue_()
        return forward

    with app.Server(("127.0.0.1", 0), web.H) as server, sync_playwright() as pw:
        host = f"127.0.0.1:{server.server_port}"
        url = "http://" + host
        monkeypatch.setattr(web, "HOSTS", {host})
        monkeypatch.setattr(web, "ORIGINS", {url})
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        try:
            for width in (1280, 390):
                # 1. History completion while pointer is pressed on code .flink must not drop the click.
                page = browser.new_page(viewport={"width": width, "height": 760}, has_touch=width < 500)
                pending_history = []
                page.route("**/api/history?**", history_transport(pending_history))
                external = []
                page.on("request", lambda r, external=external: external.append(r.url) if "bad.invalid" in r.url else None)
                try:
                    page.goto(url + "/#T624", wait_until="domcontentloaded")
                    page.locator('[data-scr-open="T624"]').first.click()
                    page.locator("#panel-view").click()
                    chat = page.locator("#conv")
                    local = chat.locator('[data-fpath="docs/local.md:100"].flink')
                    expect(local).to_be_visible()
                    wait_pending(page, pending_history)
                    # A new browser's timed first-sight note changes panel height.
                    # Observe it before measuring the held press, so this scenario
                    # isolates the history redraw rather than unrelated onboarding.
                    expect(page.locator("#p-sub")).to_contain_text("the screens show each question")
                    local.tap() if width < 500 else local.click()
                    expect(page.locator(".fv-hit[data-n='100']")).to_be_in_viewport()
                    page.locator("#fv-x").click()
                    expect(local).to_be_focused()
                    page.wait_for_function("!history.state?.fv")
                    code_link = chat.locator("code .flink")
                    page.evaluate("document.fonts.ready")
                    code_link.scroll_into_view_if_needed()
                    expect(code_link).to_be_in_viewport()
                    box = code_link.bounding_box()
                    assert box is not None
                    assert page.evaluate("""b => document.elementFromPoint(b.x+b.width/2,b.y+b.height/2)
                        ?.closest('[data-fpath]')?.dataset.fpath""", box) == "docs/remote.md"
                    page.evaluate("""() => {
                        window.__convMutated = false;
                        new MutationObserver(() => { window.__convMutated = true; })
                            .observe(document.getElementById('conv'), {childList: true});
                    }""")
                    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                    page.mouse.down()
                    release(pending_history)
                    page.wait_for_timeout(300)
                    assert page.evaluate("() => window.__convMutated") is False
                    page.mouse.up()
                    expect(page.locator("#fv")).to_be_visible(timeout=30000)
                    expect(page.locator("#fv-where")).to_contain_text("feat/docs")
                    expect(page.locator(".fv-md h2")).to_have_text("Branch")
                    expect(page.locator(".fv-md img,.fv-md script,.fv-md a,.fv-md iframe")).to_have_count(0)
                    assert not external
                    expect(chat).to_contain_text("welcome to T624")
                    if output := os.getenv("BOARD_READER_SHOTS"):
                        folder = Path(output)
                        folder.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=folder / f"reader-real-transport-{width}.png")
                    page.keyboard.press("Escape")
                    expect(page.locator("#fv")).to_be_hidden()
                finally:
                    release(pending_history)
                    page.close()

                # 2. Synchronous hydration on redraw (no 60ms dead-link gap) and focus recovery across redraw.
                page = browser.new_page(viewport={"width": width, "height": 760}, has_touch=width < 500)
                pending_history = []
                page.route("**/api/history?**", history_transport(pending_history))
                pending_remote = []
                hold_remote = [False]

                page.route("**/api/file?**", remote_transport(hold_remote, pending_remote))
                try:
                    page.goto(url + "/#T624", wait_until="domcontentloaded")
                    page.locator('[data-scr-open="T624"]').first.click()
                    page.locator("#panel-view").click()
                    chat = page.locator("#conv")
                    local = chat.locator('[data-fpath="docs/local.md:100"].flink')
                    expect(local).to_be_visible()
                    wait_pending(page, pending_history)
                    # A new browser's timed first-sight note changes panel height.
                    # Observe it before measuring the held press, so this scenario
                    # isolates the history redraw rather than unrelated onboarding.
                    expect(page.locator("#p-sub")).to_contain_text("the screens show each question")
                    local.tap() if width < 500 else local.click()
                    expect(page.locator(".fv-hit[data-n='100']")).to_be_in_viewport()
                    page.evaluate("""() => {
                        window.__hydrated = null;
                        const conv = document.getElementById('conv');
                        new MutationObserver(() => {
                            const sp = conv.querySelector('code [data-fpath="docs/remote.md"]');
                            if (sp && window.__hydrated === null) {
                                window.__hydrated = {fok: sp.dataset.fok || null, hasFlink: sp.classList.contains('flink')};
                            }
                        }).observe(conv, {childList: true});
                    }""")
                    release(pending_history)
                    page.wait_for_function("() => window.__hydrated !== null", timeout=5000)
                    assert page.evaluate("() => window.__hydrated") == {"fok": "1", "hasFlink": True}
                    page.locator("#fv-x").click()
                    expect(chat.locator('[data-fpath="docs/local.md:100"].flink')).to_be_focused()

                    # 3. Stale slow /api/file response must not reopen #fv after a newer open/close.
                    hold_remote[0] = True
                    chat.locator("code .flink").click()
                    wait_pending(page, pending_remote)
                    chat.locator('[data-fpath="docs/local.md:100"].flink').click()
                    expect(page.locator("#fv-where")).to_contain_text("the thread's folder")
                    page.locator("#fv-x").click()
                    expect(page.locator("#fv")).to_be_hidden()
                    release(pending_remote)
                    page.wait_for_timeout(500)
                    expect(page.locator("#fv")).to_be_hidden()
                    expect(page.locator("#fv-where")).to_contain_text("the thread's folder")
                finally:
                    release(pending_history)
                    release(pending_remote)
                    page.close()
        finally:
            browser.close()
            server.shutdown()
