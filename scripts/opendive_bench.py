from itertools import pairwise
import json
import os
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.request import urlopen

from playwright.sync_api import sync_playwright


def desktop_point(x, y, geometry):
    extra_width, extra_height, left, top = geometry
    return x + left + extra_width // 2, y + top + extra_height


def run(url):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path="/usr/bin/chromium", headless=False, args=["--kiosk", "--app=" + url, "--window-position=0,0"]
        )
        page = browser.new_page(no_viewport=True)
        page.goto(url)
        page.wait_for_selector("#menu-btn")
        page.wait_for_timeout(1000)
        command = ["node", str(Path(__file__).with_suffix(".cjs"))]
        if os.getenv("FATT_BOARD"):
            page.evaluate("document.title = 'Board benchmark'")
            page.wait_for_timeout(300)
            command = [
                os.environ["FATT_BOARD"],
                str(Path(__file__).with_name("fatt_opendive.cjs").resolve()),
                os.environ["OPENDIVE_ROOT"],
                os.environ["OPENDIVE_MODE"],
            ]
        driver = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        if driver.stdin is None or driver.stdout is None:
            raise RuntimeError("Missing driver pipes")
        try:
            for i in range(12):
                for method in ["dive", "pw"] if i % 2 == 0 else ["pw", "dive"]:
                    page.keyboard.press("Escape")
                    page.evaluate("document.querySelector('#view-threads').click()")
                    page.wait_for_selector("#who", state="hidden")
                    page.wait_for_timeout(300)
                    start = time.perf_counter_ns()
                    if method == "pw":
                        page.screenshot()
                    else:
                        print("capture", file=driver.stdin, flush=True)
                        if driver.stdout.readline().strip() != "ok":
                            raise RuntimeError("Driver failed")
                    captured = time.perf_counter_ns()
                    box = page.locator("#menu-btn").bounding_box()
                    if box is None:
                        raise RuntimeError("Settings button disappeared")
                    x = round(box["x"] + box["width"] / 2)
                    y = round(box["y"] + box["height"] / 2)
                    offset = page.evaluate("[outerWidth-innerWidth,outerHeight-innerHeight,screenX,screenY]")
                    if method == "dive":
                        x, y = desktop_point(x, y, offset)
                    decided = time.perf_counter_ns()
                    if method == "pw":
                        page.mouse.click(x, y)
                    else:
                        print(json.dumps(dict(x=x, y=y)), file=driver.stdin, flush=True)
                        if driver.stdout.readline().strip() != "ok":
                            raise RuntimeError("Driver failed")
                    sent = time.perf_counter_ns()
                    page.wait_for_selector("#who", timeout=3000)
                    end = time.perf_counter_ns()
                    if i >= 2:
                        stamps = [start, captured, decided, sent, end]
                        print(
                            "fatt" if method == "dive" and os.getenv("FATT_BOARD") else method,
                            *(round((b - a) / 1e6, 2) for a, b in pairwise(stamps)),
                            round((end - start) / 1e6, 2),
                            flush=True,
                        )
        finally:
            driver.stdin.close()
            driver.wait(timeout=10)
            browser.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as data:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = dict(
            os.environ,
            BOARD_PORT=str(port),
            BOARD_DATA=data,
            BOARD_SETTINGS=data + "/settings.json",
            BOARD_SELF_UPDATE="0",
            BOARD_CLEANUP="0",
            BOARD_NO_BROWSER="1",
        )
        server = subprocess.Popen([".venv/bin/python", "-I", "server.py"], env=env, stdout=subprocess.DEVNULL)
        try:
            url = f"http://127.0.0.1:{port}/"
            for _ in range(100):
                try:
                    with urlopen(url, timeout=1):
                        break
                except OSError:
                    time.sleep(0.1)
            run(url)
        finally:
            server.terminate()
            server.wait(timeout=10)
