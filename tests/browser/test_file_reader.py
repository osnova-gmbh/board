"""Real page, HTTP routes, disk and branch discovery. Only the GitHub transport is offline."""
import base64
import json
import os
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def test_file_reader(tmp_path, monkeypatch):
    monkeypatch.setenv("BOARD_PAGE_FROM_DISK", "1")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    monkeypatch.setenv("BOARD_DATA", str(tmp_path / "data"))
    for name in list(sys.modules):
        if name == "board" or name.startswith("board."):
            monkeypatch.delitem(sys.modules, name)
    from board import config, ghcalls, store, web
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
    answer = "See docs/local.md:100 and `docs/remote.md`. Missing docs/missing.md. [docs/local.md](https://example.org)\n```\ndocs/local.md\n```"
    store.state["messages"].append({"thread":"T624", "id":"a", "text":"read", "state":"answered", "answer":answer,
                                    "summaryError":"offline", "at":store.now()})
    with ThreadingHTTPServer(("127.0.0.1", 0), web.H) as server, sync_playwright() as pw:
        host = f"127.0.0.1:{server.server_port}"
        url = "http://" + host
        monkeypatch.setattr(web, "HOSTS", {host})
        monkeypatch.setattr(web, "ORIGINS", {url})
        threading.Thread(target=server.serve_forever, daemon=True).start()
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
                local = chat.locator('[data-fpath="docs/local.md:100"].flink')
                expect(local).to_be_visible()
                expect(chat.locator("pre [data-fpath],a [data-fpath],.flink[data-fpath='docs/missing.md']")).to_have_count(0)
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
