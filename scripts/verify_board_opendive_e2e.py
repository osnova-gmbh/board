"""Run with uv run python -I scripts/verify_board_opendive_e2e.py OUTPUT.

For a dedicated desktop set BOARD_OPENDIVE to a computer-use adapter executable.
It receives a JSON action on stdin (screenshot -> PNG stdout, left_click
with coordinate -> exit zero). Use a 1440x900 display at scale 1.
Send and think are modeled using the shared benchmark defaults.
"""
import json
import os
import subprocess
import sys
import time
import tempfile
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench_live_board as live
import bench_opendive_board as bench

STEPS = (
    ("bridge", "#panel-view", "#panel-view[data-view=chat]"),
    ("boards", "#view-boards", "#boards-row > *"),
    ("threads", "#view-threads", "#rows tr[data-t]"),
    ("thread", "#rows tr[data-t]:not([aria-selected=true])", "#rows tr[aria-selected=true]"),
    ("settings", "#menu-btn", "#who"),
    ("stats", "#dash-open", "#dash-body .dash-head"),
    ("routes", "#stab-routes", "#dash-routes"),
)


def verify(page: Page, output: Path, adapter: str | None) -> None:
    def computer(**event: object) -> bytes:
        return subprocess.run([adapter or ""], input=json.dumps(event).encode(),
                              stdout=subprocess.PIPE, timeout=5, check=True).stdout

    def capture() -> bytes:
        return computer(action="screenshot") if adapter else page.screenshot()

    page.evaluate(bench.PROBE)
    metrics = {}
    for name, selector, result in STEPS:
        target = page.locator(selector).first
        target.click(trial=True)
        target.scroll_into_view_if_needed()
        box = target.bounding_box()
        if not box:
            raise AssertionError(name)
        x = round(box["x"] + box["width"] / 2)
        y = round(box["y"] + box["height"] / 2)
        if name == "bridge":
            result = "#panel-view[aria-pressed=false]" if target.get_attribute("aria-pressed") == "true" else result
        if name == "thread":
            result = f'#rows tr[data-t="{target.get_attribute("data-t")}"][aria-selected=true]'
        ready = f"document.querySelector({json.dumps(result)})?.getClientRects().length"
        page.evaluate("window.__bench.down = 0")
        page.evaluate(f"() => {{ window.__bench.p = window.__bench.wait(() => window.__bench.down && {ready}, 5000) }}")
        start = time.perf_counter()
        before = capture()
        see = (time.perf_counter() - start) * 1000
        start = time.perf_counter()
        if adapter:
            computer(action="left_click", coordinate=[x, y])
        else:
            page.mouse.click(x, y)
        wall = (time.perf_counter() - start) * 1000
        app = page.evaluate("window.__bench.p")
        start = time.perf_counter()
        after = capture()
        check = (time.perf_counter() - start) * 1000
        if app <= 0 or before == after or not after.startswith(b"\x89PNG"):
            raise AssertionError(f"{name}: expected {result} and changed PNG (app={app} ms)")
        (output / f"{name}.png").write_bytes(after)
        metrics[name] = bench.compose(
            dict(see_vision=see, check_vision=check, shot_bytes=len(before),
                 act=max(0.0, wall - app), app=app, see_a11y=0, check_a11y=0),
            think_a11y=0, think_vision=bench.THINK_VISION_MS, uplink_mbps=bench.UPLINK_MBPS,
        )["vision"]
    (output / "metrics.json").write_text(json.dumps(metrics, indent=2))


def run(output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    adapter = os.getenv("BOARD_OPENDIVE")
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        data = Path(tmp) / "data"
        live.seed(data, 30, 200, 0.05)
        board = live.Board(data)
        try:
            browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"),
                                         headless=not adapter, args=["--kiosk"] if adapter else [])
            page = browser.new_page(no_viewport=True) if adapter else browser.new_page(
                viewport={"width": 1440, "height": 900})
            page.set_default_timeout(5000)
            page.goto(f"http://127.0.0.1:{board.port}/")
            page.locator("#rows tr[data-t]").first.wait_for()
            verify(page, output, adapter)
            browser.close()
        finally:
            board.stop()


if __name__ == "__main__":
    run(Path(sys.argv[1]))
