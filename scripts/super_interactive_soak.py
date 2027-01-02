"""Interactive user-simulation soak of the Super channel, with Playwright video and burst screenshots.

A simulated human chats with `Super` in a headless browser, the way a person does:
- types slowly (key by key) and sends short incremental follow-ups;
- queues rapid messages while Super is still answering, with a steering note in the middle of the burst, and checks
  that every message gets exactly one reply, in the order sent, without breaking the conversation;
- forks the conversation (measuring fork latency) and checks that what is said in a fork stays in that fork;
- measures every reply's latency (p50/p95), per viewport.

Each viewport (desktop 1440x900, mobile 390x844) records a .webm video and burst screenshots into --out, with a
report.json that lists every file for a vision critique.

    uv run python -I scripts/super_interactive_soak.py --serve --out super-soak          # a throwaway local board
    uv run python -I scripts/super_interactive_soak.py --url http://127.0.0.1:7821 --out super-soak

--url must be a board the browser can open as its own page (the board on this machine: run this next to it). --serve
starts a throwaway board on a free port with an empty data folder (no provider CLIs: routed work only queues).

Video needs the ffmpeg build that matches the installed Playwright (`playwright install ffmpeg`); without it no .webm is
written and the run fails. Where that download is not possible, set PLAYWRIGHT_BROWSERS_PATH to a folder holding
`ffmpeg-<revision>/ffmpeg-linux` (the revision the error names) as a link to a recent system ffmpeg, and BOARD_CHROMIUM to
a Chromium binary. An older ffmpeg may reject Playwright's options and record nothing.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
VIEWPORTS = {"desktop": (1440, 900), "mobile": (390, 844)}
SLOW_MESSAGES = ("status", "round", "rules", "wave: T1 board/a.py board/b.py; T2 board/c.py; T3 board/a.py")
SUPER_PLACEHOLDER = "write to Super"
STEER = "steer: keep the change small and behind a setting"


def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile (0 for no values)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100.0 * len(ordered)))
    return round(ordered[rank - 1], 2)


def latency_stats(values: list[float]) -> dict[str, Any]:
    return {"n": len(values), "p50_ms": percentile(values, 50), "p95_ms": percentile(values, 95),
            "max_ms": round(max(values), 2) if values else 0.0}


# ---- a throwaway board (--serve)

def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.contextmanager
def throwaway_board(data: Path, *, env_overrides: dict[str, str] | None = None) -> Iterator[str]:
    """Start server.py on a free port with an isolated data folder; yields its URL and stops it afterwards."""
    from http.client import HTTPConnection, HTTPException

    port = _free_port()
    data.mkdir(parents=True, exist_ok=True)
    (data / "settings.json").write_text(json.dumps({"ci_watch": False, "settle_routine": False}), encoding="utf-8")
    (data / "policy.json").write_text(json.dumps({"preset": "strict"}), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    env.update(BOARD_PORT=str(port), BOARD_DATA=str(data), BOARD_SETTINGS=str(data / "settings.json"),
               BOARD_AUTHORITY=str(data / "authority.md"), BOARD_POLICY=str(data / "policy.json"),
               BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0", BOARD_NO_BROWSER="1", BOARD_PAGE_FROM_DISK="1",
               BOARD_CLAUDE=str(data / "absent-claude"), BOARD_PI=str(data / "absent-pi"),
               BOARD_AGY=str(data / "absent-agy"))
    env.update(env_overrides or {})
    log = data / f"server-{port}.log"
    with log.open("wb") as err, subprocess.Popen([sys.executable, "-I", "server.py"], cwd=ROOT, env=env,
                                                 stderr=err) as proc:
        try:
            deadline = time.monotonic() + 60
            while True:
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("the throwaway board did not start:\n" + log.read_text(errors="replace")[-4000:])
                try:
                    conn = HTTPConnection("127.0.0.1", port, timeout=1)
                    conn.request("GET", "/api/health")
                    if conn.getresponse().status == 200:
                        break
                except (OSError, HTTPException):
                    time.sleep(0.1)
            yield f"http://127.0.0.1:{port}"
        finally:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()


# ---- the simulated human

class Human:
    """One browser page driving the Super channel like a person, with timings."""

    def __init__(self, page: Any, tag: str, shots: Path, *, type_delay_ms: int, burst_shots: int):
        self.page, self.tag, self.shots = page, tag, shots
        self.type_delay_ms, self.burst_shots = type_delay_ms, burst_shots
        self.files: list[str] = []
        self.latencies: list[float] = []
        self._n = 0
        self.placeholders: list[str] = []         # the composer's placeholder while messages are in flight

    def note_placeholder(self) -> None:
        self.placeholders.append(str(self.page.locator("#super-msg").get_attribute("placeholder") or ""))

    def api(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        res: dict[str, Any] = self.page.evaluate(
            """async ([method, path, body]) => {
                const t0 = performance.now();
                const r = await fetch(path, {method, headers: {'Content-Type': 'application/json'},
                  body: body ? JSON.stringify(body) : undefined});
                const text = await r.text();
                let json = null; try { json = JSON.parse(text); } catch (_) {}
                return {status: r.status, body: json, ms: performance.now() - t0};
            }""",
            [method, path, body],
        )
        return res

    def shot(self, name: str) -> str:
        self._n += 1
        path = self.shots / f"{self.tag}-{self._n:03d}-{name}.png"
        self.page.screenshot(path=str(path), animations="disabled")
        self.files.append(str(path))
        return str(path)

    def burst(self, name: str, *, gap_s: float = 0.12) -> None:
        for i in range(self.burst_shots):
            self.shot(f"{name}-b{i}")
            time.sleep(gap_s)

    # The page shows a window of the latest turns, so a count of reply bubbles stops growing on a long chat: a reply is
    # there when the last bubble is Super's and the user bubble before it holds the text that was sent.
    _ANSWERED_JS = """text => {
        const all = [...document.querySelectorAll('#super-chat .message')];
        const last = all[all.length - 1], prev = all[all.length - 2];
        return !!last && !!prev && last.classList.contains('super') && prev.classList.contains('user')
            && prev.textContent.trim().endsWith(text);
    }"""

    def wait_answered(self, text: str, timeout_s: float) -> None:
        self.page.wait_for_function(self._ANSWERED_JS, arg=text, timeout=timeout_s * 1000)

    def open_super(self) -> None:
        # the left panel is always Super's: no channel switch, whichever chat the right canvas shows
        with self.page.expect_response(lambda r: "/api/super/chat" in r.url and r.request.method == "GET"):
            self.page.goto("/#ORCH")
        self.page.locator("#super-head").wait_for(state="visible", timeout=20000)
        self.shot("open")

    def say_slowly(self, text: str, *, timeout_s: float = 30.0) -> float:
        """Type key by key, press Enter, wait for Super's reply in the page; returns the reply latency in ms."""
        box = self.page.locator("#super-msg")
        box.click()
        half = max(1, len(text) // 2)
        box.press_sequentially(text[:half], delay=self.type_delay_ms)
        self.shot("typing")                                      # mid-typing, as a person would see it
        box.press_sequentially(text[half:], delay=self.type_delay_ms)
        t0 = time.perf_counter()
        box.press("Enter")
        self.note_placeholder()
        self.wait_answered(text, timeout_s)
        ms = (time.perf_counter() - t0) * 1000
        self.latencies.append(ms)
        self.burst("reply")
        return ms

    def rapid_burst(self, texts: list[str], *, timeout_s: float = 60.0) -> dict[str, Any]:
        """Send every text as fast as a person can hit Enter, while Super is still answering the first."""
        box = self.page.locator("#super-msg")
        box.click()
        t0 = time.perf_counter()
        for text in texts:
            box.fill(text)
            box.press("Enter")
            self.note_placeholder()
        self.shot("queued")
        self.page.wait_for_timeout(300)                          # a board state update lands while the queue drains
        self.note_placeholder()
        self.wait_answered(texts[-1], timeout_s)
        drain_ms = (time.perf_counter() - t0) * 1000
        self.burst("drained")
        return {"sent": len(texts), "drain_ms": round(drain_ms, 2)}


def check_conversation(chat: dict[str, Any], sent: list[str]) -> dict[str, Any]:
    """Every sent text appears once, in order, each followed by exactly the reply that answers it."""
    msgs = chat.get("messages") or []
    problems: list[str] = []
    roles = [m.get("role") for m in msgs]
    for i in range(0, len(roles) - 1, 2):
        if roles[i] != "user" or roles[i + 1] != "super":
            problems.append(f"turn {i}: roles {roles[i]}/{roles[i + 1]} break user/super alternation")
            break
    if len(roles) % 2:                                   # the pairing below would silently drop the last turn
        last = msgs[-1]
        problems.append(f"turn {len(roles) - 1}: " + (f"user message {last.get('id')} is unanswered"
                                                        if roles[-1] == "user" else f"orphan reply {last.get('id')}"))
    for user, reply in zip(msgs[::2], msgs[1::2], strict=False):
        if (reply.get("meta") or {}).get("reply_to") != user.get("id"):
            problems.append(f"reply {reply.get('id')} does not answer {user.get('id')}")
    user_texts = [m.get("text") for m in msgs if m.get("role") == "user"]
    tail = user_texts[-len(sent):] if sent else []
    if tail != sent:
        problems.append(f"order: sent {sent!r}, board kept {tail!r}")
    raw_seqs = [(m.get("meta") or {}).get("seq") for m in msgs if m.get("role") == "user"]
    seqs: list[int] = [s for s in raw_seqs if isinstance(s, int)]
    if seqs != sorted(seqs):
        problems.append("sequence numbers are out of order")
    server_ms = [float((m.get("meta") or {}).get("ms") or 0) for m in msgs if m.get("role") == "super"]
    queued_ms = [float((m.get("meta") or {}).get("queued_ms") or 0) for m in msgs if m.get("role") == "super"]
    return {"ok": not problems, "problems": problems, "turns": len(msgs), "server_ms": latency_stats(server_ms),
            "server_queued_ms": latency_stats(queued_ms)}


def exercise_forks(human: Human, n: int) -> dict[str, Any]:
    """Fork n times (measuring latency), write in each fork, and check nothing leaks to main or a sibling."""
    fork_ms: list[float] = []
    server_ms: list[float] = []
    ids: list[str] = []
    problems: list[str] = []
    main_before = human.api("GET", "/api/super/chat?limit=200")["body"]["messages"]
    for i in range(n):
        res = human.api("POST", "/api/super/chat/fork", {"label": f"soak {human.tag} {i}"})
        if res["status"] != 200:
            problems.append(f"fork {i}: HTTP {res['status']} {res['body']}")
            continue
        fork_ms.append(float(res["ms"]))
        server_ms.append(float(res["body"].get("ms") or 0))
        ids.append(res["body"]["fork"]["id"])
    for fid in ids:
        res = human.api("POST", "/api/super/chat", {"text": f"status only-in-{fid}", "fork": fid})
        if res["status"] != 200:
            problems.append(f"write to {fid}: HTTP {res['status']}")
    main_after = human.api("GET", "/api/super/chat?limit=200")["body"]["messages"]
    if [m["id"] for m in main_after] != [m["id"] for m in main_before]:
        problems.append("the main channel changed while only forks were written to")
    for fid in ids:
        msgs = human.api("GET", f"/api/super/chat?limit=200&fork={fid}")["body"]["messages"]
        text = " ".join(m.get("text") or "" for m in msgs)
        if f"only-in-{fid}" not in text:
            problems.append(f"{fid} lost its own message")
        leaked = [o for o in ids if o != fid and f"only-in-{o}" in text]
        if leaked:
            problems.append(f"{fid} shows messages of {leaked}")
    conv = human.page.locator("#conv").inner_text()
    if any(f"only-in-{fid}" in conv for fid in ids):
        problems.append("a fork's message shows in the main channel on the page")
    for fid in ids:
        human.api("POST", "/api/super/chat/fork", {"drop": fid})
    return {"ok": not problems, "problems": problems, "forks": len(ids), "latency": latency_stats(fork_ms),
            "server_latency": latency_stats(server_ms)}


def _rel(path: str, out: Path) -> str:
    """A path relative to the output folder, with forward slashes: the report moves with its folder."""
    return Path(os.path.relpath(Path(path).resolve(), out.resolve())).as_posix()


def soak_viewport(browser: Any, url: str, name: str, out: Path, *, rounds: int, burst: int, forks: int,
                  type_delay_ms: int, burst_shots: int) -> dict[str, Any]:
    width, height = VIEWPORTS[name]
    tag = f"{name}-{width}x{height}"
    video_dir = out / "video" / tag
    shots = out / "shots"
    video_dir.mkdir(parents=True, exist_ok=True)
    shots.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    context = browser.new_context(base_url=url, viewport={"width": width, "height": height},
                                  record_video_dir=str(video_dir), record_video_size={"width": width, "height": height})
    page = context.new_page()
    page.add_init_script("localStorage.setItem('board.view', 'chat')")
    page.on("pageerror", lambda exc: errors.append(f"pageerror: {exc}"))
    page.on("console", lambda msg: errors.append(f"console: {msg.text}") if msg.type == "error" else None)
    human = Human(page, tag, shots, type_delay_ms=type_delay_ms, burst_shots=burst_shots)
    sent: list[str] = []
    bursts: list[dict[str, Any]] = []
    try:
        human.open_super()
        for r in range(rounds):
            for text in SLOW_MESSAGES:
                human.say_slowly(text)
                sent.append(text)
            texts = [f"status q{r}.{i}" for i in range(burst)]
            texts.insert(len(texts) // 2, STEER)                 # a steering note in the middle of the burst
            bursts.append(human.rapid_burst(texts))
            sent.extend(texts)
            human.say_slowly(f"status after burst {r}")        # the conversation goes on normally afterwards
            sent.append(f"status after burst {r}")
        chat = human.api("GET", "/api/super/chat?limit=200")["body"]
        conversation = check_conversation(chat, sent[-min(len(sent), 90):])
        fork_report = exercise_forks(human, forks)
        human.shot("final")
        dims = page.evaluate("({sw: document.documentElement.scrollWidth, iw: window.innerWidth})")
    finally:
        video = page.video
        context.close()
    video_path = str(video.path()) if video else ""
    video_ok = bool(video_path) and Path(video_path).is_file() and Path(video_path).stat().st_size > 0
    if not video_ok:
        errors.append("no video was recorded (Playwright needs its ffmpeg to encode .webm)")
    wrong = sorted({p for p in human.placeholders if p != SUPER_PLACEHOLDER})
    if wrong or not human.placeholders:
        errors.append(f"the composer stopped naming Super while sending: {wrong or 'never checked'}")
    return {
        "viewport": tag,
        "reply_latency": latency_stats(human.latencies),
        "bursts": bursts,
        "conversation": conversation,
        "forks": fork_report,
        "overflow_px": max(0, int(dims["sw"]) - int(dims["iw"])),
        "composer_placeholders": human.placeholders,
        "errors": errors,
        "video": _rel(video_path, out) if video_ok else "",
        "screenshots": [_rel(f, out) for f in human.files],
    }


def run_soak(url: str, out: Path, *, viewports: tuple[str, ...] = ("desktop", "mobile"), rounds: int = 1,
             burst: int = 5, forks: int = 3, type_delay_ms: int = 60, burst_shots: int = 3,
             chromium: str | None = None) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    out.mkdir(parents=True, exist_ok=True)
    started = time.time()
    results: list[dict[str, Any]] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chromium or os.getenv("BOARD_CHROMIUM") or None)
        try:
            for name in viewports:
                results.append(soak_viewport(browser, url, name, out, rounds=rounds, burst=burst, forks=forks,
                                             type_delay_ms=type_delay_ms, burst_shots=burst_shots))
        finally:
            browser.close()
    all_latency = [x for r in results for x in ([r["reply_latency"]["p50_ms"]] if r["reply_latency"]["n"] else [])]
    ok = all(r["conversation"]["ok"] and r["forks"]["ok"] and not r["errors"] and r["overflow_px"] == 0
             for r in results)
    report = {
        "ok": ok,
        "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
        "seconds": round(time.time() - started, 1),
        "settings": {"rounds": rounds, "burst": burst, "forks": forks, "type_delay_ms": type_delay_ms},
        "viewports": results,
        "p50_of_viewport_p50s_ms": percentile(all_latency, 50),
        "paths": "relative to this report's folder",
        "vision_inputs": [f for r in results for f in [r["video"], *r["screenshots"]] if f],
    }
    (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    where = ap.add_mutually_exclusive_group(required=True)
    where.add_argument("--url", help="a running board the browser opens as its own page")
    where.add_argument("--serve", action="store_true", help="start a throwaway board with an empty data folder")
    ap.add_argument("--out", default="super-soak", help="folder for video, screenshots and report.json")
    ap.add_argument("--viewports", default="desktop,mobile", help="comma list of: " + ", ".join(VIEWPORTS))
    ap.add_argument("--rounds", type=int, default=1, help="slow-typing + burst rounds per viewport")
    ap.add_argument("--burst", type=int, default=5, help="rapid messages per burst (plus one steering note)")
    ap.add_argument("--forks", type=int, default=3, help="forks per viewport")
    ap.add_argument("--type-delay-ms", type=int, default=60, help="delay between keys while typing slowly")
    ap.add_argument("--burst-shots", type=int, default=3, help="screenshots per burst")
    args = ap.parse_args(argv)
    names = tuple(v.strip() for v in args.viewports.split(",") if v.strip())
    unknown = [v for v in names if v not in VIEWPORTS]
    if unknown or not names:
        ap.error(f"unknown viewport(s): {unknown}")
    out = Path(args.out)
    kw = {"viewports": names, "rounds": max(1, args.rounds), "burst": max(1, args.burst), "forks": max(0, args.forks),
          "type_delay_ms": max(0, args.type_delay_ms), "burst_shots": max(1, args.burst_shots)}
    if args.serve:
        with tempfile.TemporaryDirectory(prefix="board-super-soak-") as tmp, throwaway_board(Path(tmp)) as url:
            report = run_soak(url, out, **kw)
    else:
        report = run_soak(args.url.rstrip("/"), out, **kw)
    for r in report["viewports"]:
        lat, fk = r["reply_latency"], r["forks"]["latency"]
        print(f"{r['viewport']}: reply p50 {lat['p50_ms']} ms, p95 {lat['p95_ms']} ms · fork p50 {fk['p50_ms']} ms, "
              f"p95 {fk['p95_ms']} ms · order {'ok' if r['conversation']['ok'] else 'BROKEN'} · "
              f"forks {'isolated' if r['forks']['ok'] else 'LEAK'} · errors {len(r['errors'])}")
    print(f"report: {out / 'report.json'} ({'PASS' if report['ok'] else 'FAIL'})")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
