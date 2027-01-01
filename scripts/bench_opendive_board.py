"""Per-action latency of real Board UI clicks, split into six clocks, against three click-loop profiles.

    uv run python -I scripts/bench_opendive_board.py [--rounds 15] [--think-a11y-ms 1000] [--think-vision-ms 1500] [--json out.json]
    xvfb-run -a uv run python -I scripts/bench_opendive_board.py --headed      # a real (virtual) display instead of headless

It seeds a small board in the temp folder, starts the real ``server.py`` (zero-cost fixture engine, never the live board),
drives it with Playwright and times four actions: click a filter tab, open a thread, switch the Bridge view (the
screens/chat key), toggle Settings. Every action is split into the six clocks of a desktop-control loop
(see, send, think, act, app, check; Freefall's observation, transport, inference, dispatch, app response, feedback):

- measured here: see (snapshot or screenshot), act (the click call without the part the page was already answering), app (pointer down until the page shows the result,
  on the next frame), check (a second snapshot or screenshot), plus the bytes a screenshot puts on the wire
- modeled, never measured here: think (the model's time, ``--think-*-ms``) and send (bytes / ``--uplink-mbps``)

The profiles are then composed from those clocks: ``local`` (OpenDive's/Freefall's no-model fast path: act + app),
``a11y`` (snapshot, model, act, snapshot) and ``vision`` (screenshot, model, act, screenshot). No vendor loop is run;
the profiles show where the time of such a loop goes on this UI, and the think values are assumptions to override.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
import tempfile
import time
from typing import Any
from collections.abc import Callable

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import bench_live_board as live  # noqa: E402

CLOCKS = ("see", "send", "think", "act", "app", "check")
PROFILES = ("local", "a11y", "vision")
# Assumptions for the modeled clocks (override on the command line); not measurements of any product.
THINK_A11Y_MS = 1000.0
THINK_VISION_MS = 1500.0
UPLINK_MBPS = 50.0

# The page's own end of a click: stamp the pointer down, then report when `ready()` first holds on a frame.
PROBE = """
window.__bench = {down: 0};
addEventListener('pointerdown', () => { window.__bench.down = performance.now(); }, true);
window.__bench.wait = (ready, limit) => new Promise(resolve => {
  const end = performance.now() + limit;
  const tick = () => {
    if (ready()) return resolve(performance.now() - window.__bench.down);
    if (performance.now() > end) return resolve(-1);
    requestAnimationFrame(tick);
  };
  tick();
});
null;
"""


def percentile(samples: list[float], q: float) -> float:
    s = sorted(samples)
    return s[min(len(s) - 1, int(q * len(s)))]


def summarize(samples: list[float]) -> dict[str, float]:
    return {"median": round(percentile(samples, 0.5), 2), "p95": round(percentile(samples, 0.95), 2),
            "max": round(max(samples), 2)}


def send_ms(nbytes: int, uplink_mbps: float) -> float:
    """Wire time of ``nbytes`` at ``uplink_mbps`` (the model round trip itself is the think clock)."""
    return nbytes * 8 / (uplink_mbps * 1000.0)


def compose(measured: dict[str, float], *, think_a11y: float, think_vision: float, uplink_mbps: float) -> dict[str, dict[str, float]]:
    """Six clocks per profile from the measured ones. ``measured`` holds see_a11y, see_vision, shot_bytes, act, app,
    check_a11y, check_vision. Clocks a profile does not spend are 0; ``total`` is their sum."""
    act, app = measured["act"], measured["app"]
    out = {
        "local": dict(see=0.0, send=0.0, think=0.0, act=act, app=app, check=0.0),
        "a11y": dict(see=measured["see_a11y"], send=0.0, think=think_a11y, act=act, app=app, check=measured["check_a11y"]),
        "vision": dict(see=measured["see_vision"], send=send_ms(int(measured["shot_bytes"]), uplink_mbps),
                       think=think_vision, act=act, app=app, check=measured["check_vision"]),
    }
    for clocks in out.values():
        clocks["total"] = round(sum(clocks[c] for c in CLOCKS), 2)
    return out


def actions(page: Any) -> list[tuple[str, Callable[[], None], str, Callable[[], None]]]:
    """(name, click, ready-expression, undo): the undo puts the page back, outside the timing."""
    def tab() -> None:
        page.locator('.toolbar .tab[data-f="all"]').click()

    def thread() -> None:        # the first row that is not the open one: every round changes the selection
        row = page.locator('#rows tr[data-t]:not([aria-selected="true"])').first
        page.evaluate("t => { window.__bench.target = t; }", row.get_attribute("data-t"))
        row.click()

    def bridge() -> None:
        page.locator("#panel-view").click()

    def settings() -> None:
        page.locator("#menu-btn").click()
        page.locator('[data-menu="settings"]').click()

    def back_tab() -> None:
        page.locator('.toolbar .tab[data-f="need"]').click()

    def close_any() -> None:
        page.keyboard.press("Escape")

    return [
        ("click_tab", tab, "document.querySelector('.toolbar .tab[data-f=all]').getAttribute('aria-selected')==='true'", back_tab),
        ("open_thread", thread, "(()=>{const t=window.__bench.target;const r=t&&document.querySelector('#rows tr[data-t=\"'+t+'\"]');return !!r&&r.getAttribute('aria-selected')==='true'})()", lambda: None),
        ("switch_bridge_view", bridge, "document.getElementById('panel-view').getAttribute('aria-pressed')==='true'", bridge),
        ("toggle_settings", settings, "!!document.querySelector('#tab-runs')&&document.querySelector('#tab-runs').offsetParent!==null", close_any),
    ]


def run_action(page: Any, click: Callable[[], None], ready: str) -> dict[str, float]:
    t = time.perf_counter()
    page.locator("body").aria_snapshot()
    see_a11y = (time.perf_counter() - t) * 1000
    t = time.perf_counter()
    shot = page.screenshot()
    see_vision = (time.perf_counter() - t) * 1000
    page.evaluate("window.__bench.target = null")
    t = time.perf_counter()
    page.evaluate(f"() => {{ window.__bench.p = window.__bench.wait(() => ({ready}), 5000); }}")
    click()
    wall = (time.perf_counter() - t) * 1000
    app = float(page.evaluate("window.__bench.p"))
    act = max(0.0, wall - app)          # the click call also spans the page's response: count that part once, as app
    t = time.perf_counter()
    page.locator("body").aria_snapshot()
    check_a11y = (time.perf_counter() - t) * 1000
    t = time.perf_counter()
    page.screenshot()
    check_vision = (time.perf_counter() - t) * 1000
    return dict(see_a11y=see_a11y, see_vision=see_vision, shot_bytes=float(len(shot)), act=act, app=app,
                check_a11y=check_a11y, check_vision=check_vision)


def measure(url: str, cookie: str, rounds: int, *, headed: bool = False, think_a11y: float = THINK_A11Y_MS,
            think_vision: float = THINK_VISION_MS, uplink_mbps: float = UPLINK_MBPS) -> dict[str, Any]:
    import os
    from playwright.sync_api import sync_playwright

    result: dict[str, Any] = {"rounds": rounds, "assumptions": {"think_a11y_ms": think_a11y, "think_vision_ms": think_vision,
                                                                 "uplink_mbps": uplink_mbps}, "actions": {}}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"), headless=not headed)
        try:
            ctx = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
            page = ctx.new_page()
            page.goto(url + "/", wait_until="domcontentloaded")
            page.locator("#rows tr[data-t]").first.wait_for()
            page.evaluate(PROBE)
            result["browser"] = browser.version
            for name, click, ready, undo in actions(page):
                runs: list[dict[str, dict[str, float]]] = []
                for i in range(rounds + 1):
                    m = run_action(page, click, ready)
                    undo()
                    page.wait_for_timeout(50)
                    if m["app"] < 0:
                        raise RuntimeError(f"{name}: the page never showed the result")
                    if i:                                  # the first round warms caches and is dropped
                        runs.append(compose(m, think_a11y=think_a11y, think_vision=think_vision, uplink_mbps=uplink_mbps))
                result["actions"][name] = {
                    p: {c: summarize([r[p][c] for r in runs]) for c in (*CLOCKS, "total")} for p in PROFILES}
        finally:
            browser.close()
    return result


def report(result: dict[str, Any]) -> str:
    lines = [f"{'action':20}{'profile':8}" + "".join(f"{c:>9}" for c in (*CLOCKS, "total")) + "   (median ms)"]
    for name, profiles in result["actions"].items():
        for p in PROFILES:
            lines.append(f"{name:20}{p:8}" + "".join(f"{profiles[p][c]['median']:>9.1f}" for c in (*CLOCKS, "total")))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--threads", type=int, default=60)
    ap.add_argument("--messages", type=int, default=600)
    ap.add_argument("--rounds", type=int, default=15)
    ap.add_argument("--headed", action="store_true", help="headed Chromium (run it under xvfb-run)")
    ap.add_argument("--think-a11y-ms", type=float, default=THINK_A11Y_MS)
    ap.add_argument("--think-vision-ms", type=float, default=THINK_VISION_MS)
    ap.add_argument("--uplink-mbps", type=float, default=UPLINK_MBPS)
    ap.add_argument("--json", help="write the results here")
    args = ap.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="board-bench-ui-") as tmp:
        data = pathlib.Path(tmp) / "data"
        live.seed(data, args.threads, args.messages, 0.1)
        board = live.Board(data)
        try:
            result = measure(f"http://127.0.0.1:{board.port}", board.cookie, args.rounds, headed=args.headed,
                             think_a11y=args.think_a11y_ms, think_vision=args.think_vision_ms, uplink_mbps=args.uplink_mbps)
        finally:
            board.stop()
    print(report(result))
    if args.json:
        pathlib.Path(args.json).write_text(json.dumps(result, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
