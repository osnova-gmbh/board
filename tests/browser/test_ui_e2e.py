"""Run with pytest tests/browser after playwright install chromium."""
import json
import os
import re
import socket
import statistics
import subprocess
import sys
import time
from contextlib import contextmanager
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
    assert response.status == 200
    stats = response.json()
    assert stats["buckets"] and stats["metrics"]
    metrics = stats["metrics"]
    for key in ("turnsPerThread", "tokensPerThread"):
        assert metrics["now"][key] > metrics["before"][key] > 0
    return size, elapsed


def capture(page, screenshots, filename, view):
    page.screenshot(path=OUT / filename, animations="disabled")
    screenshots.append({"path": filename, "viewport": page.viewport_size, "view": view})


def check_waiting_tabs(page, screenshots):
    # Compare real rendered membership and counts with the HTTP view, excluding pinned ORCH.
    state = page.request.get("/api/state").json()
    expected = {key: {tid for tid, t in state["threads"].items() if tid != "ORCH" and t["tab"] == key}
                for key in ("need", "working", "waiting", "done")}
    assert "T512" in expected["waiting"]
    resume = page.get_by_role("button", name="resume held", exact=True)
    expect(resume).to_be_hidden()
    expect(page.locator(".toolbar #resume-held")).to_have_count(0)
    assert expected["waiting"]
    assert page.locator(".tab").evaluate_all("els => els.map(el => el.dataset.f)") == ["need", "working", "waiting", "done", "all"]
    for key, tids in expected.items():
        page.locator(f'[data-f="{key}"]').click()
        rows = page.locator("#rows tr[data-t]")
        assert rows.first.get_attribute("data-t") == "ORCH"
        assert set(rows.evaluate_all("els => els.map(el => el.dataset.t)")) == tids | {"ORCH"}
        expect(page.locator(f"#n-{key}")).to_have_text(str(len(tids)))
        if key == "waiting":
            expect(resume).to_be_visible()
            capture(page, screenshots, "09_desktop_1440_waiting.png", "waiting")
        else:
            expect(resume).to_be_hidden()
    total = sum(len(tids) for tids in expected.values())
    expect(page.locator("#n-all")).to_have_text(str(total))
    page.locator('[data-f="all"]').click()
    expect(page.locator("#rows tr[data-t]")).to_have_count(total + 1)
    page.locator('[data-f="waiting"]').click()
    sent = []

    def resume_boundary(route):
        # Observe the real UI command; release through HTTP while replacing only agent launch.
        body = route.request.post_data_json
        sent.append(body)
        response = page.request.post("/api/threads/release", headers={"Origin": route.request.headers["origin"]},
                                     data={"thread": body["thread"]})
        assert response.ok
        route.fulfill(json={"ok": True})

    page.route("**/api/send", resume_boundary)
    try:
        resume.click()
        expect(resume).to_be_hidden()
        assert sent == [{"thread": "T512", "text": "The hold is lifted: continue where you stopped."}]
        state = page.request.get("/api/state").json()
        assert "hold" not in state["threads"]["T512"]
    finally:
        page.unroute("**/api/send", resume_boundary)
    page.locator('[data-f="need"]').click()


def check_grouping(page, screenshots):
    toggle = page.locator("thead tr:first-child #group-batches")
    expect(toggle).to_have_count(1)
    expect(toggle).to_have_attribute("aria-label", "Group multi-thread batches")
    expect(page.locator(".toolbar #group-batches")).to_have_count(0)
    headers = page.locator("tr.batch-head")
    members = page.locator("tr.in-batch")
    rows = page.locator("#rows tr[data-t]")
    ids = "rows => rows.map(row => row.dataset.t)"
    flat = rows.evaluate_all(ids)
    assert headers.count() == members.count() == 0
    assert flat.index("T509") < flat.index("T508") < flat.index("T507")
    expect(toggle).to_have_attribute("aria-pressed", "false")
    toggle.click()
    expect(toggle).to_have_attribute("aria-pressed", "true")
    expect(headers).to_have_count(1)
    page.reload(wait_until="domcontentloaded")
    expect(toggle).to_have_attribute("aria-pressed", "true")
    expect(members).to_have_count(2)
    assert members.evaluate_all(ids) == ["T509", "T507"]
    expect(page.locator("tr.in-batch-last + tr")).to_have_attribute("data-t", "T508")
    headers.evaluate("header => header.scrollIntoView({block:'start'})")
    capture(page, screenshots, "08_desktop_1440_grouped.png", "grouped")
    headers.locator("button").click()
    expect(members).to_have_count(0)
    assert rows.evaluate_all(ids) == [tid for tid in flat if tid not in ("T509", "T507")]
    toggle.click()
    expect(toggle).to_have_attribute("aria-pressed", "false")
    assert headers.count() == members.count() == 0
    assert rows.evaluate_all(ids) == flat


def check_threads(page, zombie, screenshots):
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
    feed.press("ArrowRight")
    expect(pos).to_have_text(re.compile("^2 /"))
    capture(page, screenshots, "02_desktop_1440_screens.png", "screens")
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
    capture(page, screenshots, "03_desktop_1440_done_chat.png", "done chat")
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


def check_controls(page, screenshots):
    page.locator("#dash-open").click()
    grid = page.locator(".st-row")
    expect(grid).to_be_visible()
    expect(page.locator("#accept-done")).to_be_hidden()
    for label in ("turns per thread", "tokens per thread"):
        trend = grid.locator(".st-card").filter(has_text=label).locator(".st-trend.bad:not(.good)")
        expect(trend).to_contain_text("▲")
    capture(page, screenshots, "04_desktop_1440_stats.png", "stats")
    page.locator("#dash-open").click()
    expect(grid).to_be_hidden()
    page.locator("#new-thread").click()
    expect(page.locator("#nt-runs")).to_be_visible()
    values = page.locator("#nt-runs option").evaluate_all("opts => opts.map(o => o.value)")
    assert {"codex", "antigravity", "cloud", "local", "opus", "sonnet", "haiku"} <= set(values)
    capture(page, screenshots, "05_desktop_1440_new_thread.png", "new thread")
    page.keyboard.press("Escape")
    expect(page.locator("#nt-runs")).to_be_hidden()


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


def test_board(tmp_path):
    OUT.mkdir(parents=True, exist_ok=True)
    screenshots, videos = [], []
    desktop = {"width": 1440, "height": 900}
    zombie = build(tmp_path)
    path = tmp_path / "state.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    state["batches"] = {"b1": {"id": "b1", "topic": "Customer reports"}}
    threads = state["threads"]
    threads["T512"]["hold"] = {"by": "user", "why": "stop all agents", "stop": True}
    for tid in ("T509", "T507"):
        threads[tid]["batch"] = "b1"
    threads["T509"]["updated"], threads["T507"]["updated"] = threads["T507"]["updated"], threads["T509"]["updated"]
    path.write_text(json.dumps(state), encoding="utf-8")
    errors, timings = [], []
    record = os.getenv("BOARD_RECORD_UAT") == "1"
    with server(tmp_path) as (url, log), sync_playwright() as pw:
        env = os.environ.copy()
        if sys.platform == "linux":
            env.setdefault("FONTCONFIG_FILE", str(Path(__file__).with_name("fonts.conf")))
        browser = pw.chromium.launch(env=env, executable_path=os.getenv("BOARD_CHROMIUM"))
        for sample in range(3):
            final = sample == 2
            ctx = browser.new_context(base_url=url, viewport=desktop,
                                      record_video_dir=OUT / "videos" if final and record else None)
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
                if final:
                    median = statistics.median(timings)
                    print(f"cold median {median:.1f} ms")
                    state_size, warm = check_payload(page)
                    capture(page, screenshots, "01_desktop_1440_main.png", "main")
                    page.set_viewport_size({"width": 970, "height": 800})
                    capture(page, screenshots, "06_narrow_970_main.png", "main")
                    page.set_viewport_size({"width": 390, "height": 844})
                    capture(page, screenshots, "07_mobile_390_main.png", "main")
                    page.set_viewport_size(desktop)
                    check_waiting_tabs(page, screenshots)
                    check_grouping(page, screenshots)
                    check_threads(page, zombie, screenshots)
                    check_controls(page, screenshots)
                    check_push(page, url)
                assert not errors
                check_log(log)
            except Exception:
                print(errors, log.read_text(errors="replace"))
                page.screenshot(path=OUT / f"failure-{sample}.png", full_page=True)
                raise
            finally:
                ctx.close()
            if final and record:
                video = Path(page.video.path()).resolve()
                assert video.is_file()
                videos.append(video.relative_to(OUT.resolve()).as_posix())
        browser.close()
    assert not errors
    manifest = {
        "screenshots": sorted(screenshots, key=lambda shot: shot["path"]),
        "videos": videos,
        "timings_ms": {"cold_load_median": median, "stats_warm": warm},
        "payload_bytes": {"state_gzip": state_size, "initial_sse": size},
        "errors": errors,
    }
    (OUT / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
