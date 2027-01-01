"""Run with pytest tests/browser after playwright install chromium."""
import json
import os
import re
import socket
import sqlite3
import statistics
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from contextlib import ExitStack, closing, contextmanager
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import Any

import pytest

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))
from board.db import SqliteBoardStore
from scale_state_500 import INTERNAL, PARENT, build

OUT = Path(os.getenv("BOARD_UAT_OUT", "uat-artifacts"))


def open_appearance(page) -> None:
    """The theme toggle lives in the settings app's appearance tab, on the canvas."""
    if page.evaluate("document.body.dataset.mainView") != "settings":
        page.locator("#menu-btn").click()
    page.get_by_role("tab", name="appearance", exact=True).click()
    expect(page.locator("#theme-toggle")).to_be_visible()


def toggle_theme(page) -> None:
    """Switch the theme from settings -> appearance and come back to the threads."""
    open_appearance(page)
    page.locator("#theme-toggle").click()
    page.locator("#view-threads").click()
    expect(page.locator(".table-container")).to_be_visible()

def checkout_revision(root=ROOT):
    """Source archives can run the browser gate without Git metadata."""
    from board import config
    try:
        return subprocess.check_output(["git", *config.GIT_SAFE, "rev-parse", "HEAD"], cwd=root,
                                       text=True, stderr=subprocess.DEVNULL).strip() or "unknown"
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def test_manifest_revision_without_git_metadata(tmp_path):
    assert checkout_revision(tmp_path) == "unknown"


def _update_manifest(updater: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
    """Cross-process locked, atomic read-modify-write for OUT/manifest.json under pytest-xdist."""
    OUT.mkdir(parents=True, exist_ok=True)
    lock_path = OUT / ".manifest.lock"
    manifest_path = OUT / "manifest.json"
    with lock_path.open("a+b") as lock_file:
        if sys.platform == "win32":
            import msvcrt
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            manifest: dict[str, Any] = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
            updater(manifest)
            tmp = OUT / f"manifest.{os.getpid()}.tmp"
            tmp.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            os.replace(tmp, manifest_path)
            return manifest
        finally:
            if sys.platform == "win32":
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _merge_manifest_media(
    manifest: dict[str, Any],
    screenshots: Iterable[dict[str, Any]] = (),
    videos: Iterable[str] = (),
) -> None:
    shots = {shot["path"]: shot for shot in [*manifest.get("screenshots", []), *screenshots]}
    manifest["screenshots"] = sorted(shots.values(), key=lambda shot: shot["path"])
    if videos:
        manifest["videos"] = sorted(set([*manifest.get("videos", []), *videos]))


@contextmanager
def server(data, reset=True, *, settings=None, overrides=None, claude=None):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert port != 7820
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    from provider_environment import isolate_provider_discovery
    isolate_provider_discovery(env, data)
    env.update(BOARD_PORT=str(port), BOARD_DATA=str(data), BOARD_SETTINGS=str(data / "settings.json"),
               BOARD_AUTHORITY=str(data / "authority.md"), BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0",
               BOARD_NO_BROWSER="1", BOARD_PAGE_FROM_DISK="1", BOARD_POLICY=str(data / "policy.json"))
    if claude is not None:
        env["BOARD_CLAUDE"] = str(claude)
    env.update(overrides or {})
    if reset or not (data / "settings.json").exists():
        (data / "settings.json").write_text(json.dumps({"ci_watch": False, "settle_routine": False, **(settings or {})}), encoding="utf-8")
    if reset or not (data / "policy.json").exists():
        (data / "policy.json").write_text(json.dumps({"preset": "strict"}), encoding="utf-8")
    log = data / f"stderr-{port}-{time.monotonic_ns()}.log"
    with log.open("wb") as err, subprocess.Popen([sys.executable, "-I", "server.py"], cwd=ROOT, env=env, stderr=err) as proc:
        try:
            # Starting a process can take seconds on a busy or scanned machine; stop early only if the board dies.
            deadline = time.monotonic() + 60
            while proc.poll() is None and time.monotonic() < deadline:
                try:
                    # Binding precedes startup recovery. A TCP handshake alone
                    # cannot establish that the real request loop is serving.
                    with closing(HTTPConnection("127.0.0.1", port, timeout=1)) as ready:
                        ready.request("GET", "/api/health")
                        response = ready.getresponse()
                        body = response.read()
                        if response.status == 200:
                            health = json.loads(body)
                            assert health["ok"] and health["port"] == port, health
                            assert health["dataDir"] == data.name, health
                            break
                except (OSError, HTTPException):
                    time.sleep(0.05)
            else:
                raise AssertionError(log.read_text())
            yield f"http://127.0.0.1:{port}", log
        except BaseException as failure:
            try:
                with closing(HTTPConnection("127.0.0.1", port, timeout=2)) as health_probe:
                    health_probe.request("GET", "/api/health")
                    health_reply = health_probe.getresponse()
                    health_reply.read()
                    health_status = str(health_reply.status)
            except (OSError, HTTPException) as unavailable:
                health_status = f"{type(unavailable).__name__}: {unavailable}"
            err.flush()
            failure.add_note(f"Isolated server at failure: exit={proc.poll()!r}; health={health_status}; "
                             f"stderr={log.read_text(errors='replace')!r}")
            raise
        finally:
            proc.terminate()
            proc.wait(timeout=5)
    check_log(log)


def check_log(log):
    content = log.read_text(errors="replace")
    assert "Traceback" not in content and "KeyError" not in content, content


def wait_for_board_startup_passes(page):
    """Wait until the board's own start-up passes are done before reading a row order.

    A pass re-times the threads it handles: the watchdog surfaces a parked thread to Needs You by writing the
    question it asks and a new "updated", and the list is ordered by a thread's latest activity. A row order read
    while that pass is in flight races it - the surfaced rows jump to the top under the check (seen as T506 taking
    T546's place). Wait for the pass, then read: it runs once, so the order holds afterwards.
    """
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        threads = page.request.get("/api/state").json()["threads"].values()
        if all(t.get("needs") for t in threads if t.get("parked") and t.get("status") == "need"):
            return
        time.sleep(0.25)
    raise AssertionError("the board's start-up passes did not settle")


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
    assert elapsed < 1000
    assert stats["buckets"] and stats["metrics"]
    metrics = stats["metrics"]
    for key in ("turnsPerThread", "tokensPerThread"):
        assert metrics["now"][key] > metrics["before"][key] > 0
    return size, elapsed


def capture(page, screenshots, filename, view):
    if view in {"main", "waiting", "waiting mobile"}:
        page.locator(".toolbar").evaluate("el => el.scrollIntoView({block: 'start', behavior: 'instant'})")
    page.screenshot(path=OUT / filename, animations="disabled")
    screenshots.append({"path": filename, "viewport": page.viewport_size, "view": view})


def check_waiting_tabs(page, screenshots, data):
    # Compare real rendered membership and counts with the HTTP view, excluding pinned ORCH.
    state = page.request.get("/api/state").json()
    expected = {key: {tid for tid, t in state["threads"].items() if tid != "ORCH" and t["tab"] == key}
                for key in ("need", "working", "paused", "waiting", "done")}
    assert "T512" in expected["paused"]
    assert "T513" in expected["paused"]
    assert "T514" in expected["waiting"]
    expect(page.locator("table #resume-held")).to_have_count(0)
    expect(page.locator("#waiting-actions")).to_have_count(0)
    assert expected["waiting"]
    assert page.locator(".toolbar .threads-tabs .tab").evaluate_all("els => els.map(el => el.dataset.f)") == ["need", "working", "paused", "waiting", "done", "all"]
    for key, tids in expected.items():
        if key in ("done",):
            with page.expect_response("**/api/threads?tab=done"):
                page.locator(f'[data-f="{key}"]').click()
        else:
            page.locator(f'[data-f="{key}"]').click()
        rows = page.locator("#rows tr[data-t]")
        assert rows.first.get_attribute("data-t") == "ORCH"
        assert set(rows.evaluate_all("els => els.map(el => el.dataset.t)")) == tids | {"ORCH"}
        expect(page.locator(f"#n-{key}")).to_have_text(str(len(tids)))
        if key == "waiting":
            capture(page, screenshots, "11_desktop_1440_waiting.png", "waiting")
            desktop_viewport = page.viewport_size
            page.set_viewport_size({"width": 390, "height": 844})
            expect(page.locator('[data-f="waiting"]')).to_have_attribute("aria-selected", "true")
            assert set(rows.evaluate_all("els => els.map(el => el.dataset.t)")) == tids | {"ORCH"}
            capture(page, screenshots, "12_mobile_390_waiting.png", "waiting mobile")
            page.set_viewport_size(desktop_viewport)
    total = sum(len(tids) for tids in expected.values())
    expect(page.locator("#n-all")).to_have_text(str(total))
    page.locator('[data-f="all"]').click()
    expect(page.locator("#rows tr[data-t]")).to_have_count(total + 1)
    expect(page.locator("#accept-done")).to_be_hidden()
    page.locator('[data-f="need"]').click()
    page.locator("#menu-btn").click()
    expect(page.get_by_role("dialog", name="Settings", exact=True)).to_be_visible()
    page.get_by_role("tab", name="engines", exact=True).click()
    resume = page.get_by_role("button", name=re.compile(r"^Resume all held"))
    expect(resume).to_be_visible()
    # Resuming starts the lifted thread's run, so the answer can take longer than the page default on a loaded machine.
    with page.expect_response(lambda response: response.url.endswith("/api/resume-held") and response.request.method == "POST",
                              timeout=60000) as sent:
        resume.click()
    response = sent.value
    assert response.ok, response.text()
    assert response.json()["resumed"] == ["T512"]
    page.locator("#view-threads").click()
    state = page.request.get("/api/state").json()
    assert "hold" not in state["threads"]["T512"]
    assert state["threads"]["T513"]["hold"]["by"] == "orchestrator"
    # Wait for the real provider executable and background store writer, without
    # saving on the test's behalf or intercepting the production request.
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        saved = SqliteBoardStore(data / "board.db").read_state()
        calls = data / "provider/calls.jsonl"
        runs = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()] if calls.exists() else []
        if (saved["threads"]["T512"].get("runId")
                and any(call["kind"] == "run" and "The hold is lifted" in call["text"] for call in runs)):
            break
        time.sleep(0.05)
    else:
        raise AssertionError("resume did not launch a provider process and persist its actual HTTP admission")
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
    feed = page.locator("#scr-feed")
    feed.press("Home")
    expect(page.locator("#scr-actions")).to_have_attribute("data-key", feed.locator(".scr").first.get_attribute("data-key"))
    feed.press("ArrowRight")
    expect(page.locator("#scr-actions")).to_have_attribute("data-key", feed.locator(".scr").nth(1).get_attribute("data-key"))
    capture(page, screenshots, "02_desktop_1440_screens.png", "screens")
    feed.press("ArrowLeft")
    expect(page.locator("#scr-actions")).to_have_attribute("data-key", feed.locator(".scr").first.get_attribute("data-key"))
    toggle.click()
    page.locator('[data-f="done"]').click()
    rows = page.locator("#rows")
    expect(rows.locator("tr[data-t]:not(.orch)")).to_have_count(500)
    assert rows.locator(".pill").filter(has_text="complete").count() == 0
    assert "stale text" not in rows.text_content()
    assert rows.locator("tr:not(.orch) .row-wait").filter(has_text="you").count() == 0
    with page.expect_response("**/api/history?thread=T1") as history:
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


def stats_tab(page, name):
    """The stats keep each section on its own tab (overview, performance, quality, latency)."""
    page.locator(".stats-tabs").get_by_role("tab", name=name).click()
    expect(page.locator("#dash")).to_have_attribute("data-tab", name)


def check_controls(page, screenshots):
    page.locator("#dash-open").click()
    cards = page.locator(".sc-grid > details")
    expect(cards).to_have_count(4)
    expect(cards.first).to_contain_text("Power of the Swarm")
    expect(cards.first.locator("strong")).to_contain_text("delivered work (points a day)")
    expect(cards.nth(1)).to_contain_text("/thread")
    expect(cards.nth(1)).to_contain_text("/day")
    cost, green = cards.nth(2), cards.nth(3)
    expect(green.locator("strong")).to_have_text("80%")
    stats_tab(page, "performance")
    engines = page.locator('section.sc-engines[data-evidence="tokens"]')
    expect(engines).to_be_visible()
    expect(engines.locator("tbody tr").last).to_contain_text("Total")
    measures = page.locator('section.sc-measures[data-evidence="measures"]')
    expect(measures.locator("tbody tr")).to_have_count(9)
    for name in ("Decision engine", "Orchestrator", "Supervisors", "Owner", "Cost per clean merged PR", "Threads per day",
                 "Owner decisions per thread", "Refusals per start", "Card wait"):
        expect(measures).to_contain_text(name)
    expect(measures).to_contain_text("80%")
    measures.evaluate("el=>el.scrollIntoView({block:'start',behavior:'instant'})")
    capture(page, screenshots, "04_desktop_1440_measures.png", "stats measures")
    expect(engines.locator("thead th").nth(1)).to_have_attribute("aria-sort", "descending")   # most runs first by default
    engines.locator('[data-sc-sort="0"]').click()
    expect(engines.locator("thead th").first).to_have_attribute("aria-sort", "ascending")
    expect(engines.locator("tbody tr").last).to_contain_text("Total")
    expect(page.locator(".sc details[open]")).to_have_count(0)
    capture(page, screenshots, "04_desktop_1440_stats.png", "stats")
    stats_tab(page, "overview")
    cost.locator("summary").press("Enter")
    expect(cost.locator("p").first).to_contain_text("API-equivalent")
    expect(cost).to_contain_text("known USD $2.00", use_inner_text=True)
    expect(cost.locator("summary")).to_contain_text("merged PR", use_inner_text=True)
    expect(cost.locator("small")).to_have_text("-$3.00 vs previous")
    page.locator('[data-dash-period="day"]').click()
    expect(page.locator('[data-dash-period="day"]')).to_have_attribute("aria-pressed", "true")
    expect(cost).to_have_attribute("open", "")
    stats_tab(page, "quality")
    page.locator('[data-evidence="leading"] > summary').click()
    expect(page.locator('[data-evidence="leading"] tbody tr')).to_have_count(9)
    expect(page.locator('[data-evidence="leading"]')).to_contain_text("-2 min vs previous")
    stats_tab(page, "overview")
    desktop = page.viewport_size
    page.set_viewport_size({"width":390,"height":844})
    page.locator(".sc").evaluate("el=>el.scrollIntoView({block:'start',behavior:'instant'})")
    expect(cards.first).to_be_in_viewport()
    expect(cost).to_contain_text("API-equivalent", use_inner_text=True)
    assert page.locator(".sc").evaluate("el=>el.scrollWidth<=el.clientWidth")
    stats_tab(page, "performance")
    # the narrow-screen rule that hides the thread list's third column leaves the token table's Input column alone
    input_th = engines.locator("thead th").nth(2)
    expect(input_th).to_have_text("Input")
    engines.evaluate("el=>el.scrollIntoView({block:'start',behavior:'instant'})")
    expect(input_th).to_be_visible()
    expect(engines.locator("tbody tr").first.locator("td").nth(2)).to_be_visible()
    expect(engines.locator("tbody tr").last.locator("td").nth(2)).to_be_visible()
    capture(page, screenshots, "04_mobile_390_stats.png", "stats evidence")
    measures.evaluate("el=>el.scrollIntoView({block:'start',behavior:'instant'})")
    assert measures.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
    capture(page, screenshots, "04_mobile_390_measures.png", "stats measures")
    page.set_viewport_size(desktop)
    stats_tab(page, "overview")
    expect(green.locator("strong")).to_have_text("70%")
    stats_tab(page, "latency")
    page.locator('[data-evidence="cycle"] > summary').click()
    quota = page.locator('[data-evidence="quota"]')
    quota.locator("summary").click()
    cells = quota.locator("tbody tr").first.locator("td")
    expect(cells.nth(1)).to_contain_text("20 pp/day")
    expect(cells.nth(2)).to_contain_text("10 pp/day")
    expect(quota.locator("tbody tr").last).to_contain_text("Unavailable")
    quota.evaluate("el=>el.scrollIntoView({block:'center',behavior:'instant'})")
    capture(page, screenshots, "04_desktop_1440_quota.png", "quota comparison")
    stats_tab(page, "overview")
    page.locator("[data-sc-baseline]").select_option("legacy")
    stats_tab(page, "latency")
    expect(cells.nth(2)).to_have_text("Unavailable")
    stats_tab(page, "overview")
    expect(green).to_contain_text("Not comparable")
    page.locator('[data-dash-period="week"]').click()
    expect(page.locator('[data-dash-period="week"]')).to_have_attribute("aria-pressed", "true")
    stats_tab(page, "latency")
    expect(cells.nth(1)).to_contain_text("16.67 pp/day")
    page.locator('[data-evidence="cycle"] > summary').click()
    stats_tab(page, "overview")
    page.locator('[data-evidence="filters"] > summary').click()
    engine = page.locator('[data-dash-f="engine"]')
    engine.select_option(index=1)
    expect(page.locator(".sc > p")).to_contain_text("filtered")
    expect(page.locator("[data-sc-baseline]")).to_have_value("legacy")
    engine.select_option("")
    expect(page.locator(".sc > p")).not_to_contain_text("filtered")
    page.locator("[data-sc-baseline]").select_option("")
    expect(green).not_to_contain_text("Not comparable")
    stats_tab(page, "latency")
    for name in ("cycle", "wip"):
        page.locator(f'[data-evidence="{name}"] > summary').click()
    expect(page.locator('[data-evidence="tokens"] h3')).to_have_count(1)
    stats_tab(page, "performance")
    page.locator('[data-evidence="runs"] > summary').click()
    grid = page.locator(".st-row")
    expect(grid).to_be_visible()
    expect(page.locator("#group-batches")).to_be_hidden()
    expect(page.locator("#accept-done")).to_be_hidden()
    for label in ("turns per thread", "tokens per thread"):
        trend = grid.locator(".st-card").filter(has_text=label).locator(".st-trend.bad:not(.good)")
        expect(trend).to_contain_text("▲")
    page.locator("#dash-open").click()
    expect(grid).to_be_hidden()
    page.locator("#new-thread").click()
    expect(page.locator("#nt-runs")).to_be_visible()
    values = page.locator("#nt-runs option").evaluate_all("opts => opts.map(o => o.value)")
    assert {"codex", "antigravity", "cloud", "local", "opus", "sonnet", "haiku"} <= set(values)
    capture(page, screenshots, "05_desktop_1440_new_thread.png", "new thread")
    page.keyboard.press("Escape")
    expect(page.locator("#nt-runs")).to_be_hidden()


def check_accept(page, screenshots):
    row = page.locator('#rows [data-t="T505"]')
    row.locator('.row-name').click()
    accept = row.locator('.accept-button')
    expect(accept).to_have_text("accept")
    # Only the toolbar's bulk accept is orange; a row's accept is the standard green primary button.
    expect(accept).to_have_css("background-color", "rgb(59, 89, 72)")
    with page.expect_response("**/api/status") as response:
        accept.click()
    assert response.value.status == 200
    expect(row).to_have_count(0)
    batch = page.locator("#accept-done")
    expect(batch).to_have_text("accept (7)")
    with page.expect_response("**/api/accept-done") as response:
        batch.click()
    assert response.value.status == 200
    expect(batch).to_have_text("accept")
    expect(batch).to_be_disabled()
    expect(page.locator("#n-done")).to_have_text("509")
    capture(page, screenshots, "10_accept_disabled.png", "accepted")


def check_accept_layout(page):
    button = page.locator("#accept-done")
    button.scroll_into_view_if_needed()
    expect(button).to_have_text("accept (8)")
    expect(button).to_have_css("background-color", "rgb(173, 92, 58)")
    bounds = button.bounding_box()
    # the toolbar carries no theme or menu button any more: accept sits before the finder and new thread
    menu = page.locator(".toolbar .threads-tabs").bounding_box()
    finder = page.locator("#finder").bounding_box()
    sibling = page.locator("#new-thread").bounding_box()
    vw = page.viewport_size["width"]
    assert abs(bounds["height"] - sibling["height"]) < 1, (bounds, sibling)
    if vw > 820:
        assert bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= finder["x"]
        assert abs(bounds["y"] + bounds["height"] / 2 - sibling["y"] - sibling["height"] / 2) < 12
    else:
        # Option A mobile: row 2 action bar pins the contextual button right, aligned with new thread and always visible
        assert bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= vw + 1
        assert abs(bounds["y"] + bounds["height"] / 2 - sibling["y"] - sibling["height"] / 2) < 4
        assert bounds["y"] >= menu["y"] + menu["height"] - 2
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def check_push(page, url):
    row = page.locator('#rows [data-t="T509"]')
    expect(row).to_be_visible()
    origin = page.evaluate("performance.timeOrigin")
    page.evaluate("""() => boardStream.addEventListener('message', e => {
        const msg = JSON.parse(e.data);
        if (msg.threads?.set?.T509?.status === 'done'
            || (msg.threads?.del?.includes('T509') && msg.tabCounts?.done === 501)) {
            window.receivedStatus = true;
        }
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
    (tmp_path/"baselines").mkdir(exist_ok=True)
    (tmp_path/"baselines"/"legacy.json").write_text(json.dumps({"name":"Earlier method"}))
    now = time.time()
    with (tmp_path/"quality.jsonl").open("a") as out:
        for hours, used in ((42, .1), (30, .15), (18, .25), (6, .35)):
            print(json.dumps(dict(schema=2, eventId=f"quota-{hours}", source="fixture", metric="quota",
                                  provider="Claude", pool="weekly", used=used, observedAt=now, at=now-hours*3600,
                                  start=now-3*86400, reset=now+4*86400)), file=out)
        for i, usd in enumerate((2, 5)):
            merged = now - (2 + 7*i)*86400
            common = dict(schema=2, source="fixture", observedAt=now, eligible=True, repo="o/r", pr=i+1)
            for event in (
                dict(metric="merge", at=merged, allocationComplete=True, hotfixThrough=merged+86400),
                dict(metric="allocation", at=merged-1, weight=1, basis="api", priceSource="fixture", callId=str(i), usd=usd),
                dict(metric="coldLoadMs", at=now-3600-i*86400, value=60000+i*120000),
            ):
                print(json.dumps(dict(common, **event, eventId=event["metric"]+str(i))), file=out)
        for i, n in enumerate((7, 9)):
            print(json.dumps(dict(schema=2, eventId=str(i), source="fixture", metric="firstPassGreenRate",
                                  eligible=True, numerator=n, denominator=10, observedAt=now, at=now-3600-i*86400)), file=out)
    path = tmp_path / "state.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    state["batches"] = {"b1": {"id": "b1", "topic": "Customer reports"}}
    threads = state["threads"]
    work = tmp_path / "work"
    work.mkdir()
    threads["T512"].update(cwd=str(work), engine="claude", kind="probe", probeDone=True, title="Validate migration 512 against the archived reports")
    threads["T512"]["hold"] = {"by": "orchestrator", "why": "waits for the judge"}      # a flow hold: bulk resume lifts it
    threads["T513"]["hold"] = {"by": "orchestrator", "why": "keep this cloud thread held", "stop": True}
    threads["T514"]["waitFor"] = {"text": "it is 01 Jan 2099, 00:00", "conds": [{"at": "2099-01-01T00:00:00Z"}],
                                  "set": threads["T514"]["updated"]}
    for tid in ("T509", "T507"):
        threads[tid]["batch"] = "b1"
    threads["T509"]["updated"], threads["T507"]["updated"] = threads["T507"]["updated"], threads["T509"]["updated"]
    path.write_text(json.dumps(state), encoding="utf-8")
    errors, timings, samples = [], [], []
    record = os.getenv("BOARD_RECORD_UAT") == "1"
    from continuity.stand_in import make_claude
    ctl = tmp_path / "provider.json"
    ctl.write_text(json.dumps({"dir": str(tmp_path / "provider")}), encoding="utf-8")
    with server(tmp_path, claude=make_claude(tmp_path / "bin"),
                overrides={"FAKE_CLAUDE_CTL": str(ctl)}) as (url, log), sync_playwright() as pw:
        env = os.environ.copy()
        if sys.platform == "linux":
            env.setdefault("FONTCONFIG_FILE", str(Path(__file__).with_name("fonts.conf")))
        browser = pw.chromium.launch(env=env, executable_path=os.getenv("BOARD_CHROMIUM"))
        for sample in range(3):
            final = sample == 2
            ctx = browser.new_context(base_url=url, viewport=desktop,
                                      record_video_dir=OUT / "videos" if final and record else None)
            page = ctx.new_page()
            # No cold-load limit is asserted here, only that the page loads; a busy machine can take longer than 6 s.
            page.set_default_timeout(30000)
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
                samples.append(dict(metric="coldLoadMs", source="Playwright", eventId=f"{time.time_ns()}-{sample}",
                                    fixture="scale-500-v1", browser=browser.version, device="desktop-1440",
                                    commit=os.getenv("GITHUB_SHA"), at=time.time(), value=timings[-1]))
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
                    wait_for_board_startup_passes(page)
                    state_size, warm = check_payload(page)
                    check_accept_layout(page)
                    capture(page, screenshots, "01_desktop_1440_main.png", "main")
                    page.set_viewport_size({"width": 1280, "height": 900})
                    check_accept_layout(page)
                    capture(page, screenshots, "09_desktop_1280_main.png", "main")
                    page.set_viewport_size({"width": 970, "height": 800})
                    check_accept_layout(page)
                    capture(page, screenshots, "06_narrow_970_main.png", "main")
                    page.set_viewport_size({"width": 390, "height": 844})
                    check_accept_layout(page)
                    capture(page, screenshots, "07_mobile_390_main.png", "main")
                    page.set_viewport_size(desktop)
                    check_waiting_tabs(page, screenshots, tmp_path)
                    check_grouping(page, screenshots)
                    check_threads(page, zombie, screenshots)
                    check_controls(page, screenshots)
                    check_push(page, url)
                    check_accept(page, screenshots)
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
    events = [json.loads(line) for line in (tmp_path/"quality.jsonl").read_text().splitlines()]
    accepted = {e["thread"]: e["route"] for e in events if e["metric"] == "thread-accepted-done"}
    assert accepted["T505"] == "single" and "bulk" in accepted.values() and "T509" not in accepted
    assert not any(e["metric"] in ("statsLatencyMs", "ssePayloadKB") for e in events)
    events = [json.loads(line) for path in (tmp_path/"stats-live").glob("*.jsonl") for line in path.read_text().splitlines()]
    assert any(e["metric"] == "ssePayloadKB" and e["value"] > 0 for e in events)
    assert any(e["metric"] == "statsLatencyMs" and e["phase"] == "warm" for e in events)
    (OUT / "cold-load.jsonl").write_text("".join(json.dumps(s)+"\n" for s in samples), encoding="utf-8")
    def _save_board_manifest(manifest: dict[str, Any]) -> None:
        _merge_manifest_media(manifest, screenshots=screenshots, videos=videos)
        manifest["timings_ms"] = {"cold_load_samples": timings, "cold_load_median": median, "stats_warm": warm}
        manifest["payload_bytes"] = {"state_gzip": state_size, "initial_sse": size}
        manifest["errors"] = errors

    _update_manifest(_save_board_manifest)


@pytest.mark.parametrize("damage", ["readable", "torn", "empty"])
def test_user_can_abandon_local_cloud_request_from_page_control(tmp_path, damage):
    import hashlib
    build(tmp_path)
    path = tmp_path / "state.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    thread = state["threads"]["T509"]
    thread.update(cloud=True, cloudProvider="codex", cloudSid="remote", cloudPick="saved-model",
                  cloudModel="saved-model", cloudEnv="saved-env", cloudSessionEnv="saved-env",
                  run="idle", runId="r1", status="need", cwd=str(tmp_path))
    thread["hold"] = {"by": "user", "why": "wait for my decision", "at": thread["updated"], "stop": True}
    state["messages"].append({"id": "queued-native-work", "thread": "T509", "state": "queued", "text": "work",
                              "at": thread["updated"]})
    state["messages"].append({"id": "native-request", "thread": "T509", "state": "failed", "text": "work",
                              "answer": "native stream disconnected", "at": thread["updated"]})
    path.write_text(json.dumps(state), encoding="utf-8")
    cfg = {"thread": "T509", "message": "native-request", "run": "r1", "session": "remote",
           "model": "saved-model", "environment": "saved-env",
           "request_guard": str(tmp_path / "cloud-requests" / hashlib.sha256(b"T509").hexdigest())}
    child = subprocess.run([sys.executable, "-c", "import json,sys; from board import cloudturns; cloudturns.claim(json.loads(sys.argv[1]))",
                            json.dumps(cfg)], cwd=ROOT, env={**os.environ, "BOARD_DATA": str(tmp_path)},
                           capture_output=True, text=True, timeout=15)
    assert child.returncode == 0, child.stderr
    guard = Path(cfg["request_guard"])
    assert not (guard / "request.json").exists()
    th = hashlib.sha256(b"T509").hexdigest()
    db_store = SqliteBoardStore(tmp_path / "board.db")
    guard_row = db_store.get_active_cloud_guard(th)
    assert guard_row is not None
    record = json.loads(guard_row["payload_json"])
    launch = tmp_path / "runs" / "T509-r1"
    launch.mkdir(parents=True, exist_ok=True)
    native = {**cfg, "codex": "unused", "standalone": False, "cwd": str(tmp_path), "text": "work",
              "stop_file": str(launch / "stop")}
    (launch / "run.json").write_text(json.dumps(native), encoding="utf-8")
    (tmp_path / "logs").mkdir(exist_ok=True)
    log_path = tmp_path / "logs" / "T509-r1.jsonl"
    log_path.write_text("")
    thread.update(pid=record["watcher_pid"], log=str(log_path))
    path.write_text(json.dumps(state), encoding="utf-8")
    if damage in ("torn", "empty"):
        import sqlite3
        with sqlite3.connect(tmp_path / "board.db") as con:
            con.execute(
                "UPDATE runs SET payload_json=? WHERE thread_hash=? AND kind='guard' AND state='active'",
                ("{" if damage == "torn" else "", th),
            )
    with server(tmp_path) as (url, _log), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        context = browser.new_context()
        page = context.new_page()
        page.goto(url)
        body = {"thread": "T509", "run": "r1", "reason": "abandon local collection; remote state is unknown",
                "acknowledge_remote_unknown": True}
        anonymous = pw.request.new_context()
        denied = anonymous.post(url + "/api/threads/cloud-request/abandon", data={**body, "source": "user"},
                                headers={"Origin": url})
        assert denied.status == 403
        anonymous.dispose()
        stale = context.request.post(url + "/api/threads/cloud-request/abandon", data={**body, "run": "stale"},
                                     headers={"Origin": url})
        assert stale.status == 409 and db_store.has_active_cloud_guard(th)
        page.locator('[data-f="paused"]').click()
        page.locator('tr[data-t="T509"]').click(button="right")
        control = page.get_by_role("menuitem", name="abandon local cloud wait", exact=True)
        expect(control).to_be_visible()
        dialogs = []
        def confirm_abandon(dialog):
            dialogs.append(dialog.type)
            dialog.accept("explicit browser decision") if dialog.type == "prompt" else dialog.accept()
        page.on("dialog", confirm_abandon)
        with page.expect_response(lambda response: response.url.endswith("/api/threads/cloud-request/abandon") and response.request.method == "POST") as response:
            control.click()
        outcome = response.value
        assert outcome.status == 200 and outcome.json()["submitted"] is False
        assert outcome.json()["remote_status"] == "unknown" and outcome.json()["held"] is True
        assert dialogs == ["prompt", "confirm"]
        saved = SqliteBoardStore(tmp_path / "board.db").read_state()
        assert saved is not None
        assert saved["threads"]["T509"]["hold"]["stop"] is True
        assert saved["threads"]["T509"]["hold"]["why"] == "wait for my decision"
        assert next(m for m in saved["messages"] if m["id"] == "queued-native-work")["state"] == "stopped"
        assert saved["threads"]["T509"]["cloudSid"] == "remote"
        assert not db_store.has_active_cloud_guard(th)
        assert not (tmp_path / "cloud-requests").exists()
        run_row = db_store.get_cloud_run_record(th, hashlib.sha256(b"r1").hexdigest())
        assert run_row is not None and run_row["state"] == "abandoned" and run_row["released_at"]
        assert json.loads(run_row["payload_json"])["remote_status"] == "unknown"
        assert log_path.read_text() == ""
        context.close()
        browser.close()


@pytest.mark.parametrize("viewport_width", [1440, 390])
def test_settings_four_tabs_persist(tmp_path, viewport_width):
    OUT.mkdir(parents=True, exist_ok=True)
    screenshots = []
    # The storage report below inventories the temp folder of the process that serves it. Give the board its own empty
    # one: a shared system temp folder can hold thousands of leftover test folders and turn the request into a long scan.
    os_temp = tmp_path / "os-temp"
    os_temp.mkdir()
    with server(tmp_path, overrides={"TEMP": str(os_temp), "TMP": str(os_temp), "TMPDIR": str(os_temp)}) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        context = browser.new_context(viewport={"width": viewport_width, "height": 1000 if viewport_width == 1440 else 844},
                                      record_video_dir=OUT / "settings-videos")
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))

        def open_settings():
            policy_reads = []
            def read_policy(r):
                if r.method == "GET" and r.url.endswith("/api/policy"):
                    policy_reads.append(r.url)
            page.on("request", read_policy)
            # Settings open on the canvas after all three live reads, each bounded by the
            # shipped page's 15-second request deadline. Observe the actual
            # responses rather than racing that contract with a five-second poll.
            with ExitStack() as pending:
                reads = [pending.enter_context(page.expect_response(
                    lambda r, endpoint=endpoint: r.request.method == "GET" and r.url.endswith(endpoint),
                    timeout=15000)) for endpoint in ("/api/run-settings", "/api/usage", "/api/policy")]
                page.locator("#menu-btn").click()
            for read in reads:
                assert read.value.ok, (read.value.url, read.value.status)
            expect(page.get_by_role("dialog", name="Settings", exact=True)).to_be_visible(timeout=5000)
            # no pop-up and no dropdown: the board's own actions sit in the general tab, the theme in appearance
            assert page.evaluate("document.getElementById('who').matches(':modal')") is False
            expect(page.get_by_role("button", name="restart board (same code)", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="stop all agents", exact=True)).to_be_visible()
            expect(page.locator(".toolbar .threads-tabs")).to_be_hidden()
            page.get_by_role("tab", name="engines", exact=True).click()
            page.remove_listener("request", read_policy)
            assert len(policy_reads) == 1

        page.goto(url)
        open_settings()
        expect(page.locator("#settings-local-count")).to_have_text("0 active local runs on this PC")
        expect(page.locator("#settings-runs-note")).to_contain_text("subscription cloud")
        page.get_by_label("Primary engine", exact=True).select_option("antigravity")
        expect(page.get_by_label("Work failover order", exact=True)).to_have_value("antigravity → codex → claude → pi")
        page.get_by_label("Local concurrency cap", exact=True).fill("7")
        page.get_by_label("Antigravity cloud project", exact=True).fill("board-t669")
        expect(page.get_by_label("Trunk reconcile interval (minutes; 0 = off)", exact=True)).to_have_value("15")
        expect(page.get_by_label("PR sweep unqueued threshold (minutes)", exact=True)).to_have_value("10")
        expect(page.get_by_label("PR sweep stale threshold (hours)", exact=True)).to_have_value("24")
        page.get_by_label("Trunk reconcile interval (minutes; 0 = off)", exact=True).fill("25")
        page.get_by_label("PR sweep unqueued threshold (minutes)", exact=True).fill("5")
        page.get_by_label("PR sweep stale threshold (hours)", exact=True).fill("48")
        page.get_by_role("tab", name="engines", exact=True).click()
        page.get_by_label("Reviewer routing", exact=True).select_option("matrix")
        routes = page.locator(".settings-route")
        routes.nth(0).get_by_label("From engine", exact=True).select_option("claude")
        routes.nth(0).get_by_label("To engine", exact=True).select_option("codex")
        routes.nth(1).get_by_label("From engine", exact=True).select_option("codex")
        routes.nth(1).get_by_label("To engine", exact=True).select_option("antigravity")
        page.get_by_role("tab", name="engines", exact=True).click()
        page.get_by_label("Pi per-thread cap (USD)", exact=True).fill("6")
        page.get_by_label("Pi per-day cap (USD)", exact=True).fill("21")
        page.get_by_label("Low-disk warning threshold (GB)", exact=True).fill("20")
        page.get_by_label("Merged worktree cleanup age (hours)", exact=True).fill("36")
        page.locator('[data-preset=".env*"]').click()
        page.get_by_label("Test a path against your rules", exact=True).fill("/repo/.env.local")
        expect(page.locator("#settings-path-result")).to_have_text("Protected by **/.env*")
        page.get_by_role("tab", name="general", exact=True).click()
        # Real repository CRUD, visible error feedback, and focused mobile geometry.
        repo_input = page.get_by_label("repository (owner/name)", exact=True)
        repo_input.fill("not a repository")
        page.locator("[data-who-rule-add]").click()
        expect(page.locator("#settings-status")).to_contain_text("a repository is owner/name")
        expect(page.locator("#settings-status")).to_be_in_viewport()
        capture(page, screenshots, f"settings-{viewport_width}-repository-error.png", "Settings: visible repository error")
        repo_input.fill("t669-verification/disposable")
        page.get_by_label("note for the new rule", exact=True).fill("real browser trial")
        page.locator("[data-who-rule-add]").click()
        expect(page.locator(".who-rule .who-title")).to_contain_text("t669-verification/disposable")
        page.locator("[data-who-rule-add]").focus()
        page.locator("[data-who-rule-add]").scroll_into_view_if_needed()
        assert page.locator(".settings-content").evaluate("el => el.scrollWidth <= el.clientWidth && el.scrollLeft === 0")
        assert page.locator("#who-body").evaluate("el => el.scrollWidth <= el.clientWidth")
        page.locator("[data-who-rule-step]").click()
        expect(page.locator("#settings-status")).to_contain_text("a rule allows one step at least")
        expect(page.locator("#settings-status")).to_be_in_viewport()
        expect(page.locator("[data-who-rule-step]")).to_be_checked()
        note = page.get_by_label("note for t669-verification/disposable", exact=True)
        note.fill("persists after reload and restart")
        note.press("Enter")
        expect(page.locator("#who-body [data-dirty]")).to_have_count(0, timeout=30000)
        expect(page.locator("#settings-status")).to_contain_text("saved")
        expect(page.locator("#who-foot")).not_to_contain_text("saved")
        capture(page, screenshots, f"settings-{viewport_width}-repository.png", "Settings: repository controls")
        assert page.request.get(url + "/api/policy").json()["repo_rules"][0]["note"] == "persists after reload and restart"
        page.evaluate("document.fonts.ready")
        for family in ("DM Sans", "JetBrains Mono", "Newsreader"):
            assert page.evaluate("family => document.fonts.check('14px \"' + family + '\"')", family)
        assert page.locator("body").evaluate("el => getComputedStyle(el).fontFamily").startswith('"DM Sans"')
        page.get_by_label("soon notification delay (seconds)", exact=True).fill("120")
        page.get_by_label("the name of a production system", exact=True).fill("t669-production")
        page.locator("[data-who-name-add]").click()
        # The footer already says "saved ✓" from the note saved above, so it cannot show that this save finished. The panel
        # is drawn again only when every request is in: then the name is listed.
        expect(page.locator("#who-body")).to_contain_text("t669-production", timeout=30000)
        expect(page.locator("#settings-status")).to_contain_text("saved")
        expect(page.locator("#who-foot")).not_to_contain_text("saved")
        page.locator("#settings-save").click()
        expect(page.locator("#settings-status")).to_have_text("Settings saved", timeout=30000)
        saved = json.loads((tmp_path / "settings.json").read_text())
        assert saved["agents"] == "antigravity"
        assert saved["continuity"]["order"]["work"][0] == "antigravity"
        assert saved["local_runs_max"] == 7
        assert saved["trunk_reconcile_minutes"] == 25
        assert saved["pr_unqueued_minutes"] == 5
        assert saved["pr_stale_hours"] == 48
        assert saved["continuity"]["cost_caps_usd"]["pi"] == {"per_thread": 6, "per_day": 21}
        assert saved["storage"]["warn_free_gb"] == 20
        assert saved["storage"]["worktree_min_age_hours"] == 36
        assert saved["review_routing"]["matrix"]["claude"] == "codex"
        policy = json.loads((tmp_path / "policy.json").read_text())
        assert "t669-production" in policy["production_names"]
        assert policy["never_touch"][0]["glob"] == "**/.env*"
        page.reload()
        open_settings()
        expect(page.get_by_label("Local concurrency cap", exact=True)).to_have_value("7")
        expect(page.get_by_label("Antigravity cloud project", exact=True)).to_have_value("board-t669")
        expect(page.get_by_label("Trunk reconcile interval (minutes; 0 = off)", exact=True)).to_have_value("25")
        expect(page.get_by_label("PR sweep unqueued threshold (minutes)", exact=True)).to_have_value("5")
        expect(page.get_by_label("PR sweep stale threshold (hours)", exact=True)).to_have_value("48")
        page.get_by_role("tab", name="engines", exact=True).click()
        expect(page.get_by_label("Reviewer routing", exact=True)).to_have_value("matrix")
        expect(page.locator(".settings-route").nth(0).get_by_label("From engine", exact=True)).to_have_value("claude")
        expect(page.locator(".settings-route").nth(0).get_by_label("To engine", exact=True)).to_have_value("codex")
        page.get_by_role("tab", name="general", exact=True).click()
        expect(page.get_by_label("soon notification delay (seconds)", exact=True)).to_have_value("120")
        expect(page.locator(".who-name")).to_contain_text("t669-production")
        expect(page.get_by_label("note for t669-verification/disposable", exact=True)).to_have_value("persists after reload and restart")
        for width in (viewport_width,):
            page.set_viewport_size({"width": width, "height": 1000 if width == 1440 else 844})
            boxes = []
            for tab, slug in (("engines", "limits"), ("general", "decisions"), ("federation", "federation"), ("appearance", "appearance")):
                page.get_by_role("tab", name=tab, exact=True).click()
                page.evaluate("window.scrollTo(0, 0)")
                assert page.locator("#who").evaluate("el => el.scrollWidth <= el.clientWidth")
                box = page.locator("#who").bounding_box()
                assert box is not None
                boxes.append((tab, box["y"], box["x"], box["x"] + box["width"]))
                assert page.locator(f".toolbar [data-settings-tab='{tab}']").evaluate("el => getComputedStyle(el).fontFamily") == page.locator('.toolbar .threads-tabs .tab').first.evaluate("el => getComputedStyle(el).fontFamily")
                if slug == "limits":
                    for h3_font in page.locator("#who .settings-card h3").evaluate_all("els => els.map(e => getComputedStyle(e).fontFamily)"):
                        assert "Newsreader" not in h3_font and h3_font.startswith('"DM Sans"')
                capture(page, screenshots, f"settings-{width}-{slug}.png", f"Settings: {tab}")
                if slug == "limits":
                    page.locator("#settings-paths").scroll_into_view_if_needed()
                    capture(page, screenshots, f"settings-{width}-paths.png", "Settings: Never Touch Paths")
            base_y, base_x, base_r = boxes[0][1], boxes[0][2], boxes[0][3]
            for tab_name, ty, tx, tr in boxes[1:]:
                assert abs(ty - base_y) <= 1.5, f"{tab_name} top shifted: {ty} vs {base_y}"
                assert abs(tx - base_x) <= 1.5, f"{tab_name} left shifted: {tx} vs {base_x}"
                assert abs(tr - base_r) <= 1.5, f"{tab_name} right shifted: {tr} vs {base_r}"
        page.get_by_role("tab", name="engines", exact=True).click()
        expect(page.locator('[data-remove-rule="0"]')).to_contain_text("**/.env*")
        page.get_by_label("Test a path against your rules", exact=True).fill("/repo/src/app.py")
        expect(page.locator("#settings-path-result")).to_have_text("No matching rule")
        assert page.request.get(url + "/api/usage").json() == page.request.get(url + "/api/stats").json()["usage"]
        storage_resp = page.request.get(url + "/api/storage?categories=temp_dirs")
        assert storage_resp.ok
        storage_body = storage_resp.json()
        assert storage_body["dryRun"] is True
        assert storage_body["policy"]["warnFreeGb"] == 20
        assert storage_body["policy"]["worktreeMinAgeHours"] == 36
        assert not errors, errors
        video = page.video.path()
        context.close()
        assert Path(video).is_file()
        browser.close()

    revision = checkout_revision()
    video_rel = Path(video).relative_to(OUT.resolve()).as_posix()

    def _save_settings_manifest(manifest: dict[str, Any]) -> None:
        _merge_manifest_media(manifest, screenshots=screenshots, videos=(video_rel,))
        manifest.setdefault("settings_verification", {})[str(viewport_width)] = {
            "revision": revision, "url": url,
            "settings_file": str(tmp_path / "settings.json"), "policy_file": str(tmp_path / "policy.json"),
            "browser_errors": errors, "video": video_rel,
        }

    _update_manifest(_save_settings_manifest)

    # A fresh Board process must read the same settings and policy from disk.
    with server(tmp_path, reset=False) as (restarted_url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(viewport={"width": viewport_width, "height": 844})
        page.goto(restarted_url)
        open_settings()
        expect(page.get_by_label("Local concurrency cap", exact=True)).to_have_value("7")
        expect(page.get_by_label("Trunk reconcile interval (minutes; 0 = off)", exact=True)).to_have_value("25")
        expect(page.get_by_label("PR sweep unqueued threshold (minutes)", exact=True)).to_have_value("5")
        expect(page.get_by_label("PR sweep stale threshold (hours)", exact=True)).to_have_value("48")
        page.get_by_role("tab", name="engines", exact=True).click()
        expect(page.get_by_label("Reviewer routing", exact=True)).to_have_value("matrix")
        page.get_by_role("tab", name="general", exact=True).click()
        expect(page.locator(".who-name")).to_contain_text("t669-production")
        expect(page.get_by_label("note for t669-verification/disposable", exact=True)).to_have_value("persists after reload and restart")
        browser.close()

    _update_manifest(lambda m: m.setdefault("settings_verification", {}).setdefault(str(viewport_width), {}).update(restart_persistence="pass"))


@pytest.mark.parametrize("viewport_width", [1440, 390])
def test_settings_trunk_reconcile_env_override_hint(tmp_path, viewport_width):
    """Settings renders the BOARD_TRUNK_RECONCILE_MINUTES env-override hint cleanly and saves 0 = off."""
    OUT.mkdir(parents=True, exist_ok=True)
    screenshots = []
    sweep = {"pr_unqueued_minutes": "37", "pr_stale_hours": "72"}
    override = "0.001" if viewport_width == 390 else "5"
    with server(tmp_path, settings=sweep, overrides={"BOARD_TRUNK_RECONCILE_MINUTES": override}) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        context = browser.new_context(record_video_dir=OUT / "settings-videos",
                                      viewport={"width": viewport_width, "height": 1000 if viewport_width == 1440 else 844})
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(url)
        page.locator("#menu-btn").click()
        expect(page.get_by_role("dialog", name="Settings", exact=True)).to_be_visible(timeout=5000)
        page.get_by_role("tab", name="engines", exact=True).click()

        reconcile_input = page.get_by_label("Trunk reconcile interval (minutes; 0 = off)", exact=True)
        expect(reconcile_input).to_have_value("15")
        hint = page.locator('[data-env-override="trunk_reconcile_minutes"]')
        expect(hint).to_be_visible()
        expect(hint).to_contain_text(f"BOARD_TRUNK_RECONCILE_MINUTES={override}")
        expect(hint).to_contain_text(f"effective: {override} min")

        reconcile_input.scroll_into_view_if_needed()
        assert page.locator(".settings-content").evaluate("el => el.scrollWidth <= el.clientWidth")
        capture(page, screenshots, f"settings-{viewport_width}-trunk-env-override.png", "Settings: Trunk reconcile env override")

        reconcile_input.fill("0")
        page.locator("#settings-save").click()
        expect(page.locator("#settings-status")).to_have_text("Settings saved", timeout=30000)
        expect(reconcile_input).to_have_value("0")
        expect(hint).to_contain_text(f"BOARD_TRUNK_RECONCILE_MINUTES={override}")
        saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert saved["trunk_reconcile_minutes"] == 0
        assert {key: saved[key] for key in sweep} == sweep
        expect(page.get_by_label("PR sweep unqueued threshold (minutes)", exact=True)).to_have_value("10")
        expect(page.get_by_label("PR sweep stale threshold (hours)", exact=True)).to_have_value("24")
        assert not errors, errors
        video = page.video.path()
        context.close()
        browser.close()
    video_rel = Path(video).relative_to(OUT.resolve()).as_posix()
    _update_manifest(lambda m: _merge_manifest_media(m, screenshots, [video_rel]))


@pytest.mark.parametrize("viewport_width", [1440, 390])
def test_stop_projection_http_and_restart(tmp_path, viewport_width):
    """The real state endpoint adds observations without persisting or releasing legacy stops."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    future = "2099-01-01T00:00:00Z"
    patches = {
        "T1": {"hold": {"by": "user", "why": "keep stopped", "at": stamp}},
        "T2": {"hold": {"by": "orchestrator", "why": "judge", "at": stamp}},
        "T3": {"handoff": {"item": "route work", "why": "external access", "at": stamp}},
        "T4": {"waitFor": {"text": "it is 01 Jan 2099, 00:00", "conds": [{"at": future}], "set": stamp}},
        "T5": {"startWhen": {"text": "it is 01 Jan 2099, 00:00", "conds": [{"at": future}], "set": stamp}},
        "T6": {"snoozeUntil": future},
        "T7": {"held": True},
        "T8": {"parked": {"on": "outside", "note": "external report", "at": stamp}},
        "T9": {"hold": {"by": "user", "why": "chain", "at": stamp},
               "startWhen": {"text": "it is 01 Jan 2099, 00:00", "conds": [{"at": future}], "set": stamp},
               "waitFor": {"text": "external report", "conds": [{"at": future}], "set": stamp},
               "parked": {"on": "outside", "note": "report", "at": stamp}},
    }
    patches.update({
        "T10": {"waitingReview": "T12", "complete": True, "needs": "old question",
                "parked": {"on": "you", "note": "old park", "at": stamp}},
        "T11": {"waitingProbe": "T13", "needs": "waiting for probe T13"},
    })
    expected = {"T1": ("hold", "user"), "T2": ("hold", "orchestrator"), "T3": ("needs", "orchestrator"),
                "T4": ("wait", "board"), "T5": ("wait", "board"), "T6": ("hold", "user"),
                "T7": ("hold", "user"), "T8": ("wait", "board"), "T9": ("hold", "user")}
    expected.update({"T10": ("wait", "board"), "T11": ("wait", "board")})
    threads = {tid: {"id": tid, "title": f"Projection {tid}", "status": "need", "driver": "board",
                     "run": "idle", "updated": stamp, **patch} for tid, patch in patches.items()}
    for child, kind in (("T12", "review"), ("T13", "probe")):
        threads[child] = {"id": child, "kind": kind, "status": "need", "driver": "board", "run": "idle",
                          "hold": {"by": "user", "why": "isolated child", "at": stamp}}
    # Keep the real event loop running without launching an unrelated provider.
    threads["ORCH"] = {"id": "ORCH", "status": "need", "driver": "board", "run": "idle",
                       "hold": {"by": "user", "why": "isolated projection trial", "at": stamp}}
    messages = [{"id": f"m{tid}", "thread": tid, "text": "waiting turn", "state": state}
                for tid, state in (("T4", "pending"), ("T5", "queued"), ("T7", "queued"), ("T9", "queued"))]
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"threads": threads, "messages": messages, "permissions": []}), encoding="utf-8")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        try:
            for restart in range(2):
                with server(tmp_path, reset=restart == 0) as (url, _):
                    OUT.mkdir(parents=True, exist_ok=True)
                    baseline = json.loads(path.read_text(encoding="utf-8"))
                    ctx = browser.new_context(base_url=url, viewport={"width": viewport_width, "height": 900},
                                              record_video_dir=OUT / "projection-videos")
                    try:
                        page = ctx.new_page()
                        page.goto("/", wait_until="domcontentloaded")
                        # Wait for the real event stream, not just parsed HTML, before the separate API client connects.
                        expect(page.locator("#live")).to_have_class(re.compile(r"\bon\b"))
                        response = page.request.get("/api/state")
                        assert response.status == 200
                        state = response.json()
                        def stable(value, key):
                            # Background ticks render condition text in the server timezone.
                            # Compare the actual persisted condition and clocks, not its derived label.
                            return {k: v for k, v in value.items() if k != "text"} if key in ("waitFor", "startWhen") else value

                        paused_tabs = {"T1", "T2", "T7", "T9"}
                        surfaced_need = {"T8"}
                        for tid, (blocker, owner) in expected.items():
                            effective = state["threads"][tid]["effective"]
                            assert (effective["blocker"], effective["owner"]) == (blocker, owner)
                            want_tab = "paused" if tid in paused_tabs else ("need" if tid in surfaced_need else "waiting")
                            assert state["threads"][tid]["tab"] == want_tab
                            for key in patches[tid]:
                                if key == "held":
                                    continue  # a legacy flag: asserted below as the migrated hold
                                assert stable(state["threads"][tid][key], key) == stable(baseline["threads"][tid][key], key)
                        legacy = state["threads"]["T7"]
                        assert (legacy.get("hold") or {}).get("by") == "user" and "held" not in legacy
                        for tid, kind, child in (("T10", "review", "T12"), ("T11", "probe", "T13")):
                            assert state["threads"][tid]["effective"]["kind"] == kind
                            assert child in state["threads"][tid]["effective"]["why"]
                        disk = json.loads(path.read_text(encoding="utf-8"))
                        assert all("effective" not in t for t in disk["threads"].values())
                        for tid, patch in patches.items():
                            assert all(stable(disk["threads"][tid][key], key) == stable(baseline["threads"][tid][key], key)
                                       for key in patch if key != "held")
                        # The legacy flag is normalized on load: never both forms, and a restart keeps the stop.
                        assert disk["threads"]["T7"].get("held") or (disk["threads"]["T7"].get("hold") or {}).get("by") == "user"
                        assert not ("held" in disk["threads"]["T7"] and "hold" in disk["threads"]["T7"])
                        # Holds live in Paused; outside outages surface in Needs You; waitFor and snooze remain in Waiting.
                        page.locator('[data-f="paused"]').click()
                        expect(page.locator('#rows [data-t="T2"]')).to_have_count(1)
                        expect(page.locator('#rows [data-t="T1"]')).to_have_count(1)
                        page.locator('[data-f="need"]').click()
                        expect(page.locator('#rows [data-t="T8"]')).to_have_count(1)
                        page.locator('[data-f="waiting"]').click()
                        expect(page.locator('#rows [data-t="T4"]')).to_have_count(1)
                        expect(page.locator('#rows [data-t="T6"]')).to_have_count(1)
                        capture(page, [], f"projection-{viewport_width}-restart-{restart}.png",
                                "waiting" if viewport_width == 1440 else "waiting mobile")
                        assert page.request.get("/api/state").json()["threads"]["T9"]["hold"]["by"] == "user"
                    finally:
                        ctx.close()
        finally:
            browser.close()


@pytest.mark.parametrize("cap_kind", ["per_thread", "per_day"])
def test_paid_cap_http_dispatch_persists_without_launch(tmp_path, cap_kind):
    """The real send-now dispatcher refuses paid work before touching a CLI, even with continuity disabled."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    tid = "Tcap"
    thread = {"id": tid, "title": "isolated paid admission", "goal": "verify cap", "engine": "pi", "cwd": str(tmp_path),
              "status": "working", "run": "idle", "hold": {"by": "user", "why": "wait for test", "at": stamp}}
    message = {"id": "cap-message", "thread": tid, "text": "do not launch a paid model", "state": "queued", "at": stamp}
    orch = {"id": "ORCH", "status": "need", "driver": "board", "run": "idle",
            "hold": {"by": "user", "why": "isolated paid-cap trial", "stop": True, "at": stamp}}
    (tmp_path / "state.json").write_text(json.dumps({"threads": {tid: thread, "ORCH": orch}, "messages": [message],
                                                    "permissions": [], "alwaysAllowed": {}, "orchRounds": {"on": False}}))
    (tmp_path / "settings.json").write_text(json.dumps({"ci_watch": False, "settle_routine": False, "continuity": {"enabled": False,
        "cost_caps_usd": {"pi": {"per_thread": 5, "per_day": 20}}}}))
    (tmp_path / "usage.jsonl").write_text(json.dumps({"ev": "start", "run": "past-paid-run", "thread": tid if cap_kind == "per_thread" else "Tother",
        "engine": "pi", "cost": 5 if cap_kind == "per_thread" else 10, "at": time.time()}) + "\n"
        + (json.dumps({"ev": "call", "engine": "pi", "cost": 10, "at": time.time()}) + "\n" if cap_kind == "per_day" else ""))
    with server(tmp_path, reset=False) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page()
        page.goto(url)
        response = page.request.post(url + "/api/send-now", data={"id": "cap-message"}, headers={"Origin": url})
        assert response.status == 200, response.text()
        usage = page.request.get(url + "/api/usage").json()
        paid = next(r for r in usage["engines"] if r["engine"] == "pi")
        assert paid["estimated_spend"] == (5 if cap_kind == "per_thread" else 20)
        assert paid["measured_calls"] == (0 if cap_kind == "per_thread" else 1)
        assert usage == page.request.get(url + "/api/stats").json()["usage"]
        from board.db import SqliteBoardStore

        # save_and_push publishes immediately but coalesces disk snapshots in the
        # background. Observe the persisted outcome before checking restart safety.
        database = SqliteBoardStore(tmp_path / "board.db")
        deadline = time.monotonic() + 5
        while True:
            disk = database.read_state()
            assert disk is not None
            saved = next(m for m in disk["messages"] if m["id"] == "cap-message")
            if saved["state"] == "failed" or time.monotonic() >= deadline:
                break
            time.sleep(.05)
        assert saved["state"] == "failed" and cap_kind.replace("_", " ") in saved["answer"]
        assert disk["threads"][tid]["run"] == "idle"
        assert not disk["threads"][tid].get("pid")
        run_folders = tmp_path / "runs"
        assert not run_folders.exists(), sorted(p.name for p in run_folders.iterdir())
        observed = page.request.get(url + "/api/state").json()["threads"][tid]
        assert "cost cap" in observed["needs"]
        browser.close()
    with server(tmp_path, reset=False) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page()
        page.goto(url)
        assert "cost cap" in page.request.get(url + "/api/state").json()["threads"][tid]["needs"]
        browser.close()


def assert_accept_text_fits(button):
    # Inspect rendered text, not just the border box: nowrap can spill while the box fits.
    overflow = button.evaluate("""el => {
        const box = el.getBoundingClientRect(), range = document.createRange();
        range.selectNodeContents(el);
        return [...range.getClientRects()].some(r =>
            r.left < box.left - 1 || r.right > box.right + 1 ||
            r.top < box.top - 1 || r.bottom > box.bottom + 1);
    }""")
    assert not overflow, f"accept text spills outside its button: {button.text_content()}"
    assert button.evaluate("el => el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight")


@pytest.mark.parametrize("width,font_mode", [(390, "configured"), (1440, "configured"), (970, "configured"), (970, "wide")])
def test_accept_row_and_orchestrator_fit(tmp_path, width, font_mode):
    OUT.mkdir(parents=True, exist_ok=True)
    build(tmp_path)
    path = tmp_path / "state.json"
    state = json.loads(path.read_text())
    state["threads"]["T505"]["title"] = "ReconcileInvoiceTotalsAfterRefunds"
    latest = next(m for m in reversed(state["messages"]) if m["thread"] == "ORCH")
    latest.update(answer="T505 is complete and ready to accept.", summary="T505 is ready.", title="Accept the finished work")
    path.write_text(json.dumps(state), encoding="utf-8")
    screenshots = []
    capture_width = str(width) if font_mode == "configured" else f"{width}-wide-fonts"
    env = os.environ.copy()
    if sys.platform == "linux":
        if font_mode == "configured":
            env.setdefault("FONTCONFIG_FILE", str(Path(__file__).with_name("fonts.conf")))
        else:
            env.pop("FONTCONFIG_FILE", None)
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(env=env, executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(viewport={"width": width, "height": 900 if width > 390 else 844})
        page.goto(url)
        if font_mode == "wide":
            # Exercise a common wide fallback instead of depending on the VM's default.
            page.add_style_tag(content=':root{--sans:"DejaVu Sans",sans-serif}')
        row = page.locator('#rows [data-t="T510"]')
        button = row.locator(".accept-button")
        # Trial clicks re-resolve detached rows during SSE redraws; a scroll handle does not.
        button.click(trial=True)
        capture(page, screenshots, f"accept-row-{capture_width}.png", "row accept")
        assert_accept_text_fits(button)
        expect(button).to_have_text("accept")
        with page.expect_response("**/api/status") as response:
            button.click()
        assert response.value.status == 200
        expect(row).to_have_count(0)
        page.locator('#rows [data-t="ORCH"] .row-name').click()
        toggle = page.locator("#panel-view")
        if toggle.get_attribute("data-view") == "screens":
            toggle.click()
        page.locator("#scr-feed").press("Home")
        card = page.locator("#scr-feed .scr").first
        expect(page.locator("#scr-actions")).to_have_attribute("data-key", card.get_attribute("data-key"))
        button = page.locator("#scr-actions .accept-button")
        expect(button).to_have_count(1)
        expect(button).to_contain_text("ReconcileInvoiceTotalsAfterRefunds")
        button.click(trial=True)
        capture(page, screenshots, f"accept-orchestrator-{capture_width}.png", "orchestrator accept")
        if width == 970:
            bulk = page.locator("#accept-done")
            expect(bulk).to_have_text("accept (7)")
            assert bulk.evaluate("el => el.getBoundingClientRect().right <= el.parentElement.getBoundingClientRect().right + 1"), "bulk count is clipped by the tabs"
        assert_accept_text_fits(button)
        with page.expect_response("**/api/status") as response:
            button.click()
        assert response.value.status == 200
        assert page.request.get(url + "/api/state").json()["threads"]["T505"]["status"] == "done"
        browser.close()
    _update_manifest(lambda m: _merge_manifest_media(m, screenshots=screenshots))


def test_orch_lost_receipt(tmp_path):
    """Drop the reply after real admission, then replay after a terminal launch failure."""
    (tmp_path / "settings.json").write_text(json.dumps({"ci_watch": False, "settle_routine": False, "agents": "claude"}), encoding="utf-8")
    with server(tmp_path, reset=False, claude=tmp_path / "absent-claude") as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page()
        receipts = []

        # Pause the browser's own response. route.fetch() would issue a new
        # request from Playwright's Node process, a different OS principal.
        import base64
        cdp = page.context.new_cdp_session(page)

        def lose_reply(event):
            args = {"requestId": event["requestId"]}
            response = cdp.send("Fetch.getResponseBody", args)
            body = response["body"]
            receipts.append(json.loads(base64.b64decode(body) if response["base64Encoded"] else body))
            cdp.send("Fetch.failRequest", {**args, "errorReason": "Failed"})
            cdp.send("Fetch.disable")

        cdp.on("Fetch.requestPaused", lose_reply)
        cdp.send("Fetch.enable", {"patterns": [{"urlPattern": "*/api/send", "requestStage": "Response"}]})
        page.goto(url + "/#ORCH")
        page.locator("#msg").fill("Check this invoice once")
        page.locator("#orb").click()
        page.wait_for_function("JSON.parse(localStorage.getItem('board.outbox') || '[]').length === 1")
        expect(page.locator("#rows")).to_contain_text("without an answer", timeout=20000)
        with page.expect_response("**/api/send") as replay:
            page.reload()
        retry = replay.value.json()
        assert retry["id"] == receipts[0]["id"]
        page.wait_for_function("localStorage.getItem('board.outbox') === '[]'")
        expect(page.locator("#rows")).to_contain_text("without an answer", timeout=20000)
        messages = page.request.get(url + "/api/state").json()["messages"]
        assert [(m["thread"], m["id"], m["state"]) for m in messages] == [("ORCH", retry["id"], "failed")]
        browser.close()


def measured_contrast(ink, background):
    def luminance(rgb):
        values = [v / 255 for v in rgb]
        return sum((v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4) * weight
                   for v, weight in zip(values, (.2126, .7152, .0722), strict=True))

    a, b = sorted((luminance(ink), luminance(background)))
    return round((b + .05) / (a + .05), 3)


def theme_contrast(page, selector, minimum=4.5):
    """Measure rendered ink against composited ancestor backgrounds, including snoozed opacity."""
    samples = page.locator(selector).evaluate_all("""nodes => {
      const rgb=s=>{
        const c=(s.match(/[\\d.]+/g)||[]).map(Number);
        return s.startsWith('color(srgb')?c.map((v,i)=>i<3?v*255:v):c;
      };
      const blend=(a,b)=>a.slice(0,3).map((v,i)=>v*(a[3]??1)+b[i]*(1-(a[3]??1)));
      return nodes.filter(el=>el.getClientRects().length&&!el.matches(':disabled')&&!el.closest('[hidden]')).map(el=>{
        let chain=[],opacity=1;
        for(let n=el;n;n=n.parentElement) chain.unshift(n);
        let bg=[9,11,9];
        for(const n of chain){const s=getComputedStyle(n);bg=blend(rgb(s.backgroundColor),bg);opacity*=+s.opacity;}
        const color=rgb(getComputedStyle(el).color);color[3]=(color[3]??1)*opacity;
        return {selector:el.id||el.className,text:(el.innerText||el.value||'').slice(0,70),ink:blend(color,bg),bg};
      });
    }""")

    assert samples, selector
    for sample in samples:
        sample["ratio"] = measured_contrast(sample["ink"], sample["bg"])
        assert sample["ratio"] >= minimum, sample
    return samples


def theme_open_stats(page):
    """Wait for this navigation's real scorecard response, not retained cards from the last theme."""
    def scorecard(response):
        return (response.url.split("?", 1)[0].endswith("/api/stats") and response.ok
                and bool(response.json().get("scorecard")))

    with page.expect_response(scorecard, timeout=20000) as loaded:
        page.locator("#dash-open").click()
    loaded.value.finished()
    expect(page.locator("#dash")).to_be_visible()
    expect(page.locator("#dash-body")).not_to_have_attribute("aria-busy", "true")
    cards = page.locator(".sc-grid > details")
    expect(cards).to_have_count(4)
    for card in cards.all():
        expect(card).to_be_visible()


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_theme_stats_refresh_readiness(tmp_path, width, height, theme):
    """A real refresh retains four stale cards until its response replaces them."""
    build(tmp_path)
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        context = browser.new_context(base_url=url, viewport={"width": width, "height": height})
        page = context.new_page()
        page.goto("/?theme=" + theme)
        expect(page.locator("#rows tr[data-t]").first).to_be_visible()
        theme_open_stats(page)
        previous = page.locator(".sc").element_handle()
        page.locator("#dash-open").click()
        # The original count-only condition succeeds even with every card hidden.
        expect(page.locator(".sc-grid > details")).to_have_count(4)
        expect(page.locator(".sc-grid > details").first).to_be_hidden()
        selector = ".sc-grid>details,.sc-grid strong,.sc-grid small,.sc summary,.sc p,.sc label"
        with pytest.raises(AssertionError, match=re.escape(selector)):
            theme_contrast(page, selector)  # Empty rendered samples must remain a hard failure.
        observed = []

        def refresh(route):
            response = route.fetch()  # Real isolated-server HTTP, never a fabricated scorecard.
            assert response.ok and response.json().get("scorecard")
            expect(page.locator("#dash-body")).to_have_attribute("aria-busy", "true")
            expect(page.locator(".sc-grid > details")).to_have_count(4)
            assert previous.evaluate("el=>el.isConnected")
            observed.append("old cards still attached while current response withheld")
            route.fulfill(response=response)

        page.route("**/api/stats?*", refresh)
        theme_open_stats(page)
        assert observed == ["old cards still attached while current response withheld"]
        assert not previous.evaluate("el=>el.isConnected")
        assert page.evaluate("localStorage.getItem('theme')") == theme
        if theme == "dark":
            theme_contrast(page, selector)
        context.close()
        browser.close()


@pytest.mark.parametrize("saved,query,blocked,want", [
    (None, "", False, "light"),
    ("dark", "", False, "dark"),
    ("light", "dark", False, "dark"),
    ("dark", "light", False, "light"),
    ("dark", "invalid", False, "dark"),
    (None, "dark", True, "dark"),
    (None, "", True, "light"),
])
def test_theme_before_app_script(tmp_path, saved, query, blocked, want):
    """The real head bootstrap must work before board.js, including the first sign-in redirect."""
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        ctx = browser.new_context(color_scheme="dark")  # The OS preference must not change the default.
        ctx.add_init_script("""(() => {
          const saved=SAVED, blocked=BLOCKED;
          if(saved) localStorage.setItem('theme',saved);
          if(blocked) for(const key of ['getItem','setItem']) Object.defineProperty(Storage.prototype,key,{value(){throw new Error('blocked storage')}});
          window.themeAtStylesheet=null;
          new MutationObserver(()=>{
            if(!window.themeAtStylesheet&&document.querySelector('link[rel="stylesheet"]'))
              window.themeAtStylesheet={dark:document.documentElement.classList.contains('dark'),meta:document.querySelector('meta[name="theme-color"]').content};
          }).observe(document,{childList:true,subtree:true});
          requestAnimationFrame(()=>window.firstThemePaint=document.documentElement.classList.contains('dark'));
        })()""".replace("SAVED", json.dumps(saved)).replace("BLOCKED", json.dumps(blocked)))
        page = ctx.new_page()
        page.route("**/static/board.js", lambda route: route.fulfill(content_type="text/javascript", body=""))
        response = page.goto(url + (f"/?theme={query}" if query else "/"))
        expect(page.locator("html")).to_have_class("dark" if want == "dark" else "")
        page.wait_for_function("window.themeAtStylesheet!==null&&window.firstThemePaint!==undefined")
        assert page.evaluate("themeAtStylesheet") == {"dark": want == "dark", "meta": "#090b09" if want == "dark" else "#f4f2eb"}
        assert page.evaluate("firstThemePaint") == (want == "dark")
        if query in {"dark", "light"}:
            assert response.request.redirected_from.response().headers["location"] == f"/?theme={query}"
        if not blocked:
            assert page.evaluate("localStorage.getItem('theme')") == (query if query in {"dark", "light"} else saved)
        # Release the real application and verify the control still works when storage is denied.
        page.unroute("**/static/board.js")
        page.reload()
        open_appearance(page)
        button = page.get_by_role("button", name=f"Switch to {'light' if want == 'dark' else 'dark'} version", exact=True)
        expect(button).to_have_attribute("title", button.get_attribute("aria-label"))
        button.focus()
        button.press("Enter")
        expect(page.locator("html")).to_have_class("" if want == "dark" else "dark")
        expect(page.locator('meta[name="theme-color"]')).to_have_attribute("content", "#f4f2eb" if want == "dark" else "#090b09")
        ctx.close()
        browser.close()


@contextmanager
def theme_permission_run(data, state):
    """Keep the seeded permission live with a harmless real process; never contact an agent provider."""
    log = data / "theme-run.jsonl"
    log.write_text("", encoding="utf-8")
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as proc:
        stamp = state["threads"]["T503"]["updated"]
        state["threads"]["T503"].update(run="running", runId="theme-run", pid=proc.pid, log=str(log))
        state["messages"].append({"id": "theme-running", "thread": "T503", "state": "running",
                                  "at": stamp, "startedAt": stamp, "text": "Waiting for permission to inspect the export"})
        for permission in state["permissions"]:
            if permission["thread"] == "T503":
                permission["run"] = "theme-run"
        (data / "state.json").write_text(json.dumps(state), encoding="utf-8")
        try:
            yield
        finally:
            proc.terminate()
            proc.wait(timeout=5)


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
def test_theme_surfaces_and_persistence(tmp_path, tmp_path_factory, width, height):
    OUT.mkdir(parents=True, exist_ok=True)
    build(tmp_path)
    path = tmp_path / "state.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    state["threads"]["T503"]["title"] = "Review customer export permissions"
    work = tmp_path_factory.mktemp(f"theme-work-{width}")
    state["threads"]["T503"]["cwd"] = str(work)
    (work / "theme-notes.md").write_text("# Export review\n\nReady for review.\n\n```python\nprint('verified')\n```\n", encoding="utf-8")
    state["batches"] = {"theme-batch": {"id": "theme-batch", "topic": "Evening review"}}
    for tid in ("T507", "T509"):
        state["threads"][tid]["batch"] = "theme-batch"
    state["threads"]["T508"]["snoozeUntil"] = "2099-01-01T00:00:00Z"
    state["messages"].append({"id": "theme-code", "thread": "T503", "state": "answered", "at": state["threads"]["T503"]["updated"],
                              "answeredAt": state["threads"]["T503"]["updated"],
                              "text": "Inspect the export", "answer": "Export verified. See `theme-notes.md`.\n\n```python\nprint('ready for review')\n```",
                              # A seeded note keeps the board from asking a real model to summarize this answer at start.
                              "title": "Export verified", "subtitle": "Ready for review", "summary": "The export was checked."})
    path.write_text(json.dumps(state), encoding="utf-8")
    screenshots, contrasts, errors = [], [], []
    # claude absent: the answer must not be summarized (and folded) by whatever agent CLI is on this machine's PATH
    with theme_permission_run(tmp_path, state), server(tmp_path, claude=tmp_path / "absent") as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        context = browser.new_context(base_url=url, viewport={"width": width, "height": height},
                                      record_video_dir=OUT / "theme-videos")
        page = context.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto("/")
        expect(page.locator("#rows tr[data-t]").first).to_be_visible()
        expect(page.locator("html")).not_to_have_class("dark")
        assert page.locator("body").evaluate("el=>getComputedStyle(el).backgroundColor") == "rgb(244, 242, 235)"
        assert page.locator(".panel").evaluate("el=>getComputedStyle(el).backgroundColor") == "rgb(251, 250, 245)"
        # the theme lives in the settings app's appearance tab: no moon or sun on the toolbar
        expect(page.locator(".toolbar #theme-toggle")).to_have_count(0)
        for theme in ("light", "dark"):
            open_appearance(page)
            if theme == "dark":
                page.get_by_role("button", name="Switch to dark version", exact=True).click()
            label = f"Switch to {'dark' if theme == 'light' else 'light'} version"
            button = page.get_by_role("button", name=label, exact=True)
            expect(button).to_have_attribute("title", label)
            expect(button.locator(".theme-moon" if theme == "light" else ".theme-sun")).to_be_visible()
            expect(button.locator(".theme-sun" if theme == "light" else ".theme-moon")).to_be_hidden()
            page.mouse.move(0, 0)
            for prop in ("height", "width"):
                assert button.evaluate("(el,prop)=>getComputedStyle(el)[prop]", prop) == page.locator("#menu-btn").evaluate("(el,prop)=>getComputedStyle(el)[prop]", prop)
            button.hover()
            hover = button.evaluate("el=>getComputedStyle(el).backgroundColor")
            page.locator("#menu-btn").hover()
            assert hover == page.locator("#menu-btn").evaluate("el=>getComputedStyle(el).backgroundColor")
            page.mouse.move(0, 0)
            # Preserve the old small-text regression using the actual cascade in both palettes.
            palette = page.evaluate("""() => {
                const s=getComputedStyle(document.documentElement);
                return Object.fromEntries(['muted','head','paper','table','btn'].map(k=>[k,s.getPropertyValue('--'+k).trim().slice(1)]));
            }""")
            for fg in ("muted", "head"):
                for bg in ("paper", "table", "btn"):
                    ratio = measured_contrast(list(bytes.fromhex(palette[fg])), list(bytes.fromhex(palette[bg])))
                    assert ratio >= 4.5, (theme, fg, bg, ratio)
                    contrasts.append({"selector": f"{theme}: {fg} on {bg}", "ratio": ratio})
            prefix = f"theme-{theme}-{width}"

            def shot(view, prefix=prefix):
                if view in {"screens", "permission-chat"}:
                    page.evaluate("scrollTo(0,0)")
                page.mouse.move(0, 0)
                capture(page, screenshots, f"{prefix}-{view}.png", "main" if view == "main" else view)
                assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")

            def contrast(selector, minimum=4.5, theme=theme):
                if theme == "dark":
                    contrasts.extend(theme_contrast(page, selector, minimum))

            page.locator("#view-threads").click()
            for tab in ("working", "paused", "waiting", "done", "all", "need"):
                page.locator(f'[data-f="{tab}"]').click()
                expect(page.locator(f'[data-f="{tab}"]')).to_have_attribute("aria-selected", "true")
            page.locator(".toolbar .threads-tabs").evaluate("el=>el.scrollLeft=0")
            shot("main")
            for control in (page.locator("#menu-btn"),):   # the theme button lives in settings -> appearance now
                rect = control.bounding_box()
                assert rect and rect["x"] >= 0 and rect["x"] + rect["width"] <= width and rect["y"] >= 0 and rect["y"] + rect["height"] <= height, rect
            contrast(".row-name,.row-now,.row-goal,.row-miss,.row-wait,.row-why,.row-dim,.row-id,.row-snooze,.pill,.tab,.number")
            if theme == "dark":
                expect(page.locator("#accept-done")).to_have_css("background-color", "rgb(224, 133, 95)")
            contrast("#accept-done", 7)
            page.locator("#accept-done").hover()
            if theme == "dark":
                expect(page.locator("#accept-done")).to_have_css("background-color", "rgb(236, 157, 124)")
            contrast("#accept-done", 7)
            page.locator('[data-f="all"]').click()
            page.locator("#group-batches").click()
            expect(page.locator(".batch-topic")).to_contain_text("Evening review")
            # SSE can replace table rows while Playwright waits for a handle to stabilize.
            # Resolve and scroll the current batch heading in one browser task.
            assert page.evaluate("""() => {
                const heading=document.querySelector('.batch-topic');
                if(!heading) return false;
                heading.scrollIntoView({block:'center',behavior:'instant'});
                return heading.isConnected;
            }""")
            shot("batches")
            contrast(".batch-topic,.batch-prog")
            page.locator("#group-batches").click()
            if page.locator("#panel-view").get_attribute("data-view") == "chat":
                page.locator("#panel-view").click()
            snooze = page.locator('#rows [data-snooze-open="T508"]')
            snooze.click()
            expect(page.locator(".snooze-menu")).to_be_visible()
            shot("snooze")
            page.locator("#rows [data-t=ORCH] .row-name").click()
            page.locator('[data-t="T503"] .row-name').click()
            expect(page.locator("#conv .perm").first).to_be_visible()
            expect(page.locator("#conv .md-code")).to_contain_text("ready for review")
            page.locator(".panel").evaluate("el=>el.scrollIntoView({block:'start'})")
            shot("permission-chat")
            contrast(".perm,.perm code,.md-code,#msg,.full-cp .cp")
            # A thread summary can arrive between the light and dark passes and fold the
            # answer (with its file link) into the closed "full answer" block; open it first.
            notes_link = page.locator('#conv .flink[data-fpath="theme-notes.md"]')
            full_answer = page.locator('#conv details.full:has(.flink[data-fpath="theme-notes.md"])')
            if full_answer.count() and not full_answer.first.evaluate("el=>el.open"):
                full_answer.first.locator("summary").click()
            with page.expect_response("**/api/file?*", timeout=30000) as opened_file:
                notes_link.click()
            assert opened_file.value.ok, opened_file.value.status
            opened_file.value.finished()
            expect(page.locator("#fv")).to_be_visible()
            expect(page.locator(".fv-md h2")).to_have_text("Export review")
            shot("file-reader")
            contrast(".fv-btn,.fv-md,.fv-where,.fv-md .md-code")
            page.locator("#fv-x").click()
            page.locator("#panel-view").click()
            expect(page.locator("#screens")).to_be_visible()
            page.locator("#scr-feed").press("Home")
            page.locator("#scr-feed").press("ArrowRight")
            shot("screens")
            contrast(".scr-name,.scr-sub,.scr-body p,.scr-note,.scr-b:not(:disabled)")
            page.locator("#panel-view").click()
            page.locator("#menu-btn").click()
            expect(page.locator("#menu-ver")).to_be_hidden()
            shot("menu")
            # Settings tabs reuse the toolbar .tabs/.tab component and exact theme tokens in light and dark modes.
            assert page.locator(".toolbar .settings-tabs").evaluate("el => el.classList.contains('tabs')")
            for tab, suffix in (("general", "general"), ("engines", "engines"), ("federation", "federation"), ("plugins", "plugins"), ("appearance", "appearance")):
                tab_btn = page.locator(".toolbar .settings-tabs").get_by_role("tab", name=tab, exact=True)
                tab_btn.click()
                assert tab_btn.evaluate("el => el.classList.contains('tab')")
                assert tab_btn.evaluate("el => getComputedStyle(el).backgroundColor") == page.locator('.toolbar .threads-tabs .tab[aria-selected="true"]').evaluate("el => getComputedStyle(el).backgroundColor")
                assert tab_btn.evaluate("el => getComputedStyle(el).color") == page.locator('.toolbar .threads-tabs .tab[aria-selected="true"]').evaluate("el => getComputedStyle(el).color")
                shot("settings-" + suffix)
                contrast(".settings-tabs button,.settings-card h3,.settings-field input,.settings-field select,.usage-engine small,.settings-footer .button,.decisions-preset,.decisions-preset span")
                for control in page.locator(".toolbar .settings-tabs button").all():
                    rect = control.bounding_box()
                    assert rect and rect["x"] >= 0 and rect["x"] + rect["width"] <= width and rect["y"] >= 0 and rect["y"] + rect["height"] <= height, rect
            page.locator("#view-threads").click()
            page.locator("#new-thread").click()
            shot("new-thread")
            contrast(".nt-form label,.nt-form input,.nt-form textarea,.nt-form select")
            page.keyboard.press("Escape")
            theme_open_stats(page)
            page.locator(".sc").evaluate("el=>el.scrollIntoView({block:'start',behavior:'instant'})")
            shot("stats")
            contrast(".sc-grid>details,.sc-grid strong,.sc-grid small,.sc summary,.sc p,.sc label")
            # the run breakdown lives on the stats app's performance tab
            page.locator('.stats-tabs [data-stab-go="performance"]').click()
            if page.locator(".sc-runs").get_attribute("open") is None:
                page.locator('[data-evidence="runs"] > summary').click()
            expect(page.locator(".st-row")).to_be_visible()
            contrast(".st-label,.st-val,.st-sub,.dash-chip,.dash-note")
            page.locator(".dash-svg").scroll_into_view_if_needed()
            if theme == "dark" and width == 390:
                # Dense comparisons must scroll in their own region, not squeeze labels into one-letter columns.
                assert page.locator(".cmp-tab").first.bounding_box()["width"] >= 800
                assert page.locator(".cmp").first.bounding_box()["width"] <= width
            shot("stats-chart")
            contrast(".dash-tab th,.dash-tab td")
            page.locator('.stats-tabs [data-stab-go="overview"]').click()   # the stats remember their tab
            page.locator("#dash-open").click()
            if theme == "dark":
                assert page.evaluate("localStorage.getItem('theme')") == "dark"
                page.reload()
                expect(page.locator("html")).to_have_class("dark")
                expect(page.locator('meta[name="theme-color"]')).to_have_attribute("content", "#090b09")
                open_appearance(page)
                page.get_by_role("button", name="Switch to light version", exact=True).click()
                page.reload()
                expect(page.locator("html")).not_to_have_class("dark")
                assert page.evaluate("localStorage.getItem('theme')") == "light"
        context.close()
        video = Path(page.video.path()).resolve().relative_to(OUT.resolve()).as_posix()
        browser_version = browser.version
        browser.close()
    assert not errors
    revision = checkout_revision()
    (OUT / f"theme-manifest-{width}.json").write_text(json.dumps({
        "revision": revision, "url": url, "browser": browser_version, "data": str(tmp_path),
        "settings": json.loads((tmp_path / "settings.json").read_text()), "policy": "strict",
        "screenshots": screenshots, "contrasts": contrasts, "video": video, "errors": errors,
    }, indent=2), encoding="utf-8")


def test_full_history_phone(tmp_path):
    build(tmp_path)
    state = json.loads((tmp_path / "state.json").read_text())
    tid = 'T509'
    state['messages'] = [m for m in state['messages'] if m.get('thread') != tid]
    messages = [{'id': f'h{i:03}', 'thread': tid, 'at': f'2026-12-15T12:{i:02}:00Z',
                 'state': 'answered', 'text': f'History question {i}',
                 'answer': f'History answer {i} ' + ('long paragraph. ' * 500) + f' END-{i}'} for i in range(55)]
    state['messages'].extend(messages[30:])
    (tmp_path / 'archive').mkdir()
    (tmp_path / 'archive' / 'clean.json').write_text(json.dumps({'thread': tid, 'messages': messages[:30]}))
    (tmp_path / 'state.json').write_text(json.dumps(state))
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv('BOARD_CHROMIUM') or None)
        context = browser.new_context(base_url=url, viewport={'width': 390, 'height': 844})
        page = context.new_page()
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.add_init_script("if(!localStorage.getItem('board.view')) localStorage.setItem('board.view', 'chat')")
        page.goto('/#' + tid)
        expect(page.locator('#conv')).to_contain_text('History question 54')
        # Real wheel interaction at the top loads pages and keeps the reading position.
        for _ in range(12):
            if page.locator('#conv .message.user').filter(has_text='History question 0').count():
                break
            page.locator('#conv').evaluate('(el) => { el.scrollTop=0; el.dispatchEvent(new Event("scroll")); }')
            page.locator('#conv').hover()
            page.mouse.wheel(0, -900)
            page.wait_for_timeout(200)
        expect(page.locator('#conv')).to_contain_text('History question 0')
        expect(page.locator('#conv')).to_contain_text('END-0')
        assert page.locator('#conv .message.user').filter(has_text='History question 0').count() == 1
        page.evaluate("localStorage.setItem('board.view', 'screens')")
        page.goto('/#' + tid)
        page.reload()
        timeline = page.locator(f'[data-history="{tid}"]').first
        # The history is folded under the card's answer; it opens on request, never as a wall of text.
        earlier = page.locator(f'details[data-full="scr-hist:{tid}"]').first
        expect(earlier).not_to_have_attribute("open", "")
        expect(timeline).to_be_hidden()
        earlier.locator('summary').click()
        expect(timeline).to_contain_text('History question 54')
        for _ in range(8):
            if timeline.locator('[data-history-id="h000"]').count():
                break
            sc = timeline.locator('xpath=ancestor::div[contains(@class,"scr-scroll")]')
            sc.evaluate('(el) => { el.scrollTop=el.scrollHeight; el.dispatchEvent(new Event("scroll")); }')
            page.wait_for_timeout(200)
        expect(timeline).to_contain_text('History question 0')
        expect(timeline).to_contain_text('END-0')
        assert timeline.locator('[data-history-id]').count() == 55
        page.screenshot(path=str(tmp_path / 'history-phone.png'))
        assert not errors
        browser.close()


@pytest.mark.parametrize("viewport_width", [1440, 390])
def test_decisions_presets_and_orch_where_persist(tmp_path, viewport_width):
    OUT.mkdir(parents=True, exist_ok=True)
    screenshots = []
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        context = browser.new_context(viewport={"width": viewport_width, "height": 1000 if viewport_width == 1440 else 844})
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)

        def open_settings():
            page.locator("#menu-btn").click()
            expect(page.get_by_role("dialog", name="Settings", exact=True)).to_be_visible(timeout=20000)
            page.get_by_role("tab", name="engines", exact=True).click()

        page.goto(url)
        open_settings()

        # 1. Separate ORCH location vs Work threads location in Settings -> Runs.
        work_loc = page.get_by_label("Work threads location", exact=True)
        orch_loc = page.get_by_label("Orchestrator (ORCH) location", exact=True)
        expect(work_loc).to_have_value("cloud")
        expect(orch_loc).to_have_value("local")
        work_loc.select_option("local")
        orch_loc.select_option("cloud")
        page.locator("#settings-save").click()
        expect(page.locator("#settings-status")).to_have_text("Settings saved", timeout=30000)

        # Reload and confirm both persisted independently.
        page.reload()
        open_settings()
        expect(page.get_by_label("Work threads location", exact=True)).to_have_value("local")
        expect(page.get_by_label("Orchestrator (ORCH) location", exact=True)).to_have_value("cloud")

        # 2. Decisions tab: dual-selector labels + 3-button preset selector + customized-preset highlight clearing.
        page.get_by_role("tab", name="general", exact=True).click()
        expect(page.locator("#settings-decisions")).to_contain_text("Quick mode (policy + auto-accept + delays)")
        expect(page.locator("#who-body")).to_contain_text("Authority rules only:")
        restrict_btn = page.locator('[data-decision-preset="restrict"]')
        approve_btn = page.locator('[data-decision-preset="approve"]')
        yolo_btn = page.locator('[data-decision-preset="yolo"]')
        expect(restrict_btn).to_be_visible()
        expect(approve_btn).to_be_visible()
        expect(yolo_btn).to_be_visible()
        assert page.locator("#who").evaluate("el => el.scrollWidth <= el.clientWidth")

        # Switch to "Approve for me"
        approve_btn.click()
        expect(approve_btn).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#setting-auto_accept_complete")).not_to_be_checked()
        expect(page.locator("#setting-auto_accept_complete_after_minutes")).to_have_value("0")
        expect(page.locator('input[name="who-merge-pr"][value="orchestrator"]')).to_be_checked()
        expect(page.locator('input[name="who-close-thread"][value="user"]')).to_be_checked()
        capture(page, screenshots, f"decisions-presets-{viewport_width}-approve.png", "Decisions presets: Approve for me")

        page.reload()
        open_settings()
        page.get_by_role("tab", name="general", exact=True).click()
        expect(page.locator('[data-decision-preset="approve"]')).to_have_attribute("aria-pressed", "true")
        expect(page.locator('input[name="who-merge-pr"][value="orchestrator"]')).to_be_checked()

        # Customizing a single policy rule clears the top preset highlight immediately and across reload.
        page.locator('input[name="who-merge-pr"][value="user"]').click()
        expect(page.locator('[data-decision-preset="approve"]')).to_have_attribute("aria-pressed", "false")
        expect(page.locator('[data-decision-preset="restrict"]')).to_have_attribute("aria-pressed", "false")
        expect(page.locator('[data-decision-preset="yolo"]')).to_have_attribute("aria-pressed", "false")

        page.reload()
        open_settings()
        page.get_by_role("tab", name="general", exact=True).click()
        expect(page.locator('[data-decision-preset="approve"]')).to_have_attribute("aria-pressed", "false")
        expect(page.locator('input[name="who-merge-pr"][value="user"]')).to_be_checked()

        # Switch to "YOLO / Turbo"
        page.locator('[data-decision-preset="yolo"]').click()
        expect(page.locator('[data-decision-preset="yolo"]')).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#setting-auto_accept_complete")).to_be_checked()
        expect(page.locator("#setting-auto_accept_complete_after_minutes")).to_have_value("0")
        expect(page.locator('input[name="who-close-thread"][value="orchestrator"]')).to_be_checked()
        capture(page, screenshots, f"decisions-presets-{viewport_width}-yolo.png", "Decisions presets: YOLO / Turbo")

        # Granular edit on top of YOLO persists independently and clears YOLO highlight immediately and after reload.
        page.locator("#setting-auto_accept_complete_after_minutes").fill("60")
        page.locator("#settings-save").click()
        expect(page.locator("#settings-status")).to_have_text("Settings saved", timeout=30000)
        expect(page.locator('[data-decision-preset="yolo"]')).to_have_attribute("aria-pressed", "false")

        page.reload()
        open_settings()
        page.get_by_role("tab", name="general", exact=True).click()
        expect(page.locator('[data-decision-preset="yolo"]')).to_have_attribute("aria-pressed", "false")
        expect(page.locator("#setting-auto_accept_complete")).to_be_checked()
        expect(page.locator("#setting-auto_accept_complete_after_minutes")).to_have_value("60")

        # Switch to "Restrict everything"
        page.locator('[data-decision-preset="restrict"]').click()
        expect(page.locator('[data-decision-preset="restrict"]')).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#setting-auto_accept_complete")).not_to_be_checked()
        expect(page.locator("#setting-auto_accept_complete_after_minutes")).to_have_value("0")
        expect(page.get_by_label("soon notification delay (seconds)", exact=True)).to_have_value("300")
        expect(page.locator('input[name="who-merge-pr"][value="user"]')).to_be_checked()
        expect(page.locator('input[name="who-push-feature"][value="user"]')).to_be_checked()
        assert page.locator("#who").evaluate("el => el.scrollWidth <= el.clientWidth")

        page.reload()
        open_settings()
        page.get_by_role("tab", name="general", exact=True).click()
        expect(page.locator('[data-decision-preset="restrict"]')).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#setting-auto_accept_complete")).not_to_be_checked()
        expect(page.get_by_label("soon notification delay (seconds)", exact=True)).to_have_value("300")
        expect(page.locator('input[name="who-merge-pr"][value="user"]')).to_be_checked()
        expect(page.locator('input[name="who-push-feature"][value="user"]')).to_be_checked()

        assert not errors, errors
        context.close()
        browser.close()
    _update_manifest(lambda m: _merge_manifest_media(m, screenshots=screenshots))


@pytest.mark.parametrize("viewport", [(1440, 900), (390, 844), (1440, 600)])
def test_screens_fixed_composer_and_pinned_actions(tmp_path, viewport):
    """Real server, reload, keyboard and horizontal scrolling honor the Screens contract."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    threads = {
        "ORCH": {"id": "ORCH", "kind": "orch", "title": "Orchestrator", "status": "need",
                 "driver": "board", "run": "idle", "hold": {"by": "user", "why": "isolated browser trial"}},
    }
    for i in range(1, 4):
        threads[f"T{i}"] = {"id": f"T{i}", "title": f"Card {i}", "status": "need", "driver": "board",
                             "run": "idle", "updated": stamp, "needs": "Choose the next step",
                             "options": [{"label": "Keep waiting", "text": "Keep waiting", "rec": True}]}
    threads["T2"]["options"].extend([
        {"label": "Not now", "text": "Not now"},
        {"label": "Leave edit blocked", "text": "Leave edit blocked"},
    ])
    threads["T1"]["complete"] = True
    threads["T3"]["snoozeUntil"] = "2099-01-01T00:00:00Z"
    messages = [{"id": "long", "thread": "T2", "state": "answered", "text": "Read report", "at": stamp,
                 "answeredAt": stamp, "summary": "Verified detailed evidence", "title": "Long report", "answer": "Long report.\n" + "Verified detailed evidence.\n" * 200}]
    (tmp_path / "state.json").write_text(json.dumps({"threads": threads, "messages": messages,
                                                    "permissions": [], "orchRounds": {"on": False}}), encoding="utf-8")
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": viewport[0], "height": viewport[1]}, has_touch=True)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto("/")
        feed = page.locator("#scr-feed")
        dock = page.locator("#scr-actions")
        msg = page.locator("#msg")
        expect(feed.locator(".scr")).to_have_count(3)
        for reload in range(2):
            if reload:
                page.reload()
                expect(feed.locator(".scr")).to_have_count(3)
            expect(page.locator(".scr-nav, #scr-pos, [data-scr-step], .scr.end")).to_have_count(0)
            expect(feed.locator('[data-scr-open="T3"]')).to_have_count(0)
            expect(feed.locator(".scr-acts, [data-scr-act]")).to_have_count(0)
            feed.press("Home")
            page.wait_for_function("document.querySelector('#scr-feed').scrollLeft === 0")
            feed.press("ArrowRight")
            expect(dock).to_have_attribute("data-key", feed.locator(".scr").nth(1).get_attribute("data-key"))
            height = msg.bounding_box()["height"]
            assert height == (56 if viewport[1] <= 640 else 64)
            msg.fill("one\ntwo\nthree\nfour\nfive\nsix")
            assert msg.bounding_box()["height"] == height
            x = dock.locator("button").first.bounding_box()["x"]
            feed.evaluate("""el => {
                window.dockPositions = [];
                el.addEventListener('scroll', () => window.dockPositions.push(
                    document.querySelector('#scr-actions button').getBoundingClientRect().x), {passive: true});
                el.scrollTo({left: el.clientWidth * 2, behavior: 'smooth'});
            }""")
            page.wait_for_function("""() => {
                const el = document.querySelector('#scr-feed');
                return Math.abs(el.scrollLeft - el.clientWidth * 2) < 1;
            }""")
            positions = page.evaluate("window.dockPositions")
            assert positions and all(position == x for position in positions)
            expect(dock).to_have_attribute("data-key", feed.locator(".scr").last.get_attribute("data-key"))
            assert msg.bounding_box()["height"] == height
            assert dock.locator("button").first.bounding_box()["x"] == x
            details = feed.locator(".scr").last.locator(".scr-full")
            details.locator("summary").click()
            assert msg.bounding_box()["height"] == height
            for _ in range(3):
                feed.press("ArrowRight")
            page.mouse.move(feed.bounding_box()["x"] + 50, feed.bounding_box()["y"] + 50)
            page.mouse.wheel(800, 0)
            expect(page.locator("body")).to_have_class(re.compile(r"\bin-screens\b"))
            expect(page.locator("#panel-view")).to_have_attribute("data-view", "chat")
            assert page.evaluate("localStorage.getItem('board.view')") != "chat"
            assert msg.bounding_box()["height"] == height
        assert dock.evaluate("el => el.nextElementSibling.id") == "composer"
        OUT.mkdir(parents=True, exist_ok=True)
        screenshots = []
        for focus in ("unfocused", "reply-focused", "decision-focused"):
            if focus == "reply-focused":
                msg.focus()
            elif focus == "decision-focused":
                dock.locator("button").first.focus()
                page.keyboard.press("Tab")
                page.keyboard.press("Shift+Tab")
                assert dock.locator("button").first.evaluate("el => el.matches(':focus-visible')")
            else:
                page.evaluate("document.activeElement.blur()")
            spacing = msg.evaluate("""el => {
                const outside = node => {
                    const style = getComputedStyle(node);
                    return style.outlineStyle === 'none' ? 0 :
                        Math.max(0, parseFloat(style.outlineWidth) + parseFloat(style.outlineOffset));
                };
                const buttons = [...document.querySelectorAll('#scr-actions button')];
                const bottom = Math.max(...buttons.map(button => button.getBoundingClientRect().bottom + outside(button)));
                return {gap: el.getBoundingClientRect().top - outside(el) - bottom,
                        height: el.getBoundingClientRect().height, focused: document.activeElement === el};
            }""")
            assert spacing["gap"] >= 4, (viewport, focus, spacing)
            assert spacing["height"] == (56 if viewport[1] <= 640 else 64)
            assert spacing["focused"] == (focus == "reply-focused")
            print(f"composer {viewport} {focus}: {spacing}")
            capture(page, screenshots, f"composer-gap-{viewport[0]}x{viewport[1]}-{focus}.png", "screens")
        _update_manifest(lambda m: _merge_manifest_media(m, screenshots=screenshots))
        if viewport[0] == 390:
            y = dock.bounding_box()["y"]
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            assert dock.bounding_box()["y"] == y
            page.evaluate("window.scrollTo(0, 0)")
        OUT.mkdir(parents=True, exist_ok=True)
        capture(page, [], f"screens-fixed-{viewport[0]}x{viewport[1]}.png", "screens")
        feed.press("Home")
        page.wait_for_function("document.querySelector('#scr-feed').scrollLeft === 0")
        feed.press("ArrowRight")
        expect(dock).to_have_attribute("data-key", feed.locator(".scr").nth(1).get_attribute("data-key"))
        with page.expect_response("**/api/status") as accepted:
            dock.get_by_role("button", name="accept", exact=True).click()
        assert accepted.value.status == 200
        assert page.request.get("/api/state").json()["threads"]["T1"]["status"] == "done"
        expect(page.locator("body")).to_have_class(re.compile(r"\bin-screens\b"))
        page.locator('#rows [data-snooze-open="T2"]').click()
        with page.expect_response("**/api/snooze") as snoozed:
            page.locator('#rows [data-thread="T2"][data-snooze="1"]').click()
        assert snoozed.value.status == 200
        expect(feed.locator('[data-scr-open="T2"]')).to_have_count(0)
        page.reload()
        expect(feed.locator(".scr")).to_have_count(1)
        expect(feed.locator('[data-scr-open="T2"], [data-scr-open="T3"]')).to_have_count(0)
        assert not errors, errors
        browser.close()


@pytest.mark.parametrize("width", [1440, 390])
@pytest.mark.parametrize("save_blocked", [False, True], ids=["normal-save", "contended-save"])
def test_snoozed_screens(tmp_path, width, save_blocked):
    build(tmp_path)
    OUT.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        opts = {"record_video_dir": str(OUT)} if os.getenv("BOARD_RECORD_UAT") == "1" else {}
        ctx = browser.new_context(viewport={"width": width, "height": 900}, **opts)
        page = ctx.new_page()

        def screens():
            page.bring_to_front()
            toggle = page.locator("#panel-view")
            expect(toggle).to_be_visible()
            if toggle.get_attribute("data-view") == "screens":
                toggle.click()
            expect(page.locator("#scr-feed")).to_be_visible()

        try:
            with server(tmp_path) as (url, _), closing(sqlite3.connect(tmp_path / "board.db")) as blocker:
                page.goto(url + "/#ORCH")
                screens()
                feed = page.locator("#scr-feed")
                feed.press("Home")
                feed.press("ArrowRight")
                tid = feed.locator("[data-scr-open]").nth(1).get_attribute("data-scr-open")
                card = feed.locator(f'[data-scr-open="{tid}"]')
                table = ctx.new_page()
                table.goto(url)
                table.locator('[data-f="need"]').click()
                table.locator(f'[data-snooze-open="{tid}"]').click()
                database = SqliteBoardStore(tmp_path / "board.db")
                if save_blocked:
                    blocker.execute("BEGIN IMMEDIATE")
                with table.expect_response("**/api/snooze") as response:
                    table.locator(f'[data-snooze][data-thread="{tid}"]').first.click()
                assert response.value.status == 200
                until = response.value.json()["until"]
                assert until
                assert page.request.get(url + "/api/state").json()["threads"][tid]["snoozeUntil"] == until
                table.close()
                expect(card).to_have_count(0)
                page.reload()
                screens()
                expect(feed.locator("[data-scr-open]").nth(1)).to_be_attached()
                # Live updates may append cards while End scrolls. Verify the
                # card targeted by this keypress, rather than a moving last index.
                last_key = feed.locator(".scr").last.get_attribute("data-key")
                feed.press("End")
                expect(card).to_have_count(0)
                expect(page.locator("#scr-actions")).to_have_attribute("data-key", last_key)
                expect(feed.locator(f'[data-key="{last_key}"]')).to_be_in_viewport(ratio=0.95)
                expect(page.locator("body")).to_have_class(re.compile(r"\bin-screens\b"))
                capture(page, [], f"snooze-{width}{'-contended' if save_blocked else ''}.png", "screens")
                if save_blocked:
                    saved = database.get_thread(tid)
                    assert saved is not None and "snoozeUntil" not in saved[0]
                    blocker.rollback()
                # HTTP/SSE confirm memory; the coalescing writer commits separately.
                # Observe that commit before the fixture terminates the process.
                deadline = time.monotonic() + 10
                while True:
                    saved = database.get_thread(tid)
                    assert saved is not None
                    if saved[0].get("snoozeUntil") == until or time.monotonic() >= deadline:
                        break
                    time.sleep(.05)
                assert saved[0]["snoozeUntil"] == until
            with server(tmp_path, reset=False) as (url, _):
                page.goto(url + "/#ORCH")
                screens()
                assert page.request.get(url + "/api/state").json()["threads"][tid]["snoozeUntil"] == until
                expect(card).to_have_count(0)
                table = ctx.new_page()
                table.goto(url)
                table.locator('[data-f="waiting"]').click()
                table.locator(f'[data-snooze-open="{tid}"]').click()
                with table.expect_response("**/api/snooze") as response:
                    table.locator(f'[data-snooze="0"][data-thread="{tid}"]').click()
                assert response.value.status == 200 and response.value.json()["until"] is None
                expect(card).to_have_count(1)
        finally:
            ctx.close()
            browser.close()


def test_incremental_save_latency(tmp_path):
    """Time synchronous save_and_push including publication and real DB commits."""
    subprocess.run([sys.executable, "-I", "-c", """
import statistics, sys, time
sys.path.insert(0, ".")
from board import store
store.state.update(
    threads={f"T{i}": dict(id=f"T{i}", title=f"Check invoice {i}", status="done",
                          goal="verify " * 128, options=[]) for i in range(1000)},
    messages=[dict(id=str(j), thread=f"T{j//10}", state="answered", text=f"Check invoice {j}",
                   answer="Checked ledger totals. " * 40, at=store.now()) for j in range(10000)])
store.state["messages"][-1].update(state="running")
store.save_and_push()
times = []
for j in range(12):
    store.state["messages"][-1]["live"] = str(j)
    store.state["threads"]["T999"]["title"] = str(j)
    start = time.perf_counter()
    store.save_and_push()
    times.append((time.perf_counter() - start) * 1000)
print("save_and_push median %.1f ms, max %.1f ms" % (statistics.median(times), max(times)))
assert statistics.median(times) < 250, times
assert store.load() == store.state
"""], cwd=ROOT, env=dict(os.environ, BOARD_DATA=str(tmp_path), BOARD_CANARY="0"), check=True)


@pytest.mark.parametrize("width", [1440, 390])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_thread_view_and_latest_message(tmp_path, width, theme):
    from continuity.stand_in import make_claude

    build(tmp_path)
    ctl = tmp_path / "provider.json"
    ctl.write_text(json.dumps({"dir": str(tmp_path / "provider")}), encoding="utf-8")
    path = tmp_path / "state.json"
    state = json.loads(path.read_text())
    ids = ("T509", "T541", "T512", "T508", "ORCH", "T1")
    state["threads"] = {tid: state["threads"][tid] for tid in ids}
    state["permissions"] = []
    state["threads"]["T1"].update(engine="claude", driver="board", cwd=str(tmp_path))
    state["messages"] = [m for m in state["messages"] if m["thread"] in ids]
    # Startup clears stale runs. A recent answer awaiting its summary is working.
    next(m for m in reversed(state["messages"]) if m["thread"] == "T541")["answeredAt"] = time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    state["threads"]["T512"]["hold"] = {"by": "user", "why": "Waiting for review", "stop": True}
    state["threads"]["T508"]["snoozeUntil"] = "2999-01-01T00:00:00Z"
    state["messages"] = [m for m in state["messages"] if m["thread"] != "T1"]
    for i in range(65):
        stamp = f"2026-01-01T12:{i // 60:02}:{i % 60:02}Z"
        state["messages"].append(dict(id=f"long{i:02}", thread="T1", state="answered", principal="user",
                                      at=stamp, answeredAt=stamp, text=f"Question {i}",
                                      title=f"Result {i}", subtitle="Export checked", summary="Totals match",
                                      answer=f"Answer {i} " + "Detailed report. " * 250))
    path.write_text(json.dumps(state))
    with server(tmp_path, claude=make_claude(tmp_path / "bin"), settings={"agents": "claude"},
                overrides={"FAKE_CLAUDE_CTL": str(ctl)}) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": width, "height": 844})
        page.add_init_script(f"localStorage.setItem('theme', '{theme}')")
        cdp = page.context.new_cdp_session(page)
        cdp.send("Network.enable")
        page.goto("/#T509")
        threads = page.request.get("/api/state").json()["threads"]
        assert [threads[tid]["tab"] for tid in ids if tid != "ORCH"] == ["need", "working", "paused", "waiting", "done"]
        assert threads["T508"]["snoozeUntil"]
        assert page.locator("html").evaluate("el => el.classList.contains('dark')") == (theme == "dark")
        toggle = page.locator("#panel-view")
        conv = page.locator("#conv")
        card = page.locator('.scr-scroll[data-tid="T1"]')

        def reload_from_table():
            if width == 390:
                page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
                expect(page.locator(".panel")).not_to_be_in_viewport()
            page.reload()

        def bottom():
            expect(conv).to_contain_text("Question 45")
            expect(conv).to_contain_text("Question 64")
            page.wait_for_function("""() => {
                const c = document.querySelector('#conv');
                return c.scrollTop > 0 && Math.abs(c.scrollHeight - c.clientHeight - c.scrollTop) <= 1;
            }""")

        def select(tid, screens, how="click"):
            if how == "keyboard":
                page.locator(f'#rows [data-t="{tid}"]').focus()
                page.keyboard.press("Enter")
            elif how == "hash":
                if screens and width == 390:
                    # Start down at the table, with the panel heading off screen.
                    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
                page.evaluate(f"location.hash = '{tid}'")
            else:
                page.locator(f'#rows [data-t="{tid}"] .row-name').click()
            expect(toggle).to_have_attribute("aria-pressed", str(screens).lower())
            assert page.evaluate("localStorage.getItem('board.view') || 'screens'") == ("screens" if screens else "chat")
            if screens:
                expect(page.locator("#scr-actions")).to_have_attribute("data-key", re.compile(rf"^{tid}\|"))
                expect(page.locator(f'.scr-scroll[data-tid="{tid}"]')).to_have_js_property("scrollTop", 0)
            else:
                expect(conv).to_be_visible()
                expect(page.locator("#msg")).to_have_attribute("placeholder", re.compile("orchestrator" if tid == "ORCH" else tid))

        for screens in (True, False):
            page.locator('[data-f="all"]').click()
            for n, tid in enumerate(ids):
                select(tid, screens, ("click", "keyboard", "hash")[n % 3])
            if screens:
                expect(card.locator(".scr-h")).to_have_text("Result 64")
                expect(card.locator(".scr-h")).to_be_in_viewport(ratio=1)
                capture(page, [], f"thread-hash-{width}-{theme}.png", "screens")
                expect(card.locator(".scr-sub")).to_have_text("Export checked")
                expect(card.locator(".scr-body")).to_contain_text("Totals match")
                expect(card.locator(".scr-fulltext")).to_contain_text("Answer 64")
                card.locator(".scr-full summary").click()
                expect(card.locator(".scr-fulltext")).to_be_visible()
                card.evaluate("c => c.scrollTop = c.scrollHeight")
                assert card.evaluate("c => c.scrollTop") > 0
                page.locator('[data-scr-open="T1"]').click()
                expect(toggle).to_have_attribute("aria-pressed", "true")
                expect(card).to_have_js_property("scrollTop", 0)
                reload_from_table()
                expect(toggle).to_have_attribute("aria-pressed", "true")
                expect(card.locator(".scr-h")).to_have_text("Result 64")
                expect(card.locator(".scr-h")).to_be_in_viewport(ratio=1)
                expect(card).to_have_js_property("scrollTop", 0)
                capture(page, [], f"reload-screens-{width}-{theme}.png", "screens")
                toggle.click()
        bottom()
        reload_from_table()
        expect(toggle).to_have_attribute("aria-pressed", "false")
        bottom()
        expect(conv.locator('[data-mid="long64"] .sum-title')).to_be_in_viewport(ratio=1)
        capture(page, [], f"reload-chat-{width}-{theme}.png", "chat")
        expect(conv.locator(".screen.done")).to_have_count(1)
        assert page.request.post("/api/status", headers={"Origin": url}, data={"thread": "T1", "status": "need"}).ok
        expect(conv.locator(".screen.done")).to_have_count(0)
        bottom()
        select("ORCH", False)
        select("T1", False)
        bottom()
        expect(conv).not_to_contain_text("Question 24")
        conv.evaluate("c => c.scrollTop = 0")
        expect(conv).to_contain_text("Question 25")
        with page.expect_response("**/api/history?thread=T1&before=*"):
            conv.evaluate("c => c.scrollTop = 0")
        expect(conv).to_contain_text("Question 24")
        assert conv.evaluate("c => c.scrollTop > 0 && c.scrollTop + c.clientHeight < c.scrollHeight")
        reading = conv.evaluate("c => c.scrollTop")
        assert page.request.post("/api/status", headers={"Origin": url}, data={"thread": "T1", "status": "done"}).ok
        expect(conv.locator(".screen.done")).to_have_count(1)
        assert abs(conv.evaluate("c => c.scrollTop") - reading) <= 1
        page.evaluate("location.hash = 'ORCH'")
        expect(page.locator("#msg")).to_have_attribute("placeholder", re.compile("orchestrator"))
        page.evaluate("location.hash = 'T1'")
        bottom()
        # Send outside the page so only the real Board stream can deliver the new turn.
        frames = []
        cdp.on("Network.eventSourceMessageReceived", lambda event: frames.append(event["data"]))
        response = page.request.post("/api/send", headers={"Origin": url},
                                     data={"thread": "T1", "text": "Check the latest invoice"})
        assert response.ok
        mid = response.json()["id"]
        answer = conv.locator(f'[data-mid="{mid}"]')
        expect(answer).to_contain_text("The controlled provider completed its step.", timeout=15000)
        assert any(mid in frame and "Check the latest invoice" in frame for frame in frames)
        bottom()
        expect(answer).to_be_in_viewport(ratio=1)
        capture(page, [], f"new-message-{width}-{theme}.png", "chat")
        browser.close()


def test_proposal_buttons_and_left_hand_shortcuts(tmp_path):
    """Left-hand shortcuts A, S, D, Y/Z, X, C trigger accept/options 1..6 and never fire in editable controls."""
    OUT.mkdir(parents=True, exist_ok=True)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def six_opts(prefix):
        return [
            {"label": f"{prefix} primary", "text": f"{prefix}: run primary action", "rec": True},
            {"label": f"{prefix} second", "text": f"{prefix}: run second action", "rec": False},
            {"label": f"{prefix} third", "text": f"{prefix}: run third action", "rec": False},
            {"label": f"{prefix} fourth", "text": f"{prefix}: run fourth action", "rec": False},
            {"label": f"{prefix} fifth", "text": f"{prefix}: run fifth action", "rec": False},
            {"label": f"{prefix} sixth", "text": f"{prefix}: run sixth action", "rec": False},
        ]

    state = {
        "threads": {
            "ORCH": {"id": "ORCH", "title": "orchestrator", "status": "need", "driver": "board", "run": "idle",
                     "cwd": str(tmp_path), "updated": now, "options": []},
            "T911": {"id": "T911", "title": "QWERTZ Y test", "status": "need", "driver": "board", "run": "idle",
                     "cwd": str(tmp_path), "updated": now, "needs": "Pick one of 6 paths", "options": six_opts("T911")},
            "T912": {"id": "T912", "title": "QWERTY Z test", "status": "need", "driver": "board", "run": "idle",
                     "cwd": str(tmp_path), "updated": now, "needs": "Pick one of 6 paths", "options": six_opts("T912")},
            "T913": {"id": "T913", "title": "Slot S test", "status": "need", "driver": "board", "run": "idle",
                     "cwd": str(tmp_path), "updated": now, "needs": "Pick path", "options": six_opts("T913")},
            "T914": {"id": "T914", "title": "Slot D test", "status": "need", "driver": "board", "run": "idle",
                     "cwd": str(tmp_path), "updated": now, "needs": "Pick path", "options": six_opts("T914")},
            "T915": {"id": "T915", "title": "Slot X test", "status": "need", "driver": "board", "run": "idle",
                     "cwd": str(tmp_path), "updated": now, "needs": "Pick path", "options": six_opts("T915")},
            "T916": {"id": "T916", "title": "Slot C test", "status": "need", "driver": "board", "run": "idle",
                     "cwd": str(tmp_path), "updated": now, "needs": "Pick path", "options": six_opts("T916")},
            "T917": {"id": "T917", "title": "Slot A primary", "status": "need", "driver": "board", "run": "idle",
                     "cwd": str(tmp_path), "updated": now, "needs": "Pick path", "options": six_opts("T917")[:3]},
            "T918": {"id": "T918", "title": "Goal reached screens", "status": "need", "driver": "board", "run": "idle",
                     "complete": True, "cwd": str(tmp_path), "updated": now, "needs": "the goal looks reached: accept as done",
                     "options": six_opts("T918")[:3]},
            "T919": {"id": "T919", "title": "Goal reached chat", "status": "need", "driver": "board", "run": "idle",
                     "complete": True, "cwd": str(tmp_path), "updated": now, "needs": "the goal looks reached: accept as done",
                     "options": six_opts("T919")[:2]},
        },
        "messages": [
            {"id": f"m-{tid}", "thread": tid, "state": "answered", "at": now, "answeredAt": now,
             "text": f"Task for {tid}",
             "answer": (f"Finished {tid}.\nDONE: finished {tid}\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
                        if tid in ("T918", "T919") else f"Report for {tid}"),
             "title": f"Summary {tid}",
             "subtitle": f"Subtitle {tid}", "summary": f"Task: triage {tid}."}
            for tid in ("T911", "T912", "T913", "T914", "T915", "T916", "T917", "T918", "T919")
        ],
        "permissions": [],
    }
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    (tmp_path / "settings.json").write_text(json.dumps({"ci_watch": False, "settle_routine": False, "agents": "claude"}), encoding="utf-8")

    with server(tmp_path, reset=False, claude=tmp_path / "absent-claude") as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": 1440, "height": 900})
        page.goto("/#T911")
        dock = page.locator("#scr-actions")
        expect(dock).to_have_attribute("data-key", re.compile(r"^T911\|"))

        # All 6 proposal buttons render with subtle left-hand key hints A, S, D, Y/Z, X, C.
        btns = dock.locator(".scr-b")
        expect(btns).to_have_count(6)
        assert btns.locator(".kbd-hint").all_text_contents() == ["A", "S", "D", "Y/Z", "X", "C"]
        capture(page, [], "proposal-shortcuts-screens.png", "screens")

        # Q, W, E are intentionally unbound and must not fire any request.
        sent_events = []
        page.on("request", lambda req: sent_events.append(req.url) if "/api/send" in req.url or "/api/status" in req.url else None)
        for key in ("q", "w", "e"):
            page.keyboard.press(key)
        page.wait_for_timeout(120)
        assert not sent_events, f"Q/W/E should not trigger actions: {sent_events}"

        # Typing inside #msg must NEVER trigger shortcuts.
        msg_box = page.locator("#msg")
        msg_box.click()
        msg_box.type("asdyzxc")
        expect(msg_box).to_have_value("asdyzxc")
        assert not sent_events, f"Typing in #msg triggered shortcut: {sent_events}"
        msg_box.fill("")
        msg_box.evaluate("el => el.blur()")

        # Focus inside a contenteditable element must also suppress shortcuts.
        page.evaluate("""() => {
            const ce = document.createElement('div');
            ce.id = 'ce-guard';
            ce.setAttribute('contenteditable', 'true');
            document.body.appendChild(ce);
            ce.focus();
        }""")
        page.keyboard.press("a")
        page.wait_for_timeout(100)
        assert not sent_events, f"Contenteditable triggered shortcut: {sent_events}"
        page.evaluate("document.getElementById('ce-guard')?.remove()")

        def open_card(tid):
            page.locator(f'#rows [data-t="{tid}"] .row-name').click()
            expect(dock).to_have_attribute("data-key", re.compile(rf"^{tid}\|"))

        def press_and_verify_send(tid, key, expected_text):
            open_card(tid)
            with page.expect_response("**/api/send") as resp:
                page.keyboard.press(key)
            assert resp.value.status == 200
            msgs = page.request.get("/api/state").json()["messages"]
            assert any(m["thread"] == tid and m.get("text") == expected_text for m in msgs), (tid, key, expected_text)

        # Verify Y (German QWERTZ) and Z (English QWERTY) BOTH trigger slot 4, plus A, S, D, X, C.
        press_and_verify_send("T911", "y", "T911: run fourth action")
        press_and_verify_send("T912", "z", "T912: run fourth action")
        press_and_verify_send("T913", "s", "T913: run second action")
        press_and_verify_send("T914", "d", "T914: run third action")
        press_and_verify_send("T915", "x", "T915: run fifth action")
        press_and_verify_send("T916", "c", "T916: run sixth action")
        press_and_verify_send("T917", "a", "T917: run primary action")
        # Pressing A after focusing #scr-feed must never draw a focus-visible outline around the card deck.
        page.locator("#scr-feed").focus()
        page.wait_for_timeout(80)
        assert page.locator("#scr-feed").evaluate("el => getComputedStyle(el).outlineStyle") == "none"
        capture(page, [], "proposal-shortcuts-after-a.png", "screens")

        # Complete thread in Screens: Accept is slot 0 (A) and fits cleanly; pressing A marks it done.
        open_card("T918")
        expect(dock.locator(".scr-b")).to_have_count(4)
        assert dock.locator(".scr-b .kbd-hint").all_text_contents() == ["A", "S", "D", "Y/Z"]
        assert_accept_text_fits(dock.locator(".accept-button"))
        with page.expect_response("**/api/status") as resp:
            page.keyboard.press("a")
        assert resp.value.status == 200
        assert page.request.get("/api/state").json()["threads"]["T918"]["status"] == "done"

        # Chat view triage: A accepts when composer is not focused, and never fires while typing in #msg.
        page.locator("#panel-view").click()
        page.locator('#rows [data-t="T919"] .row-name').click()
        quick = page.locator("#quick")
        expect(quick).to_be_visible()
        assert quick.locator(".button .kbd-hint").all_text_contents() == ["A", "S", "D"]
        msg_box.click()
        msg_box.type("a")
        expect(msg_box).to_have_value("a")
        assert page.request.get("/api/state").json()["threads"]["T919"]["status"] == "need"
        msg_box.fill("")
        msg_box.evaluate("el => el.blur()")
        with page.expect_response("**/api/status") as resp:
            page.keyboard.press("a")
        assert resp.value.status == 200
        assert page.request.get("/api/state").json()["threads"]["T919"]["status"] == "done"
        page.locator("#conv").focus()
        assert page.locator("#conv").evaluate("el => getComputedStyle(el).outlineStyle") == "none"
        browser.close()


def test_stagnant_limbo_threads_surface_in_needs_you_and_snooze_resurfaces(tmp_path):
    """Parked 3-retry, outside outage, 10-continue brake, and non-done hold surface in Needs You;
    legitimate waitFor stays in Waiting; snooze moves to Waiting and wake/expiry returns to Needs You."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    future = "2099-01-01T00:00:00Z"
    threads = {
        "ORCH": {"id": "ORCH", "title": "orchestrator", "status": "done", "driver": "board", "run": "idle",
                 "hold": {"by": "user", "why": "isolated browser test", "at": stamp}},
        "T1": {"id": "T1", "title": "Azure outage", "status": "need", "driver": "board", "run": "idle", "updated": stamp,
               "needs": "", "options": [],
               "parked": {"on": "outside", "note": "Azure quota exceeded", "why": "external outage", "at": stamp}},
        "T2": {"id": "T2", "title": "Continue brake", "status": "need", "driver": "board", "run": "idle", "updated": stamp,
               "needs": "", "options": [],
               # past its end and still stopped: stagnant, so it shows (a brake still resting is waiting)
               "limit": {"until": "2001-01-01T00:00:00Z", "rest": "brake", "why": "brake: 10 automatic continues in a row (limit 10)"},
               "parked": {"on": "board", "note": "a brake of the decision engine", "at": stamp}},
        "T3": {"id": "T3", "title": "Held task", "status": "need", "driver": "board", "run": "idle", "updated": stamp,
               "needs": "", "options": [],
               "hold": {"by": "orchestrator", "why": "needs operator direction", "at": stamp}},
        "T4": {"id": "T4", "title": "Exhausted handoff", "status": "need", "driver": "board", "run": "idle", "updated": stamp,
               "needs": "", "options": [],
               "handoff": {"item": "missing live proof", "at": stamp},
               "parked": {"on": "orchestrator", "note": "missing live proof", "at": stamp}},
        "T5": {"id": "T5", "title": "Waiting on upstream", "status": "need", "driver": "board", "run": "idle", "updated": stamp,
               "needs": "", "options": [],
               "waitFor": {"text": "it is 01 Jan 2099, 00:00", "conds": [{"at": future}], "set": stamp},
               "parked": {"on": "outside", "note": "upstream wait", "at": stamp}},
    }
    messages = [{"id": "m-orch-3", "thread": "ORCH", "state": "answered", "at": stamp, "answeredAt": stamp, "answer": "Noted."}]
    state = {
        "threads": threads,
        "messages": messages,
        "permissions": [],
        "orchRounds": {
            "on": False,
            "seen": {"T4": {"msg": "m-orch-3", "misses": 2, "handoff": {"item": "missing live proof", "at": stamp}}},
        },
    }
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": 1440, "height": 900})
        page.goto("/")
        for tid in ("T1", "T2", "T4"):
            row = page.locator(f'#rows tr[data-t="{tid}"]')
            expect(row).to_be_visible()
            expect(row.locator(f'[data-snooze-open="{tid}"]')).to_be_visible()
            expect(row.locator(f'[data-act-status="done"][data-thread="{tid}"]')).to_be_visible()
        expect(page.locator('#rows tr[data-t="T4"]')).to_contain_text("continue")
        expect(page.locator('#rows tr[data-t="T4"]')).to_contain_text("retry")
        expect(page.locator('#rows tr[data-t="T3"]')).to_have_count(0)
        expect(page.locator('#rows tr[data-t="T5"]')).to_have_count(0)

        page.locator('[data-f="paused"]').click()
        t3_row = page.locator('#rows tr[data-t="T3"]')
        expect(t3_row).to_be_visible()
        expect(t3_row.locator('[data-snooze-open="T3"]')).to_be_visible()
        expect(t3_row.locator('[data-act-status="done"][data-thread="T3"]')).to_be_visible()

        page.locator('[data-f="waiting"]').click()
        expect(page.locator('#rows tr[data-t="T5"]')).to_be_visible()

        # Snooze T1 from Needs You -> moves to Waiting; wake -> returns to Needs You.
        page.locator('[data-f="need"]').click()
        page.locator('#rows [data-snooze-open="T1"]').click()
        with page.expect_response("**/api/snooze") as resp:
            page.locator('#rows [data-snooze="1"][data-thread="T1"]').click()
        assert resp.value.status == 200
        expect(page.locator('#rows tr[data-t="T1"]')).to_have_count(0)

        page.locator('[data-f="waiting"]').click()
        expect(page.locator('#rows tr[data-t="T1"]')).to_be_visible()
        page.locator('#rows [data-snooze-open="T1"]').click()
        with page.expect_response("**/api/snooze") as resp:
            page.locator('#rows [data-snooze="0"][data-thread="T1"]').click()
        assert resp.value.status == 200
        expect(page.locator('#rows tr[data-t="T1"]')).to_have_count(0)

        page.locator('[data-f="need"]').click()
        expect(page.locator('#rows tr[data-t="T1"]')).to_be_visible()
        browser.close()



# Performance and timeout behavior stays in this browser module. The helper uses
# production HTTP/store/processes, doubling only the external paid provider CLI.
sys.path.insert(0, str(ROOT / "tests"))
from test_relay_live import RelayBoard
from test_server_restart_http import FullBoard
from process_security import suspended_process


class SendTimeout(RelayBoard):
    def test_unresponsive_board_preserves_input_and_replays_once_after_recovery(self):
        initial = 'Keep the actual run busy. FAKE-SLOW 120'
        code, output = self.call('send', 'T5', initial)
        self.assertEqual(code, 0, output)
        self.addCleanup(self.request, '/api/threads/hold', {'thread': 'T5', 'why': 'test cleanup', 'stop': True})
        text = 'Retain this follow-up through an actual HTTP timeout'
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv('BOARD_CHROMIUM'))
            try:
                page = browser.new_page(viewport={'width': 970, 'height': 850})
                page.goto(self.origin + '/#T5', wait_until='domcontentloaded')
                expect(page.locator('#live')).to_have_class(re.compile(r'\bon\b'))
                if not page.locator('#conv').is_visible():
                    page.locator('#panel-view').click()
                expect(page.locator('#msg')).to_be_enabled()
                # Verify the real interpreter PID is this fixture's process (a
                # Windows venv launcher may itself have a different PID).
                self.assertTrue(self.evaluate('from board import peers; '
                                             'print(json.dumps(int(sys.argv[2]) in peers.ancestry(int(sys.argv[3]))))',
                                             self.proc.pid, self.server_pid))
                page.locator('#msg').fill(text)
                page.evaluate("() => document.fonts ? document.fonts.ready : Promise.resolve()")
                with suspended_process(self.server_pid):
                    with page.expect_request('**/api/send') as sent:
                        page.locator('#msg').press('Enter')
                    body = sent.value.post_data_json
                    request_id = body['request_id']
                    page.wait_for_function("""() => {
                        const out = JSON.parse(localStorage.getItem('board.outbox') || '[]');
                        return out.length === 1;
                    }""", timeout=25000)
                    outbox = page.evaluate("JSON.parse(localStorage.getItem('board.outbox'))")
                    self.assertEqual((outbox[0]['text'], outbox[0]['request_id']), (text, request_id))
                    expect(page.locator('#msg')).to_be_enabled()
                    expect(page.locator('#orb')).to_be_enabled()
                    OUT.mkdir(parents=True, exist_ok=True)
                    capture(page, [], 'send-timeout-970.png', 'Actual send timeout')
                page.reload(wait_until='domcontentloaded')
                page.wait_for_function("JSON.parse(localStorage.getItem('board.outbox') || '[]').length === 0",
                                       timeout=25000)
                saved = self.snapshot()
                followups = [m for m in saved['messages'] if m.get('text') == text]
                self.assertEqual(len(followups), 1)
                _, raw = self.request('/api/send', body, bearer=True)
                self.assertEqual(json.loads(raw)['id'], followups[0]['id'])
                self.assertEqual(len([m for m in self.snapshot()['messages'] if m.get('text') == text]), 1)
                self.assertEqual(len([m for m in saved['messages'] if m.get('text') == initial]), 1)
            finally:
                browser.close()


    def test_real_hung_upload_clears_busy_attachment_and_keeps_composer_usable(self):
        code, output = self.call('send', 'T5', 'Actual busy run FAKE-SLOW 180')
        self.assertEqual(code, 0, output)
        self.addCleanup(self.request, '/api/threads/hold', {'thread': 'T5', 'why': 'test cleanup', 'stop': True})
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv('BOARD_CHROMIUM'))
            try:
                page = browser.new_page(viewport={'width': 390, 'height': 850})
                page.goto(self.origin + '/#T5', wait_until='domcontentloaded')
                expect(page.locator('#live')).to_have_class(re.compile(r'\bon\b'))
                if not page.locator('#conv').is_visible():
                    page.locator('#panel-view').click()
                page.locator('[data-f="working"]').click()
                page.evaluate('document.fonts.ready')
                transfer = page.evaluate_handle("""() => {
                    const data = new DataTransfer();
                    data.items.add(new File(['actual attachment bytes'], 'timeout.txt', {type:'text/plain'}));
                    return data;
                }""")
                with suspended_process(self.server_pid):
                    with page.expect_request('**/api/upload?**'):
                        page.dispatch_event('.panel', 'drop', {'dataTransfer': transfer})
                        expect(page.locator('#att-tray .busy')).to_have_count(1)
                    with page.expect_request('**/api/pin'):
                        page.locator('[data-pin="T5"]').click()
                    expect(page.locator('#p-sub')).to_contain_text("didn't answer within 15 s", timeout=25000)
                    expect(page.locator('#p-sub')).to_contain_text('look at the thread')
                    # Wait for the shipped minute-long upload timeout, without
                    # substituting fetch, AbortController, timers or handlers.
                    expect(page.locator('#att-tray')).to_be_hidden(timeout=65000)
                    expect(page.locator('#p-sub')).to_contain_text('attach it again')
                    expect(page.locator('#msg')).to_be_enabled()
                    expect(page.locator('#orb')).to_be_enabled()
                    OUT.mkdir(parents=True, exist_ok=True)
                    page.locator('#p-sub').scroll_into_view_if_needed()
                    capture(page, [], 'upload-timeout-390.png', 'Actual upload timeout')
                expect(page.locator('#live')).to_have_class(re.compile(r'\bon\b'))
                with page.expect_response('**/api/upload?**') as response:
                    page.dispatch_event('.panel', 'drop', {'dataTransfer': transfer})
                self.assertEqual(response.value.status, 200)
                uploaded = response.value.json()
                expect(page.locator('#att-tray .att-chip:not(.busy)')).to_have_count(1)
                self.assertEqual(Path(uploaded['path']).read_bytes(), b'actual attachment bytes')
                expect(page.locator('#msg')).to_be_enabled()
            finally:
                browser.close()


@pytest.mark.parametrize("width", [1440, 390])
def test_screens_table_order_actions_and_errors(tmp_path, width):
    threads = {"ORCH": dict(id="ORCH", title="Orchestrator", kind="orch", status="need", driver="board", run="idle")}
    messages = []
    for i in range(1, 6):
        tid = f"T{i}"
        threads[tid] = dict(id=tid, title=f"Review export {i}", complete=True, status="need", driver="board",
                            run="idle", updated=f"2026-01-02T10:0{i}:00Z")
        messages.append(dict(id=f"m{i}", thread=tid, state="answered", at=f"2026-01-01T10:0{6-i}:00Z",
                             title=f"Export {i} ready", summary="Totals verified", answer="All rows matched.\nDONE: Verified\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"))
    threads["T2"]["pinned"] = "2026-01-01T12:00:00Z"
    (tmp_path / "state.json").write_text(json.dumps(dict(threads=threads, messages=messages, permissions=[],
                                                        orchRounds={"on": False})), encoding="utf-8")
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": width, "height": 900})
        page.goto("/#T2")
        rows = page.locator("#rows tr[data-t]")
        feed = page.locator("#scr-feed")
        dock = page.locator("#scr-actions")
        accept = dock.get_by_role("button", name="accept", exact=True)

        def order():
            page.wait_for_function("""() => {
                const rows = [...document.querySelectorAll('#rows tr[data-t]')].map(e => e.dataset.t);
                const cards = [...document.querySelectorAll('#scr-feed [data-scr-open]')].map(e => e.dataset.scrOpen);
                return rows.length && JSON.stringify(cards) === JSON.stringify(rows);
            }""")
            return rows.evaluate_all("els => els.map(el => el.dataset.t)")

        def active(tid):
            expect(dock).to_have_attribute("data-key", re.compile(rf"^{tid}\|"))
            expect(feed.locator(f'[data-scr-open="{tid}"]')).to_be_in_viewport()
            expect(page.locator(f'#rows [data-t="{tid}"]')).to_have_attribute("aria-selected", "true")

        expect(rows).to_have_count(6)
        assert order() == ["ORCH", "T2", "T5", "T4", "T3", "T1"]
        active("T2")
        feed.press("ArrowRight")
        active("T5")
        # A real SSE update inserts a pinned row before the selected card.
        assert page.request.post("/api/pin", headers={"Origin": url}, data={"thread": "T1", "on": True}).ok
        expect(rows.nth(2)).to_have_attribute("data-t", "T1")
        assert order()[3:5] == ["T5", "T4"]
        active("T5")
        # Only the rejected requests are intercepted. Manual completion normally
        # dismisses pending delivery, so force this specific HTTP conflict.
        for button, reason in [(page.locator('[data-t="T5"] .done-ico[data-act-status]'), "user message pending"),
                               (accept, "pending review")]:
            page.route("**/api/status", lambda route, _request=None, reason=reason: route.fulfill(status=409, json={"error": reason}), times=1)
            button.click()
            expect(page.locator("#p-sub")).to_contain_text(reason)
            expect(page.locator("#p-sub")).to_be_in_viewport()
            active("T5")
            expect(button).to_be_enabled()
        OUT.mkdir(parents=True, exist_ok=True)
        capture(page, [], f"screens-error-{width}.png", "Screens action error")
        for current, following in [("T5", "T4"), ("T4", "T3")]:
            active(current)
            with page.expect_response("**/api/status") as response:
                accept.click()
            assert response.value.ok
            expect(page.locator(f'#rows [data-t="{current}"]')).to_have_count(0)
            order()
            active(following)
        # Reorder after both acknowledgments and cross the old delayed advance.
        assert page.request.post("/api/pin", headers={"Origin": url}, data={"thread": "T2", "on": False}).ok
        expect(rows.nth(1)).to_have_attribute("data-t", "T1")
        order()
        page.wait_for_timeout(650)
        active("T3")
        page.locator('[data-f="done"]').click()
        expect(rows).to_have_count(3)
        assert set(order()) == {"ORCH", "T4", "T5"}
        browser.close()


class RestartMenu(FullBoard):
    def server_pid(self):
        if os.name != "nt":
            return super().server_pid()
        from board import peers
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as conn:
            client_port = conn.getsockname()[1]
            for _ in range(5):
                pid = peers.owner(self.port, client_port)
                if isinstance(pid, int) and pid > 0:
                    return pid
                time.sleep(0.05)
        return None

    def test_real_restart_check_aborts_a_hung_request_then_reloads_with_draft(self):
        previous = self.until(self.server_pid, lambda pid: isinstance(pid, int))
        draft = 'Keep this unsent draft through the actual menu restart'
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv('BOARD_CHROMIUM'))
            try:
                page = browser.new_page(viewport={'width': 970, 'height': 850})
                page.add_init_script("""
                    window.__restartGate = new Promise(resolve => { window.releaseRestartReceipt = resolve; });
                    const originalFetch = window.fetch;
                    window.fetch = async (...args) => {
                        const response = await originalFetch(...args);
                        const url = typeof args[0] === 'string' ? args[0] : (args[0] && args[0].url) || '';
                        if (url.endsWith('/api/restart')) await window.__restartGate;
                        return response;
                    };
                """)
                page.goto(self.origin + '/#T5', wait_until='domcontentloaded')
                expect(page.locator('#live')).to_have_class(re.compile(r'\bon\b'))
                if not page.locator('#conv').is_visible():
                    page.locator('#panel-view').click()
                page.locator('#msg').fill(draft)
                page.locator('#menu-btn').click()
                # Hold recovery traffic at the browser network boundary while the
                # real replacement PID is located. Otherwise a fast recovery can
                # reload before the test has suspended the replacement server.
                cdp = page.context.new_cdp_session(page)
                cdp.send('Fetch.enable', {'patterns': [{'urlPattern': '*/api/state', 'requestStage': 'Request'}]})
                with page.expect_navigation(wait_until='domcontentloaded', timeout=40000):
                    page.locator('[data-menu="restart"]').click()
                    replacement = self.until(self.server_pid, lambda pid: isinstance(pid, int) and pid != previous)
                    with suspended_process(replacement):
                        cdp.send('Fetch.disable')
                        page.evaluate("window.releaseRestartReceipt && window.releaseRestartReceipt()")
                        # Observe a fresh, unintercepted request reaching the real
                        # suspended server, then its own shipped timeout/abort.
                        request = page.wait_for_event('request',
                                                      predicate=lambda request: request.url.endswith('/api/state'),
                                                      timeout=8000)
                        failed = page.wait_for_event('requestfailed',
                                                     predicate=lambda failed: failed == request,
                                                     timeout=5000)
                        self.assertIn('ABORTED', failed.failure.upper())
                    if os.name != "nt":
                        self.assertTrue(self.evaluate('from board import peers; '
                                                     'print(json.dumps(int(sys.argv[2]) in peers.ancestry(int(sys.argv[3]))))',
                                                     self.proc.pid, replacement))
                    else:
                        self.assertNotEqual(replacement, previous)
                        self.assertTrue(self.evaluate('from board import peers; '
                                                     'chain = peers.ancestry(int(sys.argv[2])); '
                                                     'print(json.dumps(bool(chain) and chain[0] == int(sys.argv[2])))',
                                                     replacement))
                expect(page).to_have_url(self.origin + '/#T5')
                if not page.locator('#conv').is_visible():
                    page.locator('#panel-view').click()
                expect(page.locator('#msg')).to_have_value(draft)
                expect(page.locator('#msg')).to_be_enabled()
                self.assertEqual(self.request('/api/state')[0]['Content-Type'], 'application/json')
                self.assertFalse(self.snapshot()['messages'])
                OUT.mkdir(parents=True, exist_ok=True)
                for width in (970, 390):
                    page.set_viewport_size({'width': width, 'height': 850})
                    expect(page.locator('#msg')).to_have_value(draft)
                    capture(page, [], f'restart-draft-{width}.png', 'Draft after actual Board restart')
            finally:
                browser.close()


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
def test_hides_internal_kitchen_prompts_in_chat_and_screens(tmp_path, width, height):
    OUT.mkdir(parents=True, exist_ok=True)
    stamp = "2026-12-16T15:00:00Z"
    tid = "T10"
    state = {
        "threads": {
            "ORCH": {"id": "ORCH", "title": "orchestrator", "status": "need", "driver": "board", "run": "idle", "updated": stamp},
            tid: {"id": tid, "title": "Panel cleanup check", "status": "need", "driver": "board", "run": "idle",
                  "updated": stamp, "needs": "Confirm the fix?",
                  "options": [{"label": "Ship it", "text": "Ship it", "rec": True}]},
        },
        "messages": [
            {"id": "m1", "thread": tid, "at": "2026-12-16T14:50:00Z", "answeredAt": "2026-12-16T14:51:00Z",
             "state": "answered", "text": "Fix the panel layout", "answer": "Applied first pass.\nDONE: First pass\nLEFT: Verify\nNEEDS YOU: none\nGOAL REACHED: no",
             "title": "First pass", "subtitle": "Ready", "summary": "Applied first pass."},
            {"id": "order", "thread": tid, "at": "2026-12-16T14:51:00Z", "answeredAt": "2026-12-16T14:52:00Z",
             "state": "answered", "from_agent": True, "decider": "orchestrator", "ref": "ord999",
             "text": "Orchestrator: INTERNAL ORDER", "answer": "Checked the layout."},
            {"id": "m2", "thread": tid, "at": "2026-12-16T14:52:00Z", "answeredAt": "2026-12-16T14:53:00Z",
             "state": "answered", "by_orch": True, "decider": "engine", "orch_kind": "continue", "ref": "dec999",
             "text": "Decision: INTERNAL KITCHEN PROMPT MUST NOT APPEAR IN PANEL",
             "orch_reason": "Failed Ubuntu checks remain actionable.",
             "answer": "Cleaned internal noise.\nDONE: Cleaned noise\nLEFT: Confirm\nNEEDS YOU: Confirm the fix?\nGOAL REACHED: no",
             "title": "Panel Ready", "subtitle": "Confirm the fix?", "summary": "Cleaned internal noise."},
            {"id": "m3", "thread": tid, "at": "2026-12-16T14:54:00Z", "answeredAt": "2026-12-16T14:54:00Z",
             "state": "answered", "review": "quality", "by_orch": True, "orch_kind": "review",
             "text": "Independent quality review (14:54)", "answer": "VERDICT: pass"},
        ],
        "permissions": [],
        # A review round over the waiting thread would post to the orchestrator and move the screens to its card.
        "orchRounds": {"on": False},
    }
    SqliteBoardStore(tmp_path / "board.db").write_state(state)
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": width, "height": height})
        page.add_init_script("localStorage.setItem('board.view', 'chat')")
        page.goto(f"/#{tid}")
        expect(page.locator("#conv")).to_contain_text("Fix the panel layout")
        expect(page.locator("#conv")).to_contain_text("Cleaned internal noise.")
        expect(page.locator("#conv")).not_to_contain_text("INTERNAL KITCHEN PROMPT MUST NOT APPEAR")
        expect(page.locator("#conv")).not_to_contain_text("decision engine")
        expect(page.locator("#conv")).not_to_contain_text("INTERNAL ORDER")
        expect(page.locator("#conv")).to_contain_text("Checked the layout.")
        expect(page.locator("#conv")).not_to_contain_text("ord999")
        expect(page.locator("#conv")).not_to_contain_text("dec999")
        expect(page.locator("#conv")).not_to_contain_text("Independent quality review (14:54)")
        capture(page, [], f"kitchen-hidden-chat-{width}.png", "work chat")

        page.locator("#panel-view").click()
        expect(page.locator("#screens")).to_contain_text("Panel Ready")
        earlier = page.locator(f'details[data-full="scr-hist:{tid}"]').first
        earlier.locator("summary").click()
        hist = page.locator(f'[data-history="{tid}"]').first
        expect(hist).to_contain_text("Fix the panel layout")
        expect(hist).not_to_contain_text("INTERNAL KITCHEN PROMPT MUST NOT APPEAR")
        expect(hist).not_to_contain_text("decision engine")
        expect(hist).not_to_contain_text("INTERNAL ORDER")
        expect(hist).to_contain_text("Checked the layout.")
        expect(hist).not_to_contain_text("ord999")
        expect(hist).not_to_contain_text("dec999")
        capture(page, [], f"kitchen-hidden-screens-{width}.png", "work history")
        browser.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_late_send_receipt_preserves_streamed_message(tmp_path, width):
    from continuity.stand_in import make_claude
    ctl = tmp_path / "provider.json"
    ctl.write_text(json.dumps({"dir": str(tmp_path / "provider")}), encoding="utf-8")
    thread = dict(id="T10", title="Delayed receipt", cwd=str(tmp_path), engine="claude",
                  driver="board", status="working", run="idle", updated="2026-01-01T00:00:00Z")
    SqliteBoardStore(tmp_path / "board.db").write_state(dict(threads={"T10": thread}, messages=[], permissions=[], orchRounds={"on": False}))
    with server(tmp_path, settings={"agents": "claude", "continuity": {}}, claude=make_claude(tmp_path / "bin"),
                overrides={"FAKE_CLAUDE_CTL": str(ctl)}) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": width, "height": 900})
        # Pause the actual HTTP response after admission. SSE and the real runner
        # continue; neither the shipped fetch implementation nor its result changes.
        page.add_init_script("localStorage.setItem('board.view','chat')")
        cdp = page.context.new_cdp_session(page)
        paused = {}
        def hold_receipt(event):
            import base64
            paused["requestId"] = event["requestId"]
            body = cdp.send("Fetch.getResponseBody", {"requestId": event["requestId"]})
            raw = base64.b64decode(body["body"]) if body.get("base64Encoded") else body["body"]
            paused["message"] = json.loads(raw)["message"]
        cdp.on("Fetch.requestPaused", hold_receipt)
        cdp.send("Fetch.enable", {"patterns": [{"urlPattern": "*/api/send", "requestStage": "Response"}]})
        page.goto("/#T10")
        page.locator("#msg").fill("Check receipt ordering")
        page.locator("#orb").click()
        deadline = time.monotonic() + 12
        while "message" not in paused and time.monotonic() < deadline:
            page.wait_for_timeout(20)
        assert "message" in paused, "the real send never returned a receipt"
        receipt = paused["message"]
        assert receipt["state"] == "queued"
        question = page.locator(f'#conv [data-copy="{receipt["id"]}"][data-kind="q"]')
        answer = page.locator(f'#conv .who [data-copy="{receipt["id"]}"][data-kind="a"]')
        expect(answer).to_be_attached(timeout=12000)
        expect(question).to_be_attached()
        capture(page, [], f"late-receipt-{width}-held.png", "answer before send receipt")
        cdp.send("Fetch.continueResponse", {"requestId": paused["requestId"]})
        cdp.send("Fetch.disable")
        expect(page.locator("#msg")).to_have_value("")
        # Sending from Needs You may return the panel to the orchestrator.
        page.locator('.tab[data-f="all"]').click()
        page.locator('#rows [data-t="T10"] .row-name').click()
        expect(question).to_be_attached()
        expect(answer).to_be_attached()
        expect(page.locator("#conv .queued")).to_have_count(0)
        browser.close()


def test_panel_engine_switch_control(tmp_path):
    """The left-rail header carries no engine, session / attach or cards buttons (light, dark, screens, mobile); the engine
    still switches an idle work thread through the row context menu and POST /api/threads/engine, and focus outlines stay clean."""
    fake_agy = tmp_path / "fake-agy.py"
    fake_agy.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n", encoding="utf-8")
    fake_agy.chmod(0o755)
    slow_claude = tmp_path / "slow-claude.py"
    slow_claude.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys, time\n"
        "if '--version' in sys.argv:\n"
        "    print('2.1.100 (Claude Code)', flush=True)\n"
        "    sys.exit(0)\n"
        "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'sess-slow-1'}), flush=True)\n"
        "time.sleep(20)\n",
        encoding="utf-8",
    )
    slow_claude.chmod(0o755)
    now = "2026-12-16T19:00:00Z"
    seed = {
        "threads": {
            "ORCH": {
                "id": "ORCH", "title": "orchestrator", "goal": "oversee threads", "cwd": str(tmp_path),
                "engine": "antigravity", "driver": "board", "status": "need", "run": "idle", "updated": now,
                "needs": "review status", "options": [{"label": "continue", "text": "Continue.", "rec": True}],
            },
            "T10": {
                "id": "T10", "title": "switchable idle work thread", "goal": "verify engine switcher",
                "cwd": str(tmp_path), "engine": "claude", "driver": "board", "status": "need", "run": "idle",
                "updated": now, "needs": "ready for engine switch",
                "options": [{"label": "continue", "text": "Continue.", "rec": True}],
            },
            "T11": {
                "id": "T11", "title": "live running work thread", "goal": "stay locked while running",
                "cwd": str(tmp_path), "engine": "claude", "driver": "board", "status": "need", "run": "idle",
                "updated": now, "needs": "ready to run",
                "options": [{"label": "continue", "text": "Continue.", "rec": True}],
            },
            "T12": {
                "id": "T12", "title": "probe: check build", "goal": "inspect build", "kind": "probe",
                "cwd": str(tmp_path), "engine": "antigravity", "driver": "board", "status": "need", "run": "idle",
                "updated": now, "needs": "probe done", "options": [],
            },
        },
        "messages": [
            {"id": "m1", "thread": "T10", "text": "Check status", "at": now, "answeredAt": now,
             "state": "answered", "principal": "user", "answer": "All checks are green.\nDONE: checked\nLEFT: nothing\nNEEDS YOU: ready for engine switch"},
        ],
        "permissions": [],
    }
    SqliteBoardStore(tmp_path / "board.db").write_state(seed)

    with server(
        tmp_path,
        settings={"agents": "antigravity", "orch_where": "local"},
        overrides={"BOARD_AGY": str(fake_agy)},
        claude=slow_claude,
    ) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": 1280, "height": 820})
        page.add_init_script("localStorage.setItem('board.view', 'chat')")
        page.goto("/#T10")

        gone = ("#enginekey", "#attachkey", "#cardskey", "#panel-attach-drawer", "#panel-cards-drawer")

        def assert_rail_clean() -> None:
            for sel in gone:
                assert page.locator(sel).count() == 0, sel

        expect(page.locator("#panel-meta")).to_be_visible()
        expect(page.locator("#panel-thread")).to_have_text("T10")
        assert_rail_clean()
        capture(page, [], "panel-engine-switch-chat-light.png", "rail without engine button")

        # Right-click the idle row: the context menu still switches T10 from claude to antigravity.
        page.locator('.tab[data-f="all"]').click()
        expect(page.locator('#rows tr[data-t="T10"] .row-engine').first).to_contain_text("claude")
        page.once("dialog", lambda d: d.accept())
        page.locator('#rows tr[data-t="T10"] .row-name').click(button="right")
        menu = page.locator(".ctx")
        expect(menu.locator('[data-engine="antigravity"]')).to_be_visible()
        expect(menu.locator('[data-engine="claude"]')).to_have_count(0)
        with page.expect_response("**/api/threads/engine") as resp:
            menu.locator('[data-engine="antigravity"]').click()
        assert resp.value.status == 200
        expect(page.locator('#rows tr[data-t="T10"] .row-engine').first).to_contain_text("antigravity")
        assert page.request.get("/api/state").json()["threads"]["T10"]["engine"] == "antigravity"
        assert_rail_clean()

        # The backend endpoint itself still switches the thread, back and forth.
        def post_engine(engine: str) -> int:
            return page.evaluate(
                """async (engine) => (await fetch('/api/threads/engine', {method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({thread: 'T10', engine})})).status""",
                engine,
            )

        assert post_engine("claude") == 200
        assert page.request.get("/api/state").json()["threads"]["T10"]["engine"] == "claude"
        assert post_engine("antigravity") == 200
        expect(page.locator('#rows tr[data-t="T10"] .row-engine').first).to_contain_text("antigravity")

        # Conversation focus keeps clean outline=none.
        page.locator("#conv").focus()
        assert page.locator("#conv").evaluate("el => getComputedStyle(el).outlineStyle") == "none"

        # ORCH, probe and a running thread: still no engine, attach or cards buttons.
        page.locator('#rows tr[data-t="ORCH"] .row-name').click()
        expect(page.locator("#panel-thread")).to_have_text("ORCH")
        assert_rail_clean()
        page.locator('#rows tr[data-t="T12"] .row-name').click()
        expect(page.locator("#panel-thread")).to_have_text("T12")
        assert_rail_clean()
        page.locator('#rows tr[data-t="T11"] .row-name').click()
        page.locator("#msg").fill("Run slow task")
        page.locator("#orb").click()
        expect(page.locator('#rows tr[data-t="T11"]')).to_be_visible()
        assert_rail_clean()

        # Dark theme.
        page.locator('#rows tr[data-t="T10"] .row-name').click()
        toggle_theme(page)
        expect(page.locator("html")).to_have_class(re.compile(r"\bdark\b"))
        assert_rail_clean()
        capture(page, [], "panel-engine-switch-dark.png", "rail dark")

        # Screens view keeps #scr-feed focus outline clean.
        toggle_theme(page)
        page.locator("#panel-view").click()
        expect(page.locator("#scr-feed")).to_be_visible()
        page.locator("#scr-feed").focus()
        assert page.locator("#scr-feed").evaluate("el => getComputedStyle(el).outlineStyle") == "none"
        assert_rail_clean()

        # Mobile viewport (390px): no horizontal overflow.
        page.set_viewport_size({"width": 390, "height": 844})
        page.wait_for_timeout(120)
        assert_rail_clean()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        capture(page, [], "panel-engine-switch-mobile.png", "rail mobile")
        browser.close()


def test_waiting_tab_release_hold_and_warned_run_all(tmp_path):
    """Waiting tab exposes Release Hold (immediate, skips startWhen/waitFor) and warned Run All (cancel/confirm)."""
    OUT.mkdir(parents=True, exist_ok=True)
    screenshots = []
    work = tmp_path / "work"
    work.mkdir()
    now = "2026-12-17T12:00:00Z"
    future = "2099-01-01T00:00:00Z"
    base = {
        "cwd": str(work), "engine": "claude", "driver": "board",
        "status": "need", "run": "idle", "updated": now, "needs": "", "options": [],
    }
    seed = {
        "threads": {
            "ORCH": {**base, "id": "ORCH", "title": "orchestrator", "goal": "oversee threads"},
            "T_UP": {**base, "id": "T_UP", "title": "upstream dependency task", "needs": "in progress"},
            "T_HELD": {**base, "id": "T_HELD", "title": "held proposed task", "held": True},
            "T_SNOOZE_HOLD": {
                **base, "id": "T_SNOOZE_HOLD", "title": "snoozed held task",
                "hold": {"by": "user", "why": "paused during check", "at": now, "stop": True},
                "snoozeUntil": future,
            },
            "T_START_WHEN": {
                **base, "id": "T_START_WHEN", "title": "startWhen dependent task",
                "startWhen": {"conds": [{"thread": "T_UP", "is": "done"}], "text": "T_UP is done", "set": now},
            },
            "T_WAIT_FOR": {
                **base, "id": "T_WAIT_FOR", "title": "waitFor upstream task",
                "waitFor": {
                    "conds": [{"thread": "T_UP", "is": "done"}], "text": "T_UP is done",
                    "then": "Continue after T_UP finishes.", "by": "user", "set": now,
                },
            },
        },
        "messages": [
            {"id": "m-held", "thread": "T_HELD", "text": "Start held task now.", "at": now, "state": "held", "principal": "user"},
            {"id": "m-sw", "thread": "T_START_WHEN", "text": "Start startWhen task.", "at": now, "state": "pending", "principal": "user"},
        ],
        "permissions": [],
    }
    SqliteBoardStore(tmp_path / "board.db").write_state(seed)
    from continuity.stand_in import make_claude
    ctl = tmp_path / "provider.json"
    ctl.write_text(json.dumps({"dir": str(tmp_path / "provider")}), encoding="utf-8")

    def wait_for_runs(tids):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            saved = SqliteBoardStore(tmp_path / "board.db").read_state()
            if all(saved["threads"][tid].get("runId") for tid in tids):
                return saved
            time.sleep(0.05)
        raise AssertionError(f"Timed out waiting for persisted runIds on {sorted(tids)}")

    with server(
        tmp_path,
        claude=make_claude(tmp_path / "bin"),
        overrides={"FAKE_CLAUDE_CTL": str(ctl)},
    ) as (url, _), sync_playwright() as pw:
        env = os.environ.copy()
        if sys.platform == "linux":
            env.setdefault("FONTCONFIG_FILE", str(Path(__file__).with_name("fonts.conf")))
        browser = pw.chromium.launch(env=env, executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": 1440, "height": 900})
        page.set_default_timeout(8000)
        run_all_requests = []
        page.on("request", lambda req: run_all_requests.append(req.url) if req.url.endswith("/api/waiting/run-all") else None)
        page.goto("/")

        bar = page.locator("#waiting-bar")
        rel_btn = page.locator("#waiting-release-hold")
        run_btn = page.locator("#waiting-run-all")
        dlg = page.locator("#run-all-confirm")

        # Hidden on Needs You tab.
        expect(bar).to_be_hidden()

        # Visible on Waiting tab with exact counts and no overflow across light, dark, and mobile viewports.
        page.locator('[data-f="waiting"]').click()
        expect(bar).to_be_visible()
        expect(rel_btn).to_be_enabled()
        # T_HELD is held without a snooze, so it lives on the Paused tab and neither control counts it.
        expect(page.locator('#rows tr[data-t="T_HELD"]')).to_have_count(0)
        expect(rel_btn).to_have_text("Release Hold (1)")
        expect(run_btn).to_be_enabled()
        expect(run_btn).to_have_text("Run All (3)")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        capture(page, screenshots, "waiting-controls-desktop-light.png", "waiting")

        # Dark mode check on Waiting tab controls.
        toggle_theme(page)
        expect(page.locator("html")).to_have_class(re.compile(r"\bdark\b"))
        capture(page, screenshots, "waiting-controls-desktop-dark.png", "waiting")
        toggle_theme(page)
        expect(page.locator("html")).not_to_have_class(re.compile(r"\bdark\b"))

        # Mobile 390px check on Waiting tab controls.
        page.set_viewport_size({"width": 390, "height": 844})
        expect(bar).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        capture(page, screenshots, "waiting-controls-mobile-light.png", "waiting mobile")
        page.set_viewport_size({"width": 1440, "height": 900})

        # 1. Release Hold: immediately releases held threads without confirmation dialog and leaves startWhen/waitFor untouched.
        with page.expect_response(lambda r: r.url.endswith("/api/waiting/release-hold") and r.request.method == "POST") as resp:
            rel_btn.click()
        assert resp.value.status == 200
        assert set(resp.value.json()["released"]) == {"T_SNOOZE_HOLD"}
        expect(dlg).to_be_hidden()
        wait_for_runs({"T_SNOOZE_HOLD"})

        expect(page.locator('#rows tr[data-t="T_SNOOZE_HOLD"]')).to_have_count(0)
        expect(page.locator('#rows tr[data-t="T_START_WHEN"]')).to_have_count(1)
        expect(page.locator('#rows tr[data-t="T_WAIT_FOR"]')).to_have_count(1)
        expect(rel_btn).to_be_disabled()
        expect(rel_btn).to_have_text("Release Hold")
        expect(run_btn).to_be_enabled()
        expect(run_btn).to_have_text("Run All (2)")
        state_after_rel = page.request.get("/api/state").json()["threads"]
        # The seeded legacy "held" flag is migrated on load into a user hold.
        assert state_after_rel["T_HELD"].get("hold") and state_after_rel["T_HELD"]["tab"] == "paused"
        assert "held" not in state_after_rel["T_HELD"]
        assert "startWhen" in state_after_rel["T_START_WHEN"]
        assert "waitFor" in state_after_rel["T_WAIT_FOR"]
        capture(page, screenshots, "waiting-controls-after-release-hold.png", "waiting")

        # 2. Run All -> Cancel: opens explicit warning dialog, safe focus on cancel, cancel leaves waiting threads untouched.
        run_btn.click()
        expect(dlg).to_be_visible()
        expect(page.locator("#run-all-desc")).to_contain_text("startWhen")
        expect(page.locator("#run-all-desc")).to_contain_text("upstream dependencies")
        expect(page.locator("#run-all-detail")).to_contain_text("T_START_WHEN")
        expect(page.locator("#run-all-detail")).to_contain_text("T_WAIT_FOR")
        assert page.evaluate("document.activeElement && document.activeElement.id") == "run-all-cancel"
        capture(page, screenshots, "waiting-run-all-confirm-light.png", "waiting confirm light")

        page.locator("#run-all-cancel").click()
        expect(dlg).to_be_hidden()
        assert run_all_requests == []
        expect(page.locator('#rows tr[data-t="T_START_WHEN"]')).to_have_count(1)
        expect(page.locator('#rows tr[data-t="T_WAIT_FOR"]')).to_have_count(1)

        # Dark theme check on Run All confirmation dialog (cancel again leaves untouched).
        toggle_theme(page)
        run_btn.click()
        expect(dlg).to_be_visible()
        capture(page, screenshots, "waiting-run-all-confirm-dark.png", "waiting confirm dark")
        page.locator("#run-all-cancel").click()
        expect(dlg).to_be_hidden()
        assert run_all_requests == []
        toggle_theme(page)

        # 3. Run All -> Confirm: sends confirmed request and force-starts startWhen and waitFor threads.
        run_btn.click()
        expect(dlg).to_be_visible()
        with page.expect_response(lambda r: r.url.endswith("/api/waiting/run-all") and r.request.method == "POST") as resp:
            page.locator("#run-all-go").click()
        assert resp.value.status == 200
        body = resp.value.json()
        assert set(body["force_started"]) == {"T_START_WHEN", "T_WAIT_FOR"}
        assert set(body["started"]) == {"T_START_WHEN", "T_WAIT_FOR"}
        expect(dlg).to_be_hidden()
        wait_for_runs({"T_START_WHEN", "T_WAIT_FOR"})

        expect(page.locator('#rows tr[data-t="T_START_WHEN"]')).to_have_count(0)
        expect(page.locator('#rows tr[data-t="T_WAIT_FOR"]')).to_have_count(0)
        expect(rel_btn).to_be_disabled()
        expect(run_btn).to_be_disabled()
        state_after_all = page.request.get("/api/state").json()["threads"]
        assert "startWhen" not in state_after_all["T_START_WHEN"]
        assert "waitFor" not in state_after_all["T_WAIT_FOR"]
        capture(page, screenshots, "waiting-controls-after-run-all.png", "waiting")
        browser.close()
    _update_manifest(lambda m: _merge_manifest_media(m, screenshots=screenshots))



@pytest.mark.parametrize("width", [1440, 390])
def test_rehomed_row_says_where_the_next_run_goes(tmp_path, width):
    """A thread the board re-homed off an engine that is out (continuity.rehome_due) says on its row where and when its
    next run is; an ordinary failover keeps its 'moved from' line."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    note = "next run on claude at 11:01 (codex out until 22 Dec)"
    hold = {"by": "user", "why": "rendering only", "at": stamp}
    threads = {
        "T1013": {"id": "T1013", "title": "land the trunk PR", "goal": "PR merged", "engine": "claude", "cwd": str(tmp_path),
                  "status": "need", "run": "idle", "hold": hold, "now": note,
                  "movedFrom": {"from": "codex", "to": "claude", "why": "usage limit", "kind": "rehome", "note": note,
                                "until": "2026-12-22T09:00:00Z", "at": stamp}},
        "T1075": {"id": "T1075", "title": "fix the parser", "goal": "tests pass", "engine": "codex", "cwd": str(tmp_path),
                  "status": "need", "run": "idle", "hold": hold,
                  "movedFrom": {"from": "claude", "to": "codex", "why": "usage limit", "kind": "limit", "at": stamp}},
        "ORCH": {"id": "ORCH", "status": "need", "driver": "board", "run": "idle",
                 "hold": {"by": "user", "why": "isolated", "stop": True, "at": stamp}},
    }
    (tmp_path / "state.json").write_text(json.dumps({"threads": threads, "messages": [], "permissions": [],
                                                    "alwaysAllowed": {}, "orchRounds": {"on": False}}))
    (tmp_path / "settings.json").write_text(json.dumps({"ci_watch": False, "settle_routine": False, "continuity": {"enabled": False}}))
    with server(tmp_path, reset=False) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(viewport={"width": width, "height": 900})
        page.goto(url)
        page.locator('[data-f="all"]').click()
        rehomed = page.locator('#rows tr[data-t="T1013"]')
        expect(rehomed).to_contain_text(note)
        expect(rehomed).not_to_contain_text("moved from codex")
        expect(page.locator('#rows tr[data-t="T1075"]')).to_contain_text("moved from claude to codex: usage limit")
        line = rehomed.locator(".row-snooze", has_text="next run on claude")
        assert line.evaluate("el => el.scrollWidth <= el.parentElement.clientWidth + 1")
        OUT.mkdir(parents=True, exist_ok=True)
        capture(page, [], f"rehomed-row-{width}.png", "rehome")
        browser.close()


def _stamped_state(tmp_path, messages, *, thread="T1"):
    build(tmp_path)
    path = tmp_path / "state.json"
    state = json.loads(path.read_text())
    ids = (thread, "ORCH")
    state["threads"] = {tid: state["threads"][tid] for tid in ids}
    state["permissions"] = []
    state["threads"][thread].update(status="need", run="idle", needs="", engine="claude", driver="board", cwd=str(tmp_path))
    state["messages"] = [dict(thread=thread, principal="user", **m) for m in messages]
    path.write_text(json.dumps(state))
    return thread


@pytest.mark.parametrize("width", [1440, 390])
@pytest.mark.parametrize("locale", ["en-US", "de-DE", "fi-FI"])
def test_reply_timestamp_once_in_header_24h_local(tmp_path, width, locale):
    # Europe/Berlin is UTC+1 in December and UTC+2 after the March change.
    cases = [
        ("a00", "2026-12-20T22:59:10Z", "2026-12-20T23:00:20Z", "00:00"),   # overnight: the reply is on the next day
        ("a06", "2026-12-20T05:18:05Z", "2026-12-20T05:18:40Z", "06:18"),   # send and reply share a minute
        ("a12", "2026-12-20T10:59:10Z", "2026-12-20T11:00:20Z", "12:00"),
        ("a23", "2026-12-20T22:58:10Z", "2026-12-20T22:59:20Z", "23:59"),
        ("dst", "2027-03-28T00:59:10Z", "2027-03-28T01:30:20Z", "03:30"),   # 02:xx does not exist that night
    ]
    msgs = [dict(id=i, state="answered", at=at, answeredAt=ans, text=f"Question {i}", answer=f"Answer {i}")
            for i, at, ans, _ in cases]
    msgs.append(dict(id="nogap", state="answered", at="2026-12-21T09:00:00Z", text="Question nogap", answer="Answer nogap"))
    tid = _stamped_state(tmp_path, msgs)
    with server(tmp_path, settings={"agents": "claude"}) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        ctx = browser.new_context(base_url=url, viewport={"width": width, "height": 844}, locale=locale, timezone_id="Europe/Berlin")
        page = ctx.new_page()
        page.add_init_script("localStorage.setItem('board.view', 'chat')")
        for reload in (False, True):
            page.goto(f"/#{tid}")
            if reload:
                page.reload()
            conv = page.locator("#conv")
            expect(conv).to_contain_text("Answer a23")
            for mid, *_, want in cases:
                msg = conv.locator(f'[data-mid="{mid}"]')
                reply_who = msg.locator(".who").first.inner_text()
                assert re.search(rf"\b{re.escape(want)}\b", reply_who), (mid, reply_who)
                assert reply_who.count(":") == 1, reply_who          # one clock time in the reply header
            text = conv.inner_text()
            assert not re.search(r"\b(AM|PM|am|pm)\b|\b24:\d\d\b|Invalid|NaN|answered \d", text), text
            # a reply without a stored time shows no time and never borrows the sender's
            nogap = conv.locator('[data-mid="nogap"] .who').first.inner_text()
            assert not re.search(r"\d\d:\d\d", nogap), nogap
            # the sender header carries one date and time
            for who in conv.locator(".message.user .who").all_inner_texts():
                assert len(re.findall(r"\d\d:\d\d", who)) <= 1, who
            if width == 390:
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        OUT.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=OUT / f"times-{locale}-{width}.png")
        ctx.close()
        browser.close()


@pytest.mark.parametrize("zone, cases", [
    ("America/New_York", [
        ("ny-spring-before", "2027-03-14T06:58:10Z", "2027-03-14T06:59:20Z", "01:59"),  # the last minute of winter time
        ("ny-spring-after", "2027-03-14T06:59:30Z", "2027-03-14T07:30:20Z", "03:30"),   # 02:xx does not exist that night
        ("ny-fall-first", "2027-11-07T05:29:10Z", "2027-11-07T05:30:20Z", "01:30"),     # 01:30 in summer time
        ("ny-fall-second", "2027-11-07T06:29:10Z", "2027-11-07T06:30:20Z", "01:30"),    # and an hour later again, in winter time
    ]),
    ("Australia/Sydney", [
        ("syd-fall-first", "2027-04-03T15:29:10Z", "2027-04-03T15:30:20Z", "02:30"),    # 02:30 in summer time
        ("syd-fall-second", "2027-04-03T16:29:10Z", "2027-04-03T16:30:20Z", "02:30"),   # and an hour later again, in winter time
        ("syd-spring-before", "2027-10-02T15:58:10Z", "2027-10-02T15:59:20Z", "01:59"),
        ("syd-spring-after", "2027-10-02T15:59:30Z", "2027-10-02T16:30:20Z", "03:30"),  # 02:xx does not exist that night
    ]),
])
def test_message_times_across_daylight_saving_changes(tmp_path, zone, cases):
    # both hemispheres: the clock goes forward over a missing hour and back over a repeated one, in the 24-hour clock of
    # a locale whose own default is the 12-hour clock
    msgs = [dict(id=i, state="answered", at=at, answeredAt=ans, text=f"Question {i}", answer=f"Answer {i}")
            for i, at, ans, _ in cases]
    tid = _stamped_state(tmp_path, msgs)
    with server(tmp_path, settings={"agents": "claude"}) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        ctx = browser.new_context(base_url=url, viewport={"width": 1440, "height": 844}, locale="en-US", timezone_id=zone)
        page = ctx.new_page()
        page.add_init_script("localStorage.setItem('board.view', 'chat')")
        page.goto(f"/#{tid}")
        conv = page.locator("#conv")
        for mid, *_ in cases:
            expect(conv).to_contain_text(f"Answer {mid}")
        for mid, *_, want in cases:
            reply_who = conv.locator(f'[data-mid="{mid}"]').locator(".who").first.inner_text()
            assert re.search(rf"\b{re.escape(want)}\b", reply_who), (zone, mid, reply_who)
            assert reply_who.count(":") == 1, reply_who          # one clock time in the reply header
        text = conv.inner_text()
        assert not re.search(r"\b(AM|PM|am|pm)\b|\b24:\d\d\b|Invalid|NaN", text), text
        OUT.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=OUT / f"times-dst-{zone.replace('/', '-')}.png")
        ctx.close()
        browser.close()


@pytest.mark.parametrize("width", [1440, 390])
def test_opening_waiting_and_done_rows_keeps_counts_and_actions(tmp_path, width):
    future = "2099-01-01T00:00:00Z"
    threads = {
        "T1": {"title": "Archive", "status": "done", "complete": False, "held": True, "waitingProbe": "T2"},
        "T2": {"title": "Scheduled export", "status": "need", "complete": True,
               "snoozeUntil": future, "hold": {"by": "user", "why": "later"}},
        "T3": {"title": "Follow up", "status": "need", "complete": True,
               "waitFor": {"text": "scheduled", "conds": [{"at": future}]}},
        "T4": {"title": "Report", "status": "done"},
    }
    for tid, thread in threads.items():
        thread.update(id=tid, driver="board", run="idle", updated="2026-01-01T12:00:00Z")
    state = {"threads": threads, "messages": [], "permissions": [], "orchRounds": {"on": False}}
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": width, "height": 844})
        page.add_init_script("localStorage.setItem('board.view', 'chat')")
        with page.expect_response("**/api/threads?thread=T3"):
            page.goto("/#T3")
        expected = page.request.get("/api/state?lazy=1").json()["tabCounts"]
        assert (expected["done"], expected["waiting"], expected["all"]) == (2, 2, 4), expected
        OUT.mkdir(parents=True, exist_ok=True)
        for tab, tids in (("waiting", ["T2", "T3"]), ("done", ["T1", "T4"])):
            page.locator(f'[data-f="{tab}"]').click()
            for name, count in expected.items():
                expect(page.locator(f"#n-{name}")).to_have_text(str(count))
            for tid in tids:
                row = page.locator(f'#rows [data-t="{tid}"]')
                expect(row.locator(".pill").first).to_have_text(tab)
                expect(row.locator(".accept-button, [data-act-cont]")).to_have_count(0)
                if tab == "done":
                    expect(row.locator(".acts")).to_have_text("reopen")
            capture(page, [], f"thread-{tab}-{width}.png", tab)
        browser.close()


@pytest.mark.parametrize("width", [1440, 390])
def test_waiting_rows_and_cards_keep_questions_buttons_and_decide_again(tmp_path, width):
    future = "2099-01-01T00:00:00Z"
    threads = {
        "T1": {"title": "Handed over", "status": "need", "needs": "",
               "handoff": {"at": "2026-12-27T10:00:00Z", "why": "the orchestrator reviews it"},
               "parked": {"note": "waits for the orchestrator's review", "on": "orchestrator", "at": "2026-12-27T10:00:00Z"}},
        # the same, after a run of its own: what the orchestrator decides again from
        "T5": {"title": "Handed over after its run", "status": "need", "needs": "",
               "handoff": {"at": "2026-12-27T10:00:00Z", "why": "the orchestrator reviews it"},
               "parked": {"note": "waits for the orchestrator's review", "on": "orchestrator", "at": "2026-12-27T10:00:00Z"}},
        "T2": {"title": "Release", "status": "need", "needs": "Deploy to prod?", "snoozeUntil": future,
               "options": [{"label": "Deploy it", "text": "Deploy to prod now"},
                           {"label": "Not now", "text": "Leave the release for later"}]},
        "T3": {"title": "Follow up", "status": "need", "needs": "the release window opens at noon",
               "waitFor": {"text": "scheduled", "conds": [{"at": future}]}},
        # waits for the independent review T9 runs (a review that is gone no longer holds it)
        "T4": {"title": "Reviewed", "status": "need", "needs": "", "waitingReview": "T9",
               "options": [{"label": "Ship it", "text": "Ship it now"}]},
        "T9": {"title": "Review of T4", "status": "need", "kind": "review", "reviewOf": "T4"},
    }
    for tid, thread in threads.items():
        thread.update(id=tid, driver="board", run="idle", updated="2026-12-27T10:00:00Z")
        if thread.get("handoff"):
            # a fresh hand-over: one nobody picked up for 15 minutes is continued by the board itself (rounds.py)
            thread["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    # T5's last run handed it over: the board decides it again from that answer (a month back, so the board's own
    # sweep of undecided answers leaves it alone during the test)
    ran = "2026-11-30T09:00:00Z"
    handed = {"id": "mT5", "thread": "T5", "state": "answered", "at": ran, "answeredAt": ran, "text": "carry on",
              "answer": "Handed over: the work so far is done.", "summary": "Handed over: the work so far is done."}
    state = {"threads": threads, "messages": [handed], "permissions": [], "orchRounds": {"on": False}}
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": width, "height": 844})
        page.add_init_script("localStorage.setItem('board.view', 'chat')")
        page.goto("/")
        tabs = {tid: t["tab"] for tid, t in page.request.get("/api/state").json()["threads"].items() if tid != "ORCH"}
        assert tabs == {"T1": "waiting", "T2": "waiting", "T3": "waiting", "T4": "waiting", "T5": "waiting",
                        "T9": "need"}, tabs
        # T1 has no run of its own to decide from: the server refuses to decide it again
        refused = page.request.post("/api/redecide", data=json.dumps({"threads": ["T1"]}),
                                    headers={"Origin": url, "Content-Type": "application/json"})
        assert refused.status == 409, refused.text()
        page.locator('[data-f="waiting"]').click()
        expect(page.locator("#n-waiting")).to_have_text("5")
        rows = {tid: page.locator(f'#rows [data-t="{tid}"]') for tid in ("T1", "T2", "T3", "T4", "T5")}
        # handed to the orchestrator before any run: continue, quietly, and no "decide again", which the server refuses
        expect(rows["T1"].locator("[data-act-cont]")).to_have_count(1)
        expect(rows["T1"].locator("[data-redecide]")).to_have_count(0)
        # handed over after its run: that run's one "continue" (its own button now), and "decide again" after it
        expect(rows["T5"].locator(".acts button.act")).to_have_text(["continue"])
        expect(rows["T5"].locator("[data-act-opt]")).to_have_count(1)
        expect(rows["T5"].locator('[data-redecide="T5"]')).to_have_text("decide again")
        # snoozed with a question: the question and its buttons stay on the row
        expect(rows["T2"]).to_contain_text("Deploy to prod?")
        expect(rows["T2"].locator("[data-act-opt]")).to_have_text(["Deploy it", "Not now"])
        # waits for a time: it can still be continued now, and its own note is no question for you
        expect(rows["T3"].locator("[data-act-cont]")).to_have_count(1)
        expect(rows["T3"]).not_to_contain_text("the release window opens at noon")
        # waits for its independent review: nothing on its row skips that wait
        expect(rows["T4"].locator(".acts")).to_have_text("waiting for its review")
        expect(rows["T4"].locator(".acts button")).to_have_count(0)
        for row in rows.values():
            # "accept" belongs to "needs you" alone (the id cell's own "move to done" icon is not a row action)
            expect(row.locator(".acts .accept-button, .acts [data-act-status]")).to_have_count(0)
            expect(row.locator(".acts")).to_be_visible()
        OUT.mkdir(parents=True, exist_ok=True)
        capture(page, [], f"waiting-rows-actions-{width}.png", "waiting")
        # the same threads as cards: each keeps its buttons
        cards = browser.new_page(base_url=url, viewport={"width": width, "height": 844})
        cards.add_init_script("localStorage.setItem('board.view', 'screens')")
        for tid, labels, ask in (("T1", ["continue"], ""), ("T2", ["Deploy it", "Not now"], "Deploy to prod?"),
                                 ("T3", ["continue"], ""), ("T4", ["open the chat"], ""), ("T5", ["continue"], "")):
            cards.goto(f"/#{tid}")
            card = cards.locator(f'.scr-scroll[data-tid="{tid}"]')
            expect(card).to_be_visible()
            if ask:
                expect(card).to_contain_text(ask)
            buttons = cards.locator("#scr-actions .scr-b")
            expect(buttons).to_have_count(len(labels))
            # each button's own label, read without its keyboard hint, matched exactly
            shown = buttons.evaluate_all("bs => bs.map(b => { const c = b.cloneNode(true); "
                                         "c.querySelectorAll('.kbd-hint').forEach(k => k.remove()); return c.textContent.trim(); })")
            assert shown == labels, (tid, shown)
            assert cards.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), tid
            cards.screenshot(path=OUT / f"waiting-card-{tid}-{width}.png")
        browser.close()


@pytest.mark.parametrize("width", [1440, 390])
def test_open_chat_offers_nothing_on_waits_the_board_never_skips(tmp_path, width):
    # the open chat follows the row and the card: a thread the board itself holds (on its review, a probe or the
    # merge queue) offers no option and no "decide again" there; a wait you may cut short keeps its buttons, a parked
    # thread also "decide again" (a question the orchestrator put to you does not: it is yours to answer), and you
    # can still write to every one of them
    # (the runs answered a month back: the board's own sweep of undecided answers leaves them alone during the test)
    at, asked_at, ran = "2026-12-27T09:00:00Z", "2026-12-27T09:30:00Z", "2026-11-30T09:00:00Z"
    asked = {"needs": "Ship it?", "lastDecision": {"kind": "ask-user", "at": asked_at},
             "options": [{"label": "Ship it", "text": "Ship it now"}, {"label": "Hold off", "text": "Leave it for later"}]}
    threads = {
        "T1": {"title": "Handed over", "needs": "", "handoff": {"at": at, "why": "the orchestrator reviews it"},
               "parked": {"note": "waits for the orchestrator's review", "on": "orchestrator", "at": at}},
        "T2": dict(asked, title="Release", snoozeUntil="2099-01-01T00:00:00Z"),
        "T4": dict(asked, title="Reviewed", waitingReview="T9"),
        "T6": dict(asked, title="Queued merge", trunkQueue={"state": "queued"}),
        "T7": dict(asked, title="Probed", waitingProbe="T8"),
        "T8": {"title": "probe: is the mirror up?", "kind": "probe", "spawnedBy": "T7"},
        "T9": {"title": "Review of T4", "kind": "review", "reviewOf": "T4"},
    }
    messages = []
    for tid, thread in threads.items():
        thread.update(id=tid, status="need", driver="board", run="idle", updated=at)
        if thread.get("handoff"):
            # a fresh hand-over: one nobody picked up for 15 minutes is continued by the board itself (rounds.py)
            thread["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if tid not in ("T8", "T9"):
            said = f"{thread['title']}: the work so far is done."
            messages.append({"id": f"m{tid}", "thread": tid, "state": "answered", "at": ran, "answeredAt": ran,
                             "text": "carry on", "answer": said, "summary": said})
    state = {"threads": threads, "messages": messages, "permissions": [], "orchRounds": {"on": False}}
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    held = {"T4": "waiting for its review", "T6": "in the merge queue", "T7": "waiting for probe T8"}
    labels_of = ("bs => bs.map(b => { const c = b.cloneNode(true); "
                 "c.querySelectorAll('.kbd-hint').forEach(k => k.remove()); return c.textContent.trim(); })")
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": width, "height": 844})
        page.add_init_script("localStorage.setItem('board.view', 'chat')")
        page.goto("/")
        tabs = {tid: t["tab"] for tid, t in page.request.get("/api/state").json()["threads"].items() if tid != "ORCH"}
        assert tabs == {"T1": "waiting", "T2": "waiting", "T4": "waiting", "T6": "waiting", "T7": "waiting",
                        "T8": "need", "T9": "need"}, tabs
        # the server never decides such a wait again, so no page may offer it
        refused = page.request.post("/api/redecide", data=json.dumps({"threads": ["T4"]}),
                                    headers={"Origin": url, "Content-Type": "application/json"})
        assert refused.status == 409, refused.text()
        page.locator('[data-f="waiting"]').click()
        for tid, says in held.items():
            expect(page.locator(f'#rows [data-t="{tid}"] .acts')).to_have_text(says)
        OUT.mkdir(parents=True, exist_ok=True)
        for tid in ("T1", "T2", "T4", "T6", "T7"):
            page.goto(f"/#{tid}")
            expect(page.locator(f'#conv [data-tid="{tid}"][data-mid="m{tid}"]')).to_contain_text("the work so far is done")
            buttons, again = page.locator("#conv .quick .button"), page.locator("#conv [data-redecide]")
            if tid in held:
                expect(buttons).to_have_count(0)
                expect(again).to_have_count(0)
            elif tid == "T1":
                # parked with the orchestrator: the server decides it again
                expect(page.locator('#conv [data-redecide="T1"]')).to_have_text("decide again")
            else:
                # the orchestrator's question waits for your answer: its buttons answer it, nothing decides it again
                assert {"Ship it", "Hold off"} <= set(buttons.evaluate_all(labels_of)), tid
                expect(again).to_have_count(0)
            expect(page.locator("#msg")).to_be_editable()
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), tid
            page.screenshot(path=OUT / f"chat-held-wait-{tid}-{width}.png")
        # the same held threads as cards: only the way to their chat
        cards = browser.new_page(base_url=url, viewport={"width": width, "height": 844})
        cards.add_init_script("localStorage.setItem('board.view', 'screens')")
        for tid in held:
            cards.goto(f"/#{tid}")
            expect(cards.locator(f'.scr-scroll[data-tid="{tid}"]')).to_be_visible()
            assert cards.locator("#scr-actions .scr-b").evaluate_all(labels_of) == ["open the chat"], tid
        browser.close()


@pytest.mark.parametrize("width", [1440, 390])
def test_decide_again_only_where_the_server_accepts_it(tmp_path, width):
    # the server decides a parked thread again, and one asking a question of its own (none the orchestrator put to
    # you), never a question the orchestrator put to you, snoozed or not: that stays yours until you answer it, nor a
    # thread on hold, even a snoozed one in "waiting", one whose latest message is its review's verdict, or one that
    # starts once another thread is done. Row, open chat and card offer "decide again" exactly where the server takes
    # it, the question's own buttons answer it, and "decide again" is taken on both threads that offer it. (The runs
    # answered a month back: the board's own sweep of undecided answers leaves them alone.)
    at, asked_at, ran = "2026-12-27T09:00:00Z", "2026-12-27T09:30:00Z", "2026-11-30T09:00:00Z"
    asked = {"needs": "Ship it?", "lastDecision": {"kind": "ask-user", "at": asked_at},
             "options": [{"label": "Ship it", "text": "Ship it now"}, {"label": "Hold off", "text": "Leave it for later"}]}
    threads = {
        "T1": {"title": "Handed over", "needs": "", "handoff": {"at": at, "why": "the orchestrator reviews it"},
               "parked": {"note": "waits for the orchestrator's review", "on": "orchestrator", "at": at}},
        "T2": dict(asked, title="Release", snoozeUntil="2099-01-01T00:00:00Z"),
        "T3": dict(asked, title="Design"),
        "T4": {"title": "Paused export", "needs": "", "parked": {"note": "waits for the supplier", "on": "outside", "at": at},
               "hold": {"by": "user", "why": "later", "at": at}, "snoozeUntil": "2099-01-01T00:00:00Z"},
        "T5": {"title": "Reviewed export", "needs": "", "parked": {"note": "waits for the supplier", "on": "outside", "at": at}},
        "T6": {"title": "Docs after the design", "needs": "",
               "parked": {"note": "waits for the design", "on": "outside", "at": at},
               "startWhen": {"text": "T3 is done", "conds": [{"thread": "T3", "is": "done"}]}},
        # asks a question of its own (none the orchestrator put to you): the server decides it again
        "T7": {"title": "Colours", "needs": "Which colour should the export use?",
               "options": [{"label": "Blue", "text": "Use blue"}]},
    }
    messages = []
    for tid, thread in threads.items():
        # cwd: anything run for it works in the test's own folder, never in the checkout
        thread.update(id=tid, status="need", driver="board", run="idle", updated=at, cwd=str(tmp_path))
        if thread.get("handoff"):
            # a fresh hand-over: one nobody picked up for 15 minutes is continued by the board itself (rounds.py)
            thread["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        said = f"{thread['title']}: the work so far is done."
        messages.append({"id": f"m{tid}", "thread": tid, "state": "answered", "at": ran, "answeredAt": ran,
                         "text": "carry on", "answer": said, "summary": said})
    # T5's latest message: its quality review's verdict, nothing to fix
    verdict, verdict_at = "quality: nothing to fix.", "2026-11-30T10:00:00Z"
    messages.append({"id": "mT5r", "thread": "T5", "state": "answered", "at": verdict_at, "answeredAt": verdict_at,
                     "text": "quality review", "review": "quality", "reviewThread": "T9", "answer": verdict,
                     "summary": verdict})
    state = {"threads": threads, "messages": messages, "permissions": [], "orchRounds": {"on": False}}
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    labels_of = ("bs => bs.map(b => { const c = b.cloneNode(true); "
                 "c.querySelectorAll('.kbd-hint').forEach(k => k.remove()); return c.textContent.trim(); })")
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": width, "height": 844})
        page.add_init_script("localStorage.setItem('board.view', 'chat')")
        page.goto("/")
        listed = {tid: t for tid, t in page.request.get("/api/state").json()["threads"].items() if tid != "ORCH"}
        tabs = {tid: t["tab"] for tid, t in listed.items()}
        assert tabs == {"T1": "waiting", "T2": "waiting", "T3": "need", "T4": "waiting", "T5": "need",
                        "T6": "waiting", "T7": "need"}, tabs
        # the server marks the threads it would decide again now: the parked one, and the one asking a question of
        # its own
        assert {tid for tid, t in listed.items() if t.get("redecidable")} == {"T1", "T7"}, listed
        # the questions, the snoozed hold, the review's verdict and the thread that starts once T3 is done: the
        # server refuses to decide them again, so no page may offer it
        for tid in ("T2", "T3", "T4", "T5", "T6"):
            refused = page.request.post("/api/redecide", data=json.dumps({"threads": [tid]}),
                                        headers={"Origin": url, "Content-Type": "application/json"})
            assert refused.status == 409, (tid, refused.text())
        rows = {tid: page.locator(f'#rows [data-t="{tid}"] .acts') for tid in threads}
        expect(rows["T3"].locator("[data-act-opt]")).to_have_text(["Ship it", "Hold off"])
        expect(rows["T3"].locator("[data-redecide]")).to_have_count(0)
        expect(page.locator('#rows [data-t="T5"]')).to_be_visible()
        expect(page.locator('#rows [data-t="T5"] [data-redecide]')).to_have_count(0)
        # its own question: its button, and "decide again" after it
        expect(rows["T7"].locator("[data-act-opt]")).to_have_text(["Blue"])
        expect(rows["T7"].locator('[data-redecide="T7"]')).to_have_text("decide again")
        page.locator('[data-f="waiting"]').click()
        expect(rows["T2"].locator("[data-act-opt]")).to_have_text(["Ship it", "Hold off"])
        expect(rows["T2"].locator("[data-redecide]")).to_have_count(0)
        expect(rows["T4"]).to_be_visible()
        expect(rows["T4"].locator("[data-redecide]")).to_have_count(0)
        expect(page.locator('#rows [data-t="T6"]')).to_be_visible()
        expect(page.locator('#rows [data-t="T6"] [data-redecide]')).to_have_count(0)
        expect(rows["T1"].locator('[data-redecide="T1"]')).to_have_text("decide again")
        OUT.mkdir(parents=True, exist_ok=True)
        for tid in ("T2", "T3", "T4", "T5", "T6", "T7", "T1"):
            page.goto(f"/#{tid}")
            expect(page.locator(f'#conv [data-tid="{tid}"][data-mid="m{tid}"]')).to_contain_text("the work so far is done")
            buttons, again = page.locator("#conv .quick .button"), page.locator("#conv [data-redecide]")
            if tid == "T1":
                expect(again).to_have_text(["decide again"])
            elif tid == "T7":
                assert buttons.evaluate_all(labels_of)[:1] == ["Blue"], tid
                expect(buttons.nth(0)).to_be_enabled()
                expect(again).to_have_text(["decide again"])
            elif tid in ("T4", "T5", "T6"):
                expect(again).to_have_count(0)
            else:
                assert buttons.evaluate_all(labels_of)[:2] == ["Ship it", "Hold off"], tid
                expect(buttons.nth(0)).to_be_enabled()
                expect(buttons.nth(1)).to_be_enabled()
                expect(again).to_have_count(0)
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), tid
            page.screenshot(path=OUT / f"chat-decide-again-{tid}-{width}.png")
        # "decide again" on the parked thread: the server takes it
        with page.expect_response("**/api/redecide") as taken:
            page.locator('#conv [data-redecide="T1"]').click()
        assert taken.value.status == 200 and taken.value.json()["redeciding"] == ["T1"], taken.value.text()
        # and on the thread asking its own question: the server takes it too
        page.goto("/#T7")
        expect(page.locator('#conv [data-tid="T7"][data-mid="mT7"]')).to_be_visible()
        with page.expect_response("**/api/redecide") as also:
            page.locator('#conv [data-redecide="T7"]').click()
        assert also.value.status == 200 and also.value.json()["redeciding"] == ["T7"], also.value.text()
        # a question's own button answers it: the server takes it as the user's message
        page.goto("/#T3")
        expect(page.locator('#conv [data-tid="T3"][data-mid="mT3"]')).to_be_visible()
        with page.expect_response("**/api/send") as sent:
            page.locator('#conv .quick .button[data-i="0"]').click()
        assert sent.value.status == 200 and sent.value.json()["ok"], sent.value.text()
        # the snoozed question as a card: its buttons, and no "decide again"
        cards = browser.new_page(base_url=url, viewport={"width": width, "height": 844})
        cards.add_init_script("localStorage.setItem('board.view', 'screens')")
        cards.goto("/#T2")
        expect(cards.locator('.scr-scroll[data-tid="T2"]')).to_be_visible()
        assert cards.locator("#scr-actions .scr-b").evaluate_all(labels_of) == ["Ship it", "Hold off"]
        expect(cards.locator("[data-redecide]")).to_have_count(0)
        browser.close()


def codex_cloud_client(folder: Path, sid: str) -> str:
    """A Codex cloud client standing in for an installed one: it says it has `exec --cloud --json`, and each turn sent
    to it (a new task or the resumed one) runs for two seconds and finishes with a short answer."""
    from continuity.stand_in import make_python_cli
    script = folder / "cloud_client.py"
    script.write_text(
        "import json, sys, time\n"
        "if '--help' in sys.argv:\n    print('--cloud --json')\n    raise SystemExit\n"
        "sys.stdin.read()\n"
        f"print(json.dumps(dict(type='thread.started', thread_id={sid!r})), flush=True)\n"
        "print(json.dumps(dict(type='turn.started')), flush=True)\n"
        "time.sleep(2)\n"
        "print(json.dumps(dict(type='item.completed', item=dict(type='agent_message', text='Done.'))), flush=True)\n"
        "print(json.dumps(dict(type='turn.completed', usage=dict())), flush=True)\n",
        encoding="utf-8",
    )
    return make_python_cli(folder / "client-bin", script, name="codex-exec")


@pytest.mark.parametrize("width", [1440, 390])
def test_accept_count_and_a_cloud_question_agree_with_the_server(tmp_path, width):
    # The Needs-you "accept (N)" counts exactly what its click closes: the two finished work threads, never the
    # finished probe nor the finished thread whose own question waits for the user; a row that changed since the page
    # counted it is named as left alone. A cloud task's question (T5) takes only the user's written answer: its row,
    # card, chat and play key offer no "continue", the server refuses one, and the answer typed in the chat ends the
    # pause once. (The runs answered a month back: the board's own sweep of undecided answers leaves them alone.)
    at, asked_at, ran = "2026-12-27T09:00:00Z", "2026-12-27T09:30:00Z", "2026-11-30T09:00:00Z"
    sid = "019f0000-0000-7000-8000-000000000001"
    question = f"Cloud task {sid} paused. Question: Which file should the parser fix touch?"
    threads = {
        "T1": {"title": "Export report", "complete": True},
        "T2": {"title": "Import report", "complete": True},
        "T3": {"title": "Probe: does the export run", "complete": True, "kind": "probe", "probeDone": True},
        "T4": {"title": "Export naming", "complete": True, "needs": "Which name should the export use?",
               "lastDecision": {"kind": "ask-user", "at": asked_at}},
        "T5": {"title": "Parser fix", "engine": "codex", "cloud": True, "cloudProvider": "codex", "codex_sid": sid,
               "cloudSid": sid, "cloudPaused": "mT5", "needs": question},
    }
    messages = []
    for tid, thread in threads.items():
        # cwd: anything run for it works in the test's own folder, never in the checkout
        thread.update(id=tid, status="need", driver="board", run="idle", updated=at, cwd=str(tmp_path), options=[])
        thread.setdefault("needs", "")
        if tid == "T5":       # the run that asked: it ended on the cloud task's question
            messages.append({"id": "mT5", "thread": "T5", "state": "failed", "cloudInput": True, "principal": "user",
                             "at": ran, "answeredAt": ran, "text": "fix the parser", "answer": question})
        else:
            # its closing lines say the goal is reached: the board keeps the thread finished
            said = f"{thread['title']}: done.\nDONE: {thread['title']}\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
            messages.append({"id": f"m{tid}", "thread": tid, "state": "answered", "at": ran, "answeredAt": ran,
                             "text": "carry on", "answer": said, "summary": said})
    state = {"threads": threads, "messages": messages, "permissions": [], "orchRounds": {"on": False}}
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    labels_of = ("bs => bs.map(b => { const c = b.cloneNode(true); "
                 "c.querySelectorAll('.kbd-hint').forEach(k => k.remove()); return c.textContent.trim(); })")
    OUT.mkdir(parents=True, exist_ok=True)
    # an installed Codex cloud client stands ready (a stand-in), so the answer's run starts and comes back
    client = codex_cloud_client(tmp_path, sid)
    with server(tmp_path, overrides={"BOARD_CODEX_CLOUD": client}) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": width, "height": 844})
        page.add_init_script("localStorage.setItem('board.view', 'chat')")
        page.goto("/")
        hdr = {"Origin": url, "Content-Type": "application/json"}
        listed = page.request.get("/api/state").json()["threads"]
        assert {tid: listed[tid]["tab"] for tid in threads} == dict.fromkeys(threads, "need"), listed
        # the server marks what its bulk accept closes; the page counts exactly those
        assert {tid for tid in threads if listed[tid].get("acceptable")} == {"T1", "T2"}, listed
        # the board's start gives a thread whose last run broke off "continue" / "where did you stop?": never the
        # cloud task's question, which takes only the user's written answer
        assert listed["T5"]["options"] == [], listed["T5"]
        accept = page.locator("#accept-done")
        expect(accept).to_have_text("accept (2)")
        # the cloud task's question: no "continue" on its row, and the server refuses one
        row5 = page.locator('#rows [data-t="T5"]')
        expect(row5).to_contain_text("waits for your written answer")
        expect(row5.locator("[data-act-cont]")).to_have_count(0)
        expect(row5.locator("[data-act-opt]")).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        # the whole page: on a phone the rows and the toolbar sit below the chat
        page.screenshot(path=OUT / f"accept-count-rows-{width}.png", full_page=True)
        refused = page.request.post("/api/continue", data=json.dumps({"thread": "T5"}), headers=hdr)
        assert refused.status == 409 and "written answer" in refused.json()["error"], refused.text()
        # nor in its chat: the question, asking for the written answer, and a play key that is off
        page.goto("/#T5")
        asked = page.locator('#conv [data-tid="T5"][data-mid="mT5"]')
        expect(asked).to_contain_text("asks you")
        expect(asked).to_contain_text("Which file should the parser fix touch?")
        expect(page.locator("#conv")).not_to_contain_text("pick continue below")
        expect(page.locator("#runkey")).to_be_disabled()
        page.screenshot(path=OUT / f"cloud-question-chat-{width}.png")
        # nor on its card: only the chat, where the answer is written
        cards = browser.new_page(base_url=url, viewport={"width": width, "height": 844})
        cards.add_init_script("localStorage.setItem('board.view', 'screens')")
        cards.goto("/#T5")
        expect(cards.locator('.scr-scroll[data-tid="T5"]')).to_be_visible()
        assert cards.locator("#scr-actions .scr-b").evaluate_all(labels_of) == ["open the chat"]
        cards.screenshot(path=OUT / f"cloud-question-card-{width}.png")
        cards.close()

        # the click sends the version each row showed: T2 changed since (an older version on the way), so the server
        # closes T1 alone and the page names T2 as left alone
        def older_t2(route):
            body = json.loads(route.request.post_data)
            body["threads"]["T2"] = "an older version"
            route.continue_(post_data=json.dumps(body))
        page.route("**/api/accept-done", older_t2)
        with page.expect_response("**/api/accept-done") as first:
            accept.click()
        assert first.value.json()["closed"] == ["T1"], first.value.text()
        expect(page.locator("body")).to_contain_text("Left alone: T2")
        page.screenshot(path=OUT / f"accept-count-left-alone-{width}.png", full_page=True)
        page.unroute("**/api/accept-done")
        expect(accept).to_have_text("accept (1)")
        with page.expect_response("**/api/accept-done") as second:
            accept.click()
        assert second.value.json()["closed"] == ["T2"], second.value.text()
        expect(accept).to_have_text("accept")
        after = page.request.get("/api/state").json()["threads"]
        # T1 and T2 are done; the probe, the open question and the cloud task's question are left as they were
        assert {tid: after[tid]["status"] for tid in threads} == {"T1": "done", "T2": "done", "T3": "need",
                                                                    "T4": "need", "T5": "need"}, after

        # the user's written answer, typed in the chat: filed as the user's own, it ends the pause, once
        page.goto("/#T5")
        expect(asked).to_be_visible()
        page.locator("#msg").fill("Only src/parser.py")
        with page.expect_response("**/api/send") as sent:
            page.locator("#msg").press("Enter")
        assert sent.value.status == 200, sent.value.text()
        filed = sent.value.json()["message"]
        assert (filed["principal"], filed["text"]) == ("user", "Only src/parser.py"), filed
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            now = page.request.get("/api/state").json()
            mine = [m for m in now["messages"] if m["thread"] == "T5" and m.get("text") == "Only src/parser.py"]
            if "cloudPaused" not in now["threads"]["T5"] and mine and mine[0]["state"] == "answered":
                break
            time.sleep(0.2)
        assert "cloudPaused" not in now["threads"]["T5"], now["threads"]["T5"]
        assert len(mine) == 1 and mine[0]["state"] != "queued", mine
        assert mine[0]["state"] == "answered" and mine[0].get("cloudAnswer") == "mT5", mine   # its run went and came back
        # its chat after the answer (the panel moved on when T5 left "needs you": open it again): the answer under the
        # user's name, and the question no longer waits for it
        page.goto("/")
        page.goto("/#T5")
        answer = page.locator("#conv .message").filter(has_text="Only src/parser.py")
        expect(answer.first).to_be_visible()
        expect(answer.first.locator(".who")).to_contain_text("you")
        expect(page.locator("#conv")).not_to_contain_text("write your answer below")
        page.screenshot(path=OUT / f"cloud-question-answered-{width}.png", full_page=True)
        browser.close()


@pytest.mark.parametrize("launcher", ["installed", "missing"])
@pytest.mark.parametrize("width", [1440, 390])
def test_a_held_cloud_question_is_left_to_its_written_answer(tmp_path, width, launcher):
    # The orchestrator holds T5, whose cloud task asked which file, and T6, which asked nothing. T6 alone gets the
    # hold's "continue here" and the Paused tab's "resume (1)". T5's row, card and chat say its cloud task waits for
    # the user's written answer and offer no button for it, the server refuses the hold's button and leaves T5 out of
    # a resume, and the answer typed in its chat lifts the hold and ends the pause, past the board's words an older
    # click left queued and the user's own words from before the question, which wait behind it. Neither gets a
    # "send now" while the question waits, and nothing says the question was answered. Where its run can't start (no
    # Codex cloud client), the question waits for a written answer again, and a later answer is taken as the first was.
    at, ran = "2026-12-27T09:00:00Z", "2026-11-30T09:00:00Z"
    sid = "019f0000-0000-7000-8000-000000000001"
    question = f"Cloud task {sid} paused. Question: Which file should the parser fix touch?"
    release = "The hold is lifted: continue where you stopped."
    threads = {
        "T5": {"title": "Parser fix", "engine": "codex", "cloud": True, "cloudProvider": "codex", "codex_sid": sid,
               "cloudSid": sid, "cloudPaused": "mT5"},
        "T6": {"title": "Export report"},
    }
    for tid, thread in threads.items():
        # cwd: anything run for it works in the test's own folder, never in the checkout
        thread.update(id=tid, status="need", driver="board", run="idle", updated=at, cwd=str(tmp_path), needs="",
                      hold={"why": "parked for the judge", "by": "orchestrator", "at": at, "stop": False},
                      options=[{"label": "continue here", "text": release, "rec": False}])
    messages = [
        {"id": "mT5", "thread": "T5", "state": "failed", "cloudInput": True, "principal": "user", "at": ran,
         "answeredAt": ran, "text": "fix the parser", "answer": question},
        # the board's words an older "continue here" left waiting behind the question
        {"id": "qT5", "thread": "T5", "state": "queued", "principal": "board", "via": "button", "at": ran,
         "text": release},
        # the user's own words, queued while its cloud turn ran, before it asked: the board marks them so as it starts
        {"id": "eT5", "thread": "T5", "state": "queued", "principal": "user", "at": "2026-11-30T08:59:00Z",
         "text": "also bump the version"},
        {"id": "mT6", "thread": "T6", "state": "answered", "at": ran, "answeredAt": ran, "text": "carry on",
         "answer": "Export report: half done.\nDONE: the export\nLEFT: the import\nNEEDS YOU: nothing\nGOAL REACHED: no"},
    ]
    state = {"threads": threads, "messages": messages, "permissions": [], "orchRounds": {"on": False}}
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    labels_of = ("bs => bs.map(b => { const c = b.cloneNode(true); "
                 "c.querySelectorAll('.kbd-hint').forEach(k => k.remove()); return c.textContent.trim(); })")
    OUT.mkdir(parents=True, exist_ok=True)
    # the answer's run: a Codex cloud client stands ready (a stand-in), or there is none and the run can't start
    client = codex_cloud_client(tmp_path, sid) if launcher == "installed" else str(tmp_path / "no-codex-client")
    with server(tmp_path, overrides={"BOARD_CODEX_CLOUD": client}) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": width, "height": 844})
        page.add_init_script("localStorage.setItem('board.view', 'chat')")
        page.goto("/")
        hdr = {"Origin": url, "Content-Type": "application/json"}
        listed = page.request.get("/api/state").json()["threads"]
        assert {tid: listed[tid]["tab"] for tid in threads} == {"T5": "paused", "T6": "paused"}, listed
        page.locator('.toolbar .tab[data-f="paused"]').click()
        resume = page.locator("#accept-done")
        expect(resume).to_have_text("resume (1)")
        row5, row6 = page.locator('#rows [data-t="T5"]'), page.locator('#rows [data-t="T6"]')
        expect(row5).to_contain_text("its cloud task waits for your written answer: write it to go on")
        expect(row5.locator("[data-act-opt]")).to_have_count(0)
        expect(row5.locator("[data-act-cont]")).to_have_count(0)
        expect(row6).to_contain_text("nothing needed from you")
        expect(row6.locator("[data-act-opt]", has_text="continue here")).to_have_count(1)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.screenshot(path=OUT / f"held-cloud-question-rows-{width}.png", full_page=True)
        # the server: the hold's button for T5 is refused, and a resume that names T5 leaves it as it is
        refused = page.request.post("/api/send", data=json.dumps({"thread": "T5", "text": release, "by": "you",
                                                                  "via": "button"}), headers=hdr)
        assert refused.status == 409 and "written answer" in refused.json()["error"], refused.text()
        skipped = page.request.post("/api/resume-held", data=json.dumps({"tab": "paused", "threads": ["T5"]}),
                                    headers=hdr)
        assert skipped.json()["resumed"] == [] and "written answer" in skipped.json()["skipped"]["T5"], skipped.text()
        for mid in ("qT5", "eT5"):          # "send now" on what waits behind the question: refused, the hold stays
            sent_now = page.request.post("/api/send-now", data=json.dumps({"id": mid}), headers=hdr)
            assert sent_now.status == 409 and "written answer" in sent_now.json()["error"], sent_now.text()
        # the page's "resume (1)" resumes T6 alone
        with page.expect_response("**/api/resume-held") as resp:
            resume.click()
        assert resp.value.status == 200 and resp.value.json()["resumed"] == ["T6"], resp.value.text()
        expect(page.locator("body")).to_contain_text("Resumed T6")
        page.screenshot(path=OUT / f"held-cloud-question-resumed-{width}.png", full_page=True)
        t5 = page.request.get("/api/state").json()["threads"]["T5"]
        assert t5.get("hold") and t5.get("cloudPaused") == "mT5", t5
        # its card: only the chat, and a line that says what goes on
        cards = browser.new_page(base_url=url, viewport={"width": width, "height": 844})
        cards.add_init_script("localStorage.setItem('board.view', 'screens')")
        cards.goto("/#T5")
        expect(cards.locator('.scr-scroll[data-tid="T5"]')).to_be_visible()
        expect(cards.locator("body")).to_contain_text("only your written answer goes on")
        assert cards.locator("#scr-actions .scr-b").evaluate_all(labels_of) == ["open the chat"]
        cards.screenshot(path=OUT / f"held-cloud-question-card-{width}.png")
        cards.close()
        # its chat: the question, no quick button, and a play key that is off
        page.goto("/#T5")
        expect(page.locator('#conv [data-tid="T5"][data-mid="mT5"]')).to_contain_text("asks you")
        expect(page.locator("#conv .quick")).to_have_count(0)
        # nothing queued behind the question answers it, and what waits there gets no "send now"
        expect(page.locator("#conv .q-gone")).to_have_count(0)
        expect(page.locator("#conv [data-qnow]")).to_have_count(0)
        expect(page.locator('#conv [data-qedit="eT5"]')).to_have_count(1)
        expect(page.locator("#runkey")).to_be_disabled()
        page.screenshot(path=OUT / f"held-cloud-question-chat-{width}.png")
        def answer_with(text):
            # the user's written answer, typed in its chat: filed as the user's own, then it goes on as the answer
            page.locator("#msg").fill(text)
            with page.expect_response("**/api/send") as sent:
                page.locator("#msg").press("Enter")
            assert sent.value.status == 200, sent.value.text()
            filed = sent.value.json()["message"]
            assert (filed["principal"], filed["text"]) == ("user", text), filed
            deadline, behind = time.monotonic() + 30, None
            while time.monotonic() < deadline:
                now = page.request.get("/api/state").json()
                mine = [m for m in now["messages"] if m["thread"] == "T5" and m.get("text") == text]
                if mine and mine[0]["state"] != "queued" and behind is None:
                    # the moment it left the queue, first: what waited from before the question was still there
                    behind = {m["id"]: m["state"] for m in now["messages"] if m["id"] in ("qT5", "eT5")}
                if mine and mine[0]["state"] in ("answered", "failed"):
                    break
                time.sleep(0.2)
            assert behind == {"qT5": "queued", "eT5": "queued"}, behind
            assert len(mine) == 1, mine
            return now["threads"]["T5"], mine[0]

        t5, mine = answer_with("Only src/parser.py")
        assert not t5.get("hold"), t5                       # the user's own words lift the hold
        if launcher == "installed":
            # its run went and came back: the pause is over, and it went first, as the answer to the question
            assert mine["state"] == "answered" and "cloudPaused" not in t5, (t5, mine)
            assert mine.get("cloudAnswer") == "mT5", mine
        else:
            # no client to run it: the answer never reached the cloud task, so its question waits for a written answer
            # again, and what was written before it still waits behind that answer
            assert mine["state"] == "failed" and mine["answer"].startswith("the run couldn't start"), mine
            assert t5.get("cloudPaused") == "mT5" and "cloudAnswer" not in mine, (t5, mine)
            page.goto("/")
            page.goto("/#T5")
            expect(page.locator("#conv")).to_contain_text("write your answer below: only that goes on.")
            expect(page.locator("#conv [data-qnow]")).to_have_count(0)
            # and the note under the answer that couldn't start points to the written answer, not to a continue
            expect(page.locator("#conv")).to_contain_text("its cloud task still waits for your written answer: write it below.")
            expect(page.locator("#conv")).not_to_contain_text("pick continue below")
            page.screenshot(path=OUT / f"held-cloud-question-not-started-{width}.png", full_page=True)
            # a later written answer is taken as the answer again, past what waited, and fails here as the first did
            t5, again = answer_with("Only src/parser.py, please")
            assert again["state"] == "failed" and t5.get("cloudPaused") == "mT5", (t5, again)
        page.goto("/")
        page.goto("/#T5")
        answer = page.locator("#conv .message").filter(has_text="Only src/parser.py")
        expect(answer.first).to_be_visible()
        expect(answer.first.locator(".who")).to_contain_text("you")
        page.screenshot(path=OUT / (f"held-cloud-question-answered-{width}.png" if launcher == "installed"
                                    else f"held-cloud-question-answered-again-{width}.png"), full_page=True)
        browser.close()


def test_working_status(tmp_path):
    from continuity.stand_in import make_claude  # noqa: F401  (same fixture family as the thread view test)

    build(tmp_path)
    path = tmp_path / "state.json"
    state = json.loads(path.read_text())
    state["permissions"] = []
    ids = [t for t in state["threads"] if t != "ORCH"][:2]
    closed, running = ids
    state["threads"][closed].update(status="done", cloud=True, engine="codex", run="idle", needs="", hold=None, held=False, startWhen=None, snoozeUntil=None)
    state["threads"][running].update(status="need", cloud=True, engine="codex", run="idle", needs="")
    state["messages"] = [m for m in state["messages"] if m["thread"] not in ids]
    state["messages"] += [
        dict(id="qdone", thread=closed, state="queued", principal="board", at="2026-12-20T05:18:05Z", text="old automatic notice"),
        # the same message on an open thread is queued work, which does count
        dict(id="qrun", thread=running, state="queued", principal="user", at="2026-12-20T05:18:05Z", text="work"),
    ]
    path.write_text(json.dumps(state))
    with server(tmp_path) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": 1440, "height": 900})
        page.goto("/")
        threads = page.request.get("/api/state").json()["threads"]
        assert threads[closed]["tab"] == "done", {k: v for k, v in threads[closed].items() if k in ("status", "tab", "run", "needs", "hold", "held", "startWhen", "snoozeUntil", "waitFor", "slotWait")}
        # a queued message on a cloud-waiting open thread is a wait, not running work
        assert threads[running]["tab"] == "waiting", threads[running]["tab"]
        counts = page.request.get("/api/state?lazy=1").json()["tabCounts"]
        assert counts["working"] == 0 and counts["done"] >= 1, counts
        for _ in range(2):   # and again after a reload
            page.locator('[data-f="done"]').click()
            expect(page.locator("#n-done")).to_have_text(str(counts["done"]))
            expect(page.locator("#n-working")).to_have_text("0")
            row = page.locator(f'#rows [data-t="{closed}"]')
            expect(row).to_be_visible()
            assert "snooze" not in row.inner_text().lower()
            page.locator('[data-f="waiting"]').click()
            expect(page.locator(f'#rows [data-t="{running}"]')).to_be_visible()
            expect(page.locator(f'#rows [data-t="{closed}"]')).to_have_count(0)
            page.reload()
        browser.close()


@pytest.mark.parametrize("width", [1440, 390])
@pytest.mark.parametrize("locale", ["en-US", "de-DE"])
def test_screens_and_snooze_times_are_24h_local_once(tmp_path, width, locale):
    long_id = "T" + "1234567890" * 4
    msgs = [dict(id="s1", state="answered", at="2026-12-20T22:58:10Z", answeredAt="2026-12-20T23:00:20Z",
                 text="Question s1", title="Result s1", subtitle="Export checked", summary="Totals match",
                 answer="Full answer s1 " + "Detailed report. " * 40),
            dict(id="s2", state="answered", at="2026-12-21T11:00:10Z", answeredAt="2026-12-21T11:00:50Z",
                 text="Question s2", title="Result s2", subtitle="Export checked", summary="Totals match",
                 answer="Full answer s2")]
    build(tmp_path)
    path = tmp_path / "state.json"
    state = json.loads(path.read_text())
    state["permissions"] = []
    state["threads"] = {long_id: dict(state["threads"]["T1"], id=long_id, status="need", run="idle", needs="",
                                      engine="claude", driver="board", cwd=str(tmp_path),
                                      snoozeUntil="2999-01-01T11:30:00Z"),
                        "ORCH": state["threads"]["ORCH"]}
    state["messages"] = [dict(thread=long_id, principal="user", **m) for m in msgs]
    path.write_text(json.dumps(state))
    with server(tmp_path, settings={"agents": "claude"}) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        ctx = browser.new_context(base_url=url, viewport={"width": width, "height": 844}, locale=locale, timezone_id="Europe/Berlin")
        page = ctx.new_page()
        page.add_init_script("localStorage.setItem('board.view', 'screens')")
        page.goto(f"/#{long_id}")
        page.locator('[data-f="all"]').click()
        card = page.locator(f'.scr-scroll[data-tid="{long_id}"]')
        expect(card).to_be_visible()
        for phase in ("before", "expanded", "reload"):
            if phase == "expanded":
                card.locator(".scr-full summary").click()
                expect(card.locator(".scr-fulltext")).to_be_visible()
                card.locator(".scr-earlier summary").click()
                history = card.locator("[data-history-id=s1]")
                expect(history).to_be_visible()
                # the overnight pair: the question 23:58 on the 20th, its reply 00:00 on the 21st, once each
                who = history.locator(".who").all_inner_texts()
                assert re.search(r"\b23:58\b", who[0]) and re.search(r"\b00:00\b", who[1]), who
            elif phase == "reload":
                page.reload()
                card = page.locator(f'.scr-scroll[data-tid="{long_id}"]')
                expect(card).to_be_visible()
            text = page.locator("body").inner_text()
            assert not re.search(r"\b(AM|PM|am|pm)\b|\b24:\d\d\b|Invalid|NaN", text), (phase, text)
            for who in card.locator(".who").all_inner_texts():
                assert len(re.findall(r"\d\d:\d\d", who)) <= 1, who
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), phase
            # the id button stays inside the card instead of being clipped at its edge
            ident = page.locator(f'.scr-id[data-scr-open="{long_id}"]')
            expect(ident).to_be_visible()
            # A live redraw must not land between measuring the button and its card.
            geometry = page.wait_for_function("""tid => {
                const button = [...document.querySelectorAll('.scr-id')].find(el => el.dataset.scrOpen === tid);
                if (!button) return null;
                const card = button.closest('.scr-top').parentElement;
                const boxes = [button, card].map(element => {
                    const box = element.getBoundingClientRect();
                    return element.isConnected && box.width > 0 && box.height > 0
                        && getComputedStyle(element).visibility === 'visible' ? box.toJSON() : null;
                });
                return boxes.every(Boolean) ? boxes : null;
            }""", arg=long_id)
            box, card_box = geometry.json_value()
            geometry.dispose()
            assert box and card_box and box["x"] + box["width"] <= card_box["x"] + card_box["width"] + 1, (box, card_box)
            assert box["width"] > 0 and box["height"] > 0, box
            OUT.mkdir(parents=True, exist_ok=True)
            page.locator(".brand").scroll_into_view_if_needed()
            page.screenshot(path=OUT / f"screens-times-{locale}-{width}-{phase}.png")
        # the snooze control states its time on the 24-hour clock
        page.locator('[data-f="all"]').click()
        snooze = page.locator(f'[data-snooze-open="{long_id}"]').first
        listed = page.request.get("/api/state").json()["threads"][long_id]
        assert listed.get("snoozeUntil"), {k: listed.get(k) for k in ("status", "tab", "snoozeUntil")}
        title = snooze.get_attribute("title", timeout=5000) or ""
        assert "snoozed until" in title and not re.search(r"\b(AM|PM)\b", title, re.I), title
        assert re.search(r"\b12:30\b", title), title
        ctx.close()
        browser.close()
