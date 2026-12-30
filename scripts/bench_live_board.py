"""Reproducible request-path benchmark of a real board server on a synthesized board of realistic size.

    uv run python -I scripts/bench_live_board.py [--threads 1200] [--messages 50000] [--decisions-mb 40] [--json out.json]

It never touches the live board: it seeds a fresh data folder in the temp directory (board.db through the real store,
plus a decisions.jsonl of the given size), starts ``server.py`` on a free port with that folder (no browser, no
self-update, no cleanup, the zero-cost fixture engine) and times what the page and probes ask for:

- GET /api/health (idle, and while /api/state and the live-update stream are being built)
- GET /login and GET / (the first-visit cookie handoff and the page itself)
- GET /api/state and /api/state?lazy=1 (what the page renders), the first /api/events frame (first paint)
- POST /api/send on an idle thread (the user's send)

It prints one line per measurement (median / p95 / max in ms) and, with --json, writes them to a file.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
import pathlib
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]

SEED = r"""
import json, os, random, sys, time
sys.path.insert(0, sys.argv[1])
threads_n, messages_n, decisions_mb = int(sys.argv[2]), int(sys.argv[3]), float(sys.argv[4])
from board import config, store
rnd = random.Random(1228)
old = "2026-11-02T10:00:00Z"
recent = store.now()
words = ("board thread merge staging review check push branch test fix page state slow lock save store send "
         "health payload decision watcher sqlite request browser cloud engine answer summary option").split()
def prose(n):
    return " ".join(rnd.choice(words) for _ in range(n))
threads = {"ORCH": {"id": "ORCH", "title": "orchestrator", "status": "need", "driver": "board", "run": "idle",
                    "needs": "Check the waiting threads", "updated": recent, "created": old,
                    "options": [{"label": "continue", "text": "Continue", "rec": True}]}}
tids = []
for i in range(1, threads_n + 1):
    tid = f"T{i:04d}"
    tids.append(tid)
    r = i / threads_n
    status = "done" if r < 0.8 else ("need" if r < 0.97 else "working")
    threads[tid] = {"id": tid, "title": f"{prose(6)} {i}", "goal": prose(60), "status": status, "driver": "board",
                    "run": "idle", "engine": "fixture-agent", "cwd": sys.argv[5], "created": old,
                    "updated": recent if status != "done" else old,
                    "needs": prose(12) if status == "need" else "",
                    "options": [{"label": "continue", "text": "Continue with the next item.", "rec": True},
                                {"label": "review", "text": prose(20), "rec": False}] if status != "done" else []}
messages = []
for i in range(messages_n):
    tid = tids[i % threads_n]
    messages.append({"id": f"m{i:06d}", "thread": tid, "principal": "user", "state": "answered",
                     "text": prose(40), "at": old, "answeredAt": old,
                     "answer": f"{prose(150)}\nDONE: {prose(15)}\nLEFT: {prose(10)}\nNEEDS YOU: nothing",
                     "subtitle": prose(8)})
store.state.update(threads=threads, messages=messages)
store.save_and_push()
store.flush()
# decisions.jsonl of the live size: one JSON line per board/engine decision
target = int(decisions_mb * 1024 * 1024)
with open(store.DECISIONS_LOG, "w", encoding="utf-8") as f:
    written, k = 0, 0
    month = recent[:8]
    while written < target:
        line = json.dumps({"thread": tids[k % threads_n], "decision": rnd.choice(["continue", "answer", "review", "park"]),
                           "source": "engine", "reason": prose(30), "at": f"{month}{1 + k % 18:02d}T10:00:00Z"}) + "\n"
        f.write(line)
        written += len(line)
        k += 1
print(json.dumps({"threads": len(threads), "messages": len(messages),
                  "db_mb": round((config.DATA / "board.db").stat().st_size / 2**20, 1),
                  "decisions_mb": round(store.DECISIONS_LOG.stat().st_size / 2**20, 1)}))
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def seed(data: pathlib.Path, threads: int, messages: int, decisions_mb: float) -> dict[str, Any]:
    """A board of the given size in ``data`` through the real store (fresh interpreter, isolated BOARD_DATA)."""
    data.mkdir(parents=True, exist_ok=True)
    work = data / "work"
    work.mkdir(exist_ok=True)
    out = subprocess.run([sys.executable, "-I", "-c", SEED, str(ROOT), str(threads), str(messages), str(decisions_mb),
                          str(work)], env=board_env(data, 0), cwd=ROOT, check=True, capture_output=True, text=True,
                         timeout=900).stdout
    return json.loads(out.strip().splitlines()[-1])


SPAWN_DELAY = 0.0       # --spawn-delay: every git call the server makes first waits this long (a Windows process start)


def git_shim(folder: pathlib.Path, delay: float) -> pathlib.Path:
    """A `git` ahead of the real one on PATH that sleeps ``delay`` seconds first: what one process start costs on a
    busy Windows PC. Any git call left in a request's path then shows up in that request's time."""
    real = shutil.which("git")
    if not real or os.name == "nt":
        raise SystemExit("--spawn-delay needs a POSIX git on PATH")
    folder.mkdir(parents=True, exist_ok=True)
    shim = folder / "git"
    log = folder / "calls.log"           # one line per git process the server started: what it was asked
    shim.write_text(f"#!/bin/sh\necho \"$*\" >> '{log}'\nsleep {delay}\nexec {real} \"$@\"\n", encoding="utf-8")
    shim.chmod(0o755)
    return folder


def board_env(data: pathlib.Path, port: int) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    if SPAWN_DELAY > 0 and port:
        env["PATH"] = str(git_shim(data / "git-shim", SPAWN_DELAY)) + os.pathsep + env.get("PATH", "")
    env.update(BOARD_DATA=str(data), BOARD_PORT=str(port), BOARD_SETTINGS=str(data / "settings.json"),
               BOARD_AUTHORITY=str(data / "authority.md"), BOARD_POLICY="strict", BOARD_SELF_UPDATE="0",
               BOARD_CLEANUP="0", BOARD_NO_BROWSER="1", BOARD_CANARY="0", BOARD_FIXTURE_AGENT="1", BOARD_DECIDER_MODE="fixture", BOARD_SESSION="",
               PYTHONUNBUFFERED="1")
    if not (data / "settings.json").exists():
        (data / "settings.json").write_text("{}", encoding="utf-8")
    return env


class Board:
    """A real ``server.py`` process on a free port with the given data folder."""

    def __init__(self, data: pathlib.Path):
        self.data, self.port = data, free_port()
        self.log = open(data / "server.log", "w", encoding="utf-8")
        self.started = time.perf_counter()
        self.proc = subprocess.Popen([sys.executable, "-I", *((os.environ["BENCH_WRAP"], str(ROOT)) if os.environ.get("BENCH_WRAP") else (str(ROOT / "server.py"),))], cwd=ROOT,
                                     env=board_env(data, self.port), stdout=self.log, stderr=subprocess.STDOUT)
        self.cookie = ""
        self.ready_s = self._wait_ready()
        headers, _, _ = self.get("/login", auth=False)
        self.cookie = (headers.get("Set-Cookie") or "").split(";", 1)[0]

    def _wait_ready(self, timeout: float = 300) -> float:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("server exited: " + (self.data / "server.log").read_text(errors="replace")[-3000:])
            try:
                status, _ = self.status("/api/health", auth=False)
                if status == 200:
                    return time.perf_counter() - self.started
            except OSError:
                pass
            time.sleep(0.1)
        raise TimeoutError("server did not answer /api/health")

    def request(self, method: str, path: str, body: Any = None, *, auth: bool = True,
                timeout: float = 60) -> tuple[Any, bytes, float]:
        headers = {"Host": f"127.0.0.1:{self.port}"}
        if auth and self.cookie:
            headers["Cookie"] = self.cookie
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers.update({"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.port}"})
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            t = time.perf_counter()
            c.request(method, path, data, headers)
            with c.getresponse() as r:
                raw = r.read()
                ms = (time.perf_counter() - t) * 1e3
                if r.status >= 400:
                    raise RuntimeError(f"{method} {path} -> {r.status}: {raw[:300]!r}")
                return r.headers, raw, ms
        finally:
            c.close()

    def get(self, path: str, **kw: Any) -> tuple[Any, bytes, float]:
        return self.request("GET", path, **kw)

    def status(self, path: str, auth: bool = True) -> tuple[int, float]:
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            t = time.perf_counter()
            c.request("GET", path, headers={"Host": f"127.0.0.1:{self.port}",
                                            **({"Cookie": self.cookie} if auth and self.cookie else {})})
            with c.getresponse() as r:
                r.read()
                return r.status, (time.perf_counter() - t) * 1e3
        finally:
            c.close()

    def first_event_ms(self) -> tuple[float, int, float | None]:
        """Time to the first /api/events frame (the whole page state: what the page paints first), its size, and the
        server's own CPU ms for it (its headers go once the frame is made)."""
        s = socket.create_connection(("127.0.0.1", self.port), timeout=60)
        try:
            t = time.perf_counter()
            s.sendall(f"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nCookie: {self.cookie}\r\n\r\n".encode())
            buf = b""
            while True:
                chunk = s.recv(1 << 20)
                if not chunk:
                    break
                buf += chunk
                head, sep, rest = buf.partition(b"\r\n\r\n")
                if sep and b"\n\n" in rest:
                    timing = next((line.split(b":", 1)[1].decode() for line in head.split(b"\r\n")
                                   if line.lower().startswith(b"server-timing:")), None)
                    return (time.perf_counter() - t) * 1e3, len(rest), server_cpu_ms(timing)
            raise RuntimeError("events stream closed before its first frame")
        finally:
            s.close()

    def baseline_ms(self) -> float:
        """A round trip through the same server that does no board work: a request for a host the board does not
        serve is refused at its first check, before any lock, file or git. What the machine adds at that moment."""
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        try:
            t = time.perf_counter()
            c.request("GET", "/api/health", headers={"Host": "baseline.invalid"})
            with c.getresponse() as r:
                r.read()
                ms = (time.perf_counter() - t) * 1e3
                if r.status != 403:
                    raise RuntimeError(f"the baseline request was not refused at once: {r.status}")
                return ms
        finally:
            c.close()

    def stop(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(20)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(20)
        self.log.close()


def server_cpu_ms(timing: str | None) -> float | None:
    """The request's own work as the server reports it (Server-Timing: cpu;dur=<ms>, the CPU time of the thread that
    answered): what a busy machine stretches in wall-clock time but not in CPU time."""
    for entry in (timing or "").split(","):
        name, *params = (part.strip() for part in entry.split(";"))
        if name == "cpu":
            for param in params:
                key, _, value = param.partition("=")
                if key == "dur":
                    return float(value)
    return None


def stats(samples: list[float]) -> dict[str, float]:
    s = sorted(samples)
    return {"n": len(s), "median": round(statistics.median(s), 1),
            "p95": round(s[min(len(s) - 1, round(0.95 * (len(s) - 1)))], 1), "max": round(s[-1], 1)}


def measure(board: Board, rounds: int = 10) -> dict[str, Any]:
    """Wall-clock ms of every request kind; the server's own CPU ms for each ("<kind>_cpu", from its Server-Timing); and,
    around each health probe, the round trip of a request that does no board work ("baseline_<when>"). Under page load
    the probe and its concurrent control start at the same barrier, and their wall-time difference is recorded."""
    out: dict[str, Any] = {"ready_s": round(board.ready_s, 2)}
    wall: dict[str, list[float]] = {}
    cpu: dict[str, list[float]] = {}

    def timed(key: str, got: tuple[Any, bytes, float]) -> bytes:
        wall.setdefault(key, []).append(got[2])
        if (own := server_cpu_ms(got[0].get("Server-Timing"))) is not None:
            cpu.setdefault(key, []).append(own)
        return got[1]

    def health_probe(sample: str, parallel_control: ThreadPoolExecutor | None = None) -> None:
        control = wall.setdefault(f"baseline_{sample}", [])
        control.extend(board.baseline_ms() for _ in range(3))
        if parallel_control is None:
            timed(f"health_{sample}", board.get("/api/health", auth=False))
        else:
            start = threading.Barrier(2)

            def paired_control() -> float:
                start.wait()
                return board.baseline_ms()

            concurrent = parallel_control.submit(paired_control)
            start.wait()
            probe = board.get("/api/health", auth=False)
            timed(f"health_{sample}", probe)
            baseline_ms = concurrent.result()
            control.append(baseline_ms)
            wall.setdefault(f"health_{sample}_overhead", []).append(probe[2] - baseline_ms)
        # A burst of runner load can start after the first control requests finish.
        control.extend(board.baseline_ms() for _ in range(3))

    for _ in range(rounds):
        timed("login", board.get("/login", auth=False))
    for _ in range(rounds):
        timed("page", board.get("/"))
    for name in ("board.js", "board.css"):
        for _ in range(3):
            timed(name, board.get("/static/" + name))
    for _ in range(max(rounds * 3, 30)):
        health_probe("idle")
    for _ in range(3):                    # a probe every few seconds: past any short cache
        time.sleep(5.5)
        health_probe("spaced")
    sizes = {}
    for key, path in (("state", "/api/state"), ("state_lazy", "/api/state?lazy=1")):
        for _ in range(rounds):
            sizes[key + "_kb"] = round(len(timed(key, board.get(path))) / 1024, 1)
    out.update(sizes)
    firsts = [board.first_event_ms() for _ in range(min(rounds, 5))]
    wall["first_event"] = [f[0] for f in firsts]
    if all(f[2] is not None for f in firsts):
        cpu["first_event"] = [float(f[2] or 0) for f in firsts]
    out["first_event_kb"] = round(firsts[-1][1] / 1024, 1)
    # health while the page's heavy reads run in parallel (a second tab, the live stream, a probe)
    stop = threading.Event()

    def load() -> None:
        while not stop.is_set():
            board.get("/api/state")

    with ThreadPoolExecutor(max_workers=2) as pool, ThreadPoolExecutor(max_workers=1) as control_pool:
        workers = [pool.submit(load) for _ in range(2)]
        try:
            time.sleep(0.2)
            for _ in range(30):
                health_probe("under_load", control_pool)
        finally:
            stop.set()
        for worker in workers:
            worker.result()
    for k in range(min(rounds, 5)):
        tid = f"T{1000 + k:04d}"
        timed("send", board.request("POST", "/api/send", {"thread": tid, "text": f"benchmark send {k} at {time.time():.3f}"}))
    for key, samples in wall.items():
        out[key] = stats(samples)
    for key, samples in cpu.items():
        out[key + "_cpu"] = stats(samples)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--threads", type=int, default=1200)
    ap.add_argument("--messages", type=int, default=50000)
    ap.add_argument("--decisions-mb", type=float, default=40.0)
    ap.add_argument("--rounds", type=int, default=10)
    ap.add_argument("--spawn-delay", type=float, default=0.0,
                    help="seconds every git process start of the server costs (a busy Windows PC: 0.5-1)")
    ap.add_argument("--extra-procs", type=int, default=0,
                    help="idle python processes kept running meanwhile (the live PC had 137)")
    ap.add_argument("--seed-cache", help="seed this folder once and reuse it; every run works on a fresh copy of it")
    ap.add_argument("--json", help="write the results here")
    args = ap.parse_args(argv)
    global SPAWN_DELAY
    SPAWN_DELAY = args.spawn_delay
    sleepers = [subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(3600)"])
                for _ in range(args.extra_procs)]
    tmp = tempfile.mkdtemp(prefix="board-bench-")
    data = pathlib.Path(tmp) / "data"
    try:
        seeded = pathlib.Path(args.seed_cache) if args.seed_cache else data
        t = time.perf_counter()
        if not (seeded / "board.db").exists():
            info = seed(seeded, args.threads, args.messages, args.decisions_mb)
            info["seed_s"] = round(time.perf_counter() - t, 1)
            print("seeded", json.dumps(info), flush=True)
        if seeded != data:           # never the cached seed itself: sends and runs would pile up across runs
            shutil.copytree(seeded, data, ignore=shutil.ignore_patterns("server.log", "git-shim"))
        board = Board(data)
        try:
            result = measure(board, args.rounds)
        finally:
            board.stop()
        for k, v in result.items():
            print(f"{k:18} {v}", flush=True)
        if args.json:
            pathlib.Path(args.json).write_text(json.dumps(result, indent=2), encoding="utf-8")
    finally:
        for p in sleepers:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
