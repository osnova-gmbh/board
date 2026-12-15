"""Run with pytest tests/browser after playwright install chromium."""
import json
import os
import re
import socket
import statistics
import subprocess
import sys
import time
import warnings
from contextlib import contextmanager
from itertools import combinations
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))
from scale_state_500 import INTERNAL, PARENT, build

OUT = Path(os.getenv("BOARD_UAT_OUT", "uat-artifacts"))


@contextmanager
def server(data):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert port != 7820
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    env.update(BOARD_PORT=str(port), BOARD_DATA=str(data), BOARD_SETTINGS=str(data / "settings.json"),
               BOARD_AUTHORITY=str(data / "authority.md"), BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0",
               BOARD_NO_BROWSER="1", BOARD_PAGE_FROM_DISK="1", BOARD_POLICY="strict")
    (data / "settings.json").write_text(json.dumps({"ci_watch": False}), encoding="utf-8")
    log = data / "stderr.log"
    with log.open("wb") as err, subprocess.Popen([sys.executable, "-I", "server.py"], cwd=ROOT, env=env, stderr=err) as proc:
        try:
            deadline = time.monotonic() + 15
            while proc.poll() is None and time.monotonic() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                raise AssertionError(log.read_text())
            yield f"http://127.0.0.1:{port}", log
        finally:
            proc.terminate()
            proc.wait(timeout=5)
    check_log(log)


def check_log(log):
    content = log.read_text(errors="replace")
    assert "Traceback" not in content and "KeyError" not in content, content


def check_payload(page):
    response = page.request.get("/api/state", headers={"Accept-Encoding": "gzip"})
    assert response.status == 200 and response.headers["content-encoding"] == "gzip"
    size = int(response.headers["content-length"])
    assert size <= 350_000
    state = response.json()
    threads = state["threads"]
    done = {k for k, t in threads.items() if t["status"] == "done"}
    assert len(threads) == 547 and len(done) == 500
    assert any(threads[k].get("complete") and threads[k].get("needs") == "stale text" for k in done)
    assert not any(m["thread"] in done for m in state["messages"])
    assert not any(set(INTERNAL).intersection(t) for t in threads.values())

    assert page.request.get("/api/stats").status == 200
    start = time.perf_counter()
    response = page.request.get("/api/stats")
    elapsed = (time.perf_counter() - start) * 1000
    print(f"state gzip {size} bytes, warm stats {elapsed:.1f} ms")
    assert elapsed < 250 and response.status == 200
    stats = response.json()
    assert stats["buckets"] and stats["metrics"]
    metrics = stats["metrics"]
    for key in ("turnsPerThread", "tokensPerThread"):
        assert metrics["now"][key] > metrics["before"][key] > 0


def check_layout(page):
    for width, height in [(1440, 900), (390, 844), (970, 800), (1280, 800)]:
        page.set_viewport_size(dict(width=width, height=height))
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
        if height != 800:
            continue
        boxes = page.locator(".tabs button:visible").evaluate_all("els => els.map(el => el.getBoundingClientRect().toJSON())")
        assert len(boxes) >= 4
        assert max(b["bottom"] for b in boxes) - min(b["top"] for b in boxes) <= 52, boxes
        assert all(0 <= b["left"] < b["right"] <= width for b in boxes), boxes
        for a, b in combinations(boxes, 2):
            assert (a["right"] <= b["left"] or b["right"] <= a["left"] or
                    a["bottom"] <= b["top"] or b["bottom"] <= a["top"]), (a, b)


def check_threads(page, zombie):
    expect(page.locator('[data-t="T501"] .row-name')).to_contain_text(PARENT)
    toggle = page.locator("#panel-view")
    if toggle.get_attribute("data-view") == "chat":
        toggle.click()
    expect(toggle).to_have_attribute("data-view", "screens")
    toggle.click()
    pos = page.locator("#scr-pos")
    expect(pos).to_be_visible()
    feed = page.locator("#scr-feed")
    feed.press("Home")
    expect(pos).to_have_text(re.compile("^1 /"))
    assert pos.bounding_box()["height"] <= 26
    feed.press("ArrowRight")
    expect(pos).to_have_text(re.compile("^2 /"))
    feed.press("ArrowLeft")
    expect(pos).to_have_text(re.compile("^1 /"))
    toggle.click()
    page.locator('[data-f="done"]').click()
    rows = page.locator("#rows")
    expect(rows.locator("tr[data-t]:not(.orch)")).to_have_count(500)
    assert rows.locator(".pill").filter(has_text="complete").count() == 0
    assert "stale text" not in rows.text_content()
    assert rows.locator("tr:not(.orch) .row-wait").filter(has_text="you").count() == 0
    with page.expect_response("**/api/messages?thread=T1") as history:
        rows.locator('[data-t="T1"] .row-name').click()
    assert history.value.status == 200 and history.value.request.method == "GET"
    conv = page.locator("#conv")
    expect(conv).to_contain_text("Report T1/0 verified")
    page.locator('[data-f="need"]').click()
    rows.locator('[data-t="T546"] .row-name').click()
    expect(conv).to_contain_text(zombie["text"])
    expect(conv.locator(".message").filter(has_text=zombie["text"])).to_contain_text("stopped")
    # Startup repairs orphaned messages. Replay the pre-repair record through the
    # page's own listener as well, so the renderer's independent guard is exercised.
    page.evaluate("""msg => window.boardStream.dispatchEvent(new MessageEvent('message', {
        data: JSON.stringify({messages: {set: [{...msg, text: 'Original orphan'}]}})
    }))""", zombie)
    orphan = conv.locator(".message").filter(has_text="Original orphan")
    expect(orphan).to_contain_text("stopped")
    expect(orphan).not_to_contain_text("running since")


def check_controls(page):
    page.locator("#dash-open").click()
    grid = page.locator(".st-row")
    expect(grid).to_be_visible()
    expect(page.locator("#accept-done")).to_be_hidden()
    expect(grid).to_have_css("display", "grid")
    assert grid.evaluate("e => getComputedStyle(e).gridTemplateColumns.split(' ').length") == 3
    for label in ("turns per thread", "tokens per thread"):
        trend = grid.locator(".st-card").filter(has_text=label).locator(".st-trend.bad:not(.good)")
        expect(trend).to_contain_text("▲")
    page.locator("#dash-open").click()
    page.locator("#new-thread").click()
    expect(page.locator("#nt-runs")).to_be_visible()
    values = page.locator("#nt-runs option").evaluate_all("opts => opts.map(o => o.value)")
    assert {"codex", "antigravity", "cloud", "local", "opus", "sonnet", "haiku"} <= set(values)
    page.keyboard.press("Escape")


def check_push(page, url):
    row = page.locator('#rows [data-t="T509"]')
    expect(row).to_be_visible()
    origin = page.evaluate("performance.timeOrigin")
    page.evaluate("""() => boardStream.addEventListener('message', e => {
        if (JSON.parse(e.data).threads?.set?.T509?.status === 'done') window.receivedStatus = true;
    })""")
    response = page.request.post("/api/status", headers={"Origin": url}, data={"thread": "T509", "status": "done"})
    assert response.status == 200
    expect(row).to_have_count(0)
    expect(page.locator("#n-done")).to_have_text("501")
    assert page.evaluate("performance.timeOrigin") == origin
    assert page.evaluate("window.receivedStatus && boardStream.readyState === EventSource.OPEN")


def test_chat_selection_survives_pending_screen_scroll(tmp_path: Path) -> None:
    """A deck scroll settling after a row click must not redirect the conversation."""
    build(tmp_path)
    with server(tmp_path) as (url, _log), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        try:
            page = browser.new_page(base_url=url)
            page.clock.install(time=0)
            page.clock.pause_at(1000)
            page.goto("/")
            page.locator("#rows tr[data-t]").first.wait_for()
            expect(page.locator("#scr-pos")).to_be_visible()
            # Queue the deck's real scroll handler, then switch and select in one
            # task, before its 250 ms settle callback can run. Network stays real.
            with page.expect_response("**/api/messages?thread=T1") as history:
                page.evaluate("""() => {
                    document.getElementById('scr-feed').dispatchEvent(new Event('scroll'));
                    document.getElementById('panel-view').click();
                    document.querySelector('[data-f="done"]').click();
                    document.querySelector('[data-t="T1"] .row-name').click();
                }""")
            assert history.value.status == 200
            conv = page.locator("#conv")
            expect(conv).to_contain_text("Report T1/0 verified")
            page.locator("#msg").fill("Draft for T1")
            page.clock.fast_forward(300)
            expect(page.locator('#rows [aria-selected="true"]')).to_have_attribute("data-t", "T1")
            expect(page.locator("#msg")).to_have_attribute("placeholder", re.compile(r"^write to T1\b"))
            expect(page.locator("#msg")).to_have_value("Draft for T1")
            expect(conv).to_contain_text("Report T1/0 verified")
            expect(conv).not_to_contain_text("Report ORCH/")
        finally:
            browser.close()


def test_board(tmp_path):
    zombie = build(tmp_path)
    errors, timings = [], []
    record = os.getenv("BOARD_RECORD_UAT") == "1"
    with server(tmp_path) as (url, log), sync_playwright() as pw:
        env = os.environ.copy()
        if sys.platform == "linux":
            env.setdefault("FONTCONFIG_FILE", str(Path(__file__).with_name("fonts.conf")))
        browser = pw.chromium.launch(env=env, executable_path=os.getenv("BOARD_CHROMIUM"))
        for sample in range(3):
            ctx = browser.new_context(base_url=url, record_video_dir=OUT if record else None)
            page = ctx.new_page()
            page.set_default_timeout(6000)
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
            page.on("response", lambda r: errors.append((r.status, r.url)) if r.status >= 400 else None)
            # Observe the real connection, including the first frame before the app renders.
            page.add_init_script("""window.EventSource = class extends EventSource {
                constructor(...args) {
                    super(...args);
                    window.boardStream = this;
                    this.addEventListener('message', e => window.initialFrame = e.data, {once:true});
                }
            }""")
            try:
                start = time.perf_counter()
                response = page.goto("/", wait_until="domcontentloaded")
                page.locator("#rows tr[data-t]").first.wait_for()
                timings.append((time.perf_counter() - start) * 1000)
                assert response.status == 200
                redirect = response.request.redirected_from.response()
                assert redirect.status == 303 and redirect.url == url + "/" and redirect.headers["location"] == "/"
                assert any(c["name"].startswith("board_session_") for c in ctx.cookies())
                assert page.evaluate("boardStream.url") == url + "/api/events"
                frame = page.evaluate("initialFrame")
                assert json.loads(frame)["full"] is True
                size = len(frame.encode()) + len(b"data: \n\n")
                print(f"cold {timings[-1]:.1f} ms, SSE {size} bytes")
                assert size <= 1_500_000
                if sample == 2:
                    median = statistics.median(timings)
                    print(f"cold median {median:.1f} ms")
                    if median > 1000:
                        warnings.warn(f"cold median {median:.1f} ms (target <1500 ms)", stacklevel=1)
                    assert median < 1500 or (os.getenv("CI") and median <= 2500), timings
                    check_payload(page)
                    check_layout(page)
                    check_threads(page, zombie)
                    check_controls(page)
                    check_push(page, url)
                assert not errors
                check_log(log)
            except Exception:
                print(errors, log.read_text(errors="replace"))
                page.screenshot(path=OUT / f"failure-{sample}.png", full_page=True)
                raise
            finally:
                ctx.close()
        browser.close()
