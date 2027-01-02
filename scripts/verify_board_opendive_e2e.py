"""Run with uv run python -I scripts/verify_board_opendive_e2e.py OUTPUT.

Leave BOARD_OPENDIVE unset for headless Chromium (also under Xvfb).
On a dedicated, single 1440x900 desktop at scale 1, set it to the path of
OpenDive's Cua Driver 0.87 executable. This starts a separate MCP session
with desktop input. Keep Chromium focused and the viewport at screen origin.

Protocol sources: https://github.com/elreco/opendive/blob/main/app/cua.js
and app/cua-actions.js (legacy named tools). The local latency report only
benchmarks Playwright. No cogit-tool-computer-use package or transport schema
was present in the checkout or environment. This targets the underlying driver
directly. The app's own desktop function is internal and requires its approval
and observation context. Send and think are modeled by the shared benchmark.
"""
import base64
import json
from contextlib import contextmanager, nullcontext
from io import BytesIO
from queue import Empty, Queue
from threading import Thread
from collections.abc import Iterator

import os
import subprocess
import sys
import time
import tempfile
from pathlib import Path

from PIL import Image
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


class Driver:
    def __init__(self, process: subprocess.Popen[bytes]):
        self.process = process
        self.responses: Queue[bytes] = Queue()
        self.sequence = 0

    def read(self) -> None:
        if self.process.stdout is None:
            raise RuntimeError("Missing driver output")
        for line in self.process.stdout:
            self.responses.put(line)
        self.responses.put(b"")

    def send(self, **fields: object) -> None:
        if self.process.stdin is None:
            raise RuntimeError("Missing driver input")
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **fields}).encode() + b"\n")
        self.process.stdin.flush()

    def request(self, method: str, **params: object) -> dict:
        self.sequence += 1
        self.send(id=self.sequence, method=method, params=params)
        deadline = time.monotonic() + 10
        while True:
            try:
                line = self.responses.get(timeout=max(0, deadline - time.monotonic()))
            except Empty:
                raise TimeoutError(method) from None
            if not line:
                raise RuntimeError("Cua Driver disconnected")
            reply = json.loads(line)
            if "method" in reply and "id" not in reply:
                continue
            if reply.get("id") != self.sequence or "error" in reply:
                raise RuntimeError(f"Invalid Cua response to {method}")
            result = reply["result"]
            if result.get("isError"):
                raise RuntimeError(f"Cua rejected {params.get('name')}")
            return result

    def click(self, x: int, y: int) -> None:
        self.request("tools/call", name="click", arguments=dict(scope="desktop", x=x, y=y))

    def capture(self) -> bytes:
        result = self.request("tools/call", name="get_desktop_state", arguments={"max_image_dimension": 0})
        images = [item for item in result["content"] if item["type"] == "image"]
        if len(images) != 1:
            raise ValueError("Expected one desktop image")
        with Image.open(BytesIO(base64.b64decode(images[0]["data"], validate=True))) as image:
            if image.size != (1440, 900):
                raise ValueError("Expected a 1440x900 desktop")
            png = BytesIO()
            image.save(png, "PNG")
            return png.getvalue()


@contextmanager
def connect(*command: str) -> Iterator[Driver]:
    with subprocess.Popen([*command, "mcp", "--direct", "--legacy-mcp"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        driver = Driver(process)
        reader = Thread(target=driver.read, daemon=True)
        reader.start()
        try:
            result = driver.request("initialize", protocolVersion="2025-06-18", capabilities={},
                                    clientInfo={"name": "board", "version": "1"})
            if result["protocolVersion"] != "2025-06-18":
                raise ValueError("Unsupported MCP version")
            driver.send(method="notifications/initialized")
            yield driver
        finally:
            process.kill()
            reader.join(timeout=2)


def verify(page: Page, output: Path, adapter: Driver | None) -> None:
    capture = adapter.capture if adapter else page.screenshot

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
            adapter.click(x, y)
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
            with connect(adapter) if adapter else nullcontext() as driver:
                verify(page, output, driver)
            browser.close()
        finally:
            board.stop()


if __name__ == "__main__":
    run(Path(sys.argv[1]))
