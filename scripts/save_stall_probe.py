"""How long the board's requests wait while the state is saved: the probe, and a second board to run it against.

  python -I scripts/save_stall_probe.py bench --state PATH [--seconds 45] [--runs 20] [--port 7851] [--tree FOLDER]
      A second board on a COPY of a state.json (PATH is only read, never written; copy the live one first with a
      reader that shares delete access, or the live board may skip a save): the board's own page handler on its own
      port, its own save path (the writer thread, as app.main sets it), one open page (/api/events) and N simulated
      agent runs whose live text changes a few times a second, as real runs change it (runs._read_run: save_soon per
      step, save_and_push now and then). No agent, engine or GitHub call is made; the page's files come from this
      repository's last commit, as on the real board. --tree measures the board's code from another folder (an older
      version, e.g. `git archive origin/main | tar -x -C <folder>`). The probe runs in a process of its own; the copy
      is removed at the end.
  python -I scripts/save_stall_probe.py probe --url URL --state PATH [--seconds 45] [--cookie NAME=VALUE]
      Only the probe, against a board that runs already (PATH: that board's state.json, for its saves).

The probe sends a request every 0.2 s (the favicon: it does nothing but pass the board's checks) while it watches the
state file's modification time, and every 3 s does what a reload does (the page, its script and style, then the live
updates until the whole page state is in). It prints the latency percentiles, the requests over 100 ms and how long
before the next save each came, and the saves it saw. The bench adds how long a request waited for the state's lock,
how late a 5 ms sleep woke (the interpreter held by another thread) and how long each step of a save took.
"""
from __future__ import annotations

import argparse
import http.client
import itertools
import json
import os
import pathlib
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time

HERE = pathlib.Path(__file__).resolve().parent.parent


def pct(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, round(p / 100 * (len(xs) - 1)))]


def line(name: str, xs: list[float]) -> str:
    if not xs:
        return f"{name}: none"
    return (f"{name}: n={len(xs)} p50={pct(xs, 50):.0f} p95={pct(xs, 95):.0f} p99={pct(xs, 99):.0f} "
            f"max={max(xs):.0f} ms, over 100 ms: {sum(1 for x in xs if x > 100)}")


def get(host: str, port: int, path: str, cookie: str, timeout: float = 30) -> tuple[int, int]:
    c = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        c.request("GET", path, headers={"Host": f"{host}:{port}", "Cookie": cookie} if cookie else {"Host": f"{host}:{port}"})
        r = c.getresponse()
        body = r.read()
        return r.status, len(body)
    finally:
        c.close()


def post(host: str, port: int, path: str, body: dict, cookie: str) -> int:
    c = http.client.HTTPConnection(host, port, timeout=30)
    try:
        c.request("POST", path, body=json.dumps(body),
                  headers={"Host": f"{host}:{port}", "Origin": f"http://{host}:{port}", "Content-Type": "application/json",
                           "Cookie": cookie})
        r = c.getresponse()
        r.read()
        return r.status
    finally:
        c.close()


class Page:
    """An open page's live updates, read in a thread of its own: the rows and cards as the page has them, and a wait for
    the first update that shows a given change."""

    def __init__(self, host: str, port: int, cookie: str):
        self.threads: dict[str, dict] = {}
        self.perms: dict[str, dict] = {}
        self.cond = threading.Condition()
        self.conn = http.client.HTTPConnection(host, port, timeout=60)
        self.conn.request("GET", "/api/events", headers={"Host": f"{host}:{port}", "Cookie": cookie})
        self.resp = self.conn.getresponse()
        self.ready = threading.Event()
        self.at = 0.0                            # when the latest update came in
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        while True:
            ln = self.resp.fp.readline()
            if not ln:
                return
            if not ln.startswith(b"data: "):
                continue
            d = json.loads(ln[6:])
            got = time.time()
            with self.cond:
                self.at = got
                if d.get("full"):
                    self.threads = dict(d.get("threads") or {})
                    self.perms = {str(p.get("id")): p for p in d.get("permissions") or []}
                else:
                    th = d.get("threads") or {}
                    self.threads.update(th.get("set") or {})
                    for k in th.get("del") or []:
                        self.threads.pop(k, None)
                    pm = d.get("permissions") or {}
                    for p in pm.get("set") or []:
                        self.perms[str(p.get("id"))] = p
                    if "order" in pm:
                        keep = {str(i).split("#")[0] for i in pm["order"]}
                        self.perms = {k: v for k, v in self.perms.items() if k in keep}
                self.cond.notify_all()
            self.ready.set()

    def wait(self, test, timeout: float = 10.0) -> float | None:
        """When (time.time()) the update came in that gave the page what test() looks for, or None."""
        end = time.time() + timeout
        with self.cond:
            while not test(self):
                left = end - time.time()
                if left <= 0:
                    return None
                self.cond.wait(left)
            return self.at


def clicks(host: str, port: int, cookie: str, stop: threading.Event, out: dict) -> None:
    """What the user's clicks take: snooze or wake a thread, and answer a waiting card (the bench puts one up every 2 s),
    each every 2 s. For each: how long the board took to answer, and how long until the open page's live updates showed
    the change (the row's snooze, the card gone)."""
    page = Page(host, port, cookie)
    if not page.ready.wait(60):
        return
    with page.cond:
        tid = next((k for k, t in page.threads.items() if k != "ORCH" and t.get("status") == "need"
                    and not t.get("snoozeUntil")), "")
    while not stop.is_set() and tid:
        with page.cond:
            on = not page.threads.get(tid, {}).get("snoozeUntil")
        t0 = time.time()
        st = post(host, port, "/api/snooze", {"thread": tid, "hours": 1 if on else 0}, cookie)
        t1 = time.time()
        seen = page.wait(lambda p, on=on: bool(p.threads.get(tid, {}).get("snoozeUntil")) == on)
        if st == 200:
            out.setdefault("snooze answered", []).append((t1 - t0) * 1000)
            out.setdefault("snooze shown", []).append(((seen or time.time() + 99) - t0) * 1000)
        with page.cond:
            pid = next((k for k, p in page.perms.items() if p.get("state") == "waiting" and p.get("bench")), "")
        if pid:
            t0 = time.time()
            st = post(host, port, "/api/permission", {"id": pid, "allow": False, "message": "probe"}, cookie)
            t1 = time.time()
            seen = page.wait(lambda p, pid=pid: (p.perms.get(pid) or {}).get("state") != "waiting")
            if st == 200:
                out.setdefault("card answered", []).append((t1 - t0) * 1000)
                out.setdefault("card shown", []).append(((seen or time.time() + 99) - t0) * 1000)
        stop.wait(2.0)


def probe(host: str, port: int, state: pathlib.Path, seconds: float, cookie: str, extra: dict | None = None) -> dict:
    """The probe itself; returns the numbers it printed."""
    saves: list[float] = []
    stop = threading.Event()

    def watch() -> None:
        last = None
        while not stop.is_set():
            try:
                m = state.stat().st_mtime
            except OSError:
                m = None
            if m is not None and m != last:
                if last is not None:
                    saves.append(time.time())
                last = m
            time.sleep(0.02)

    threading.Thread(target=watch, daemon=True).start()
    small: list[tuple[float, float]] = []      # (when sent, ms)
    loads: list[tuple[float, float, int]] = []

    def reload() -> tuple[float, int]:
        """What a reload of the board asks for, one after the other: the page, its script and style, then the live
        updates until the whole page state is in (the page shows the board from that). ms and the state's size."""
        t0 = time.time()
        for path in ("/", "/static/board.js", "/static/board.css"):
            st, _ = get(host, port, path, cookie)
            if st != 200:
                raise OSError(f"{path}: {st}")
        c = http.client.HTTPConnection(host, port, timeout=30)
        try:
            c.request("GET", "/api/events", headers={"Host": f"{host}:{port}", "Cookie": cookie})
            r = c.getresponse()
            while True:
                ln = r.fp.readline()
                if not ln:
                    raise OSError("the live updates ended")
                if ln.startswith(b"data: "):
                    return (time.time() - t0) * 1000, len(ln)
        finally:
            c.close()

    def reloads() -> None:
        while not stop.is_set():
            t0 = time.time()
            try:
                ms, size = reload()
                loads.append((t0, ms, size))
            except OSError:
                pass
            stop.wait(3.0)

    threading.Thread(target=reloads, daemon=True).start()
    clicked: dict[str, list[float]] = {}
    threading.Thread(target=clicks, args=(host, port, cookie, stop, clicked), daemon=True).start()
    end = time.time() + seconds
    errors = 0
    while time.time() < end:
        t0 = time.time()
        try:
            st, _ = get(host, port, "/static/favicon.svg", cookie)
            if st != 200:
                errors += 1
        except OSError:
            errors += 1
        small.append((t0, (time.time() - t0) * 1000))
        time.sleep(max(0.0, 0.2 - (time.time() - t0)))
    stop.set()
    time.sleep(0.1)
    ms = [x for _, x in small]
    for k, v in clicked.items():
        print(line(k, v))
    print(line("favicon every 0.2 s", ms))
    print(line("reload every 3 s (page, script, style, whole state)", [x for _, x, _ in loads]) +
          (f", size {loads[-1][2] / 1e6:.2f} MB" if loads else ""))
    gaps = [b - a for a, b in itertools.pairwise(saves)]
    print(f"saves seen: {len(saves)}" + (f", every {statistics.median(gaps):.2f} s (median)" if gaps else ""))
    slow = [(t, x) for t, x in small if x > 100]
    before: list[str] = []
    for t, x in slow:
        nxt = next((s for s in saves if s >= t), None)
        before.append(f"{x:.0f} ms" + (f" ({nxt - t:.2f} s before a save)" if nxt else ""))
    if before:
        print("slow requests:", ", ".join(before[:20]) + (" ..." if len(before) > 20 else ""))
    if errors:
        print(f"requests that failed: {errors}")
    out = {"favicon": ms, "reload": [x for _, x, _ in loads], "state_bytes": loads[-1][2] if loads else 0,
           "saves": len(saves), "errors": errors, "slow": before, "clicks": clicked}
    for k, v in (extra or {}).items():
        print(line(k, v))
    return out


def bench(args: argparse.Namespace) -> int:
    src = pathlib.Path(args.state)
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-save-stall-"))
    try:
        shutil.copy(src, tmp / "state.json")
        for name in ("decisions.jsonl",):           # the decisions log the store reads; a copy as well
            if (src.parent / name).exists() and args.with_log:
                shutil.copy(src.parent / name, tmp / name)
        os.environ.update(BOARD_DATA=str(tmp), BOARD_PORT=str(args.port), BOARD_NO_BROWSER="1", BOARD_CLEANUP="0")
        tree = pathlib.Path(args.tree).resolve() if args.tree else HERE
        sys.path.insert(0, str(tree))                # the code to measure: this tree, or another (an older version)
        from board import config, payload, store, web
        if config.DATA != tmp:
            raise SystemExit("the copy only")
        spent: dict[str, list[float]] = {}

        def timed(name: str, f):                    # how long each step of a save takes, wherever it runs
            def run(*a, **k):
                t0 = time.perf_counter()
                try:
                    return f(*a, **k)
                finally:
                    spent.setdefault(name, []).append((time.perf_counter() - t0) * 1000)
            return run

        class HeldLock:                             # the state's lock, and how long each holder kept it
            def __init__(self, inner):
                self.inner, self.depth, self.since = inner, threading.local(), 0.0

            def __enter__(self):
                self.inner.acquire()
                d = getattr(self.depth, "n", 0)
                self.depth.n = d + 1
                if d == 0:
                    self.since = time.perf_counter()
                return self

            def __exit__(self, *exc):
                self.depth.n -= 1
                if self.depth.n == 0:
                    spent.setdefault("lock held", []).append((time.perf_counter() - self.since) * 1000)
                self.inner.release()

            def acquire(self, *a, **k):
                return self.inner.acquire(*a, **k)

            def release(self):
                return self.inner.release()

        if args.plain:                              # no timing wrappers: they cost a little themselves
            timed = lambda name, f: f
        else:
            store.lock = HeldLock(store.lock)
        payload.page_state = timed("page state built", payload.page_state)
        for mod, name, label in ((store, "_encode", "state.json encoded"), (store, "snapshot", "snapshot"),
                                 (store, "_snapshot", "snapshot"), (store, "housekeeping", "housekeeping"),
                                 (store, "write_state", "state.json written")):
            if hasattr(mod, name):                  # the older code has some of these only
                setattr(mod, name, timed(label, getattr(mod, name)))
        from board import pagefiles
        pagefiles.REPO = HERE                       # the page's files from a git repository, as on the real board
        pagefiles.head = timed("git HEAD looked up", pagefiles.head)
        store.SYNC_SAVE = False                     # as app.main: the writer thread writes state.json
        web.SYNC_SEND = False
        if args.switch:
            sys.setswitchinterval(args.switch)
        web.H._agent = lambda self: ""              # no process lookups: this probe is no agent run
        from http.server import ThreadingHTTPServer
        srv = ThreadingHTTPServer(("127.0.0.1", args.port), web.H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        cookie = f"{web.COOKIE}={config.SESSION}"
        stop = threading.Event()

        def page() -> None:                          # one open page: its live updates are built at every save
            c = http.client.HTTPConnection("127.0.0.1", args.port, timeout=60)
            c.request("GET", "/api/events", headers={"Host": f"127.0.0.1:{args.port}", "Cookie": cookie})
            r = c.getresponse()
            while not stop.is_set():
                if not r.fp.readline():
                    break

        threading.Thread(target=page, daemon=True).start()
        time.sleep(1.0)
        with store.lock:                             # N runs, each on an open thread of the copy
            open_ = [tid for tid, t in store.state["threads"].items() if t.get("status") != "done" and tid != "ORCH"]
            runs = []
            for i, tid in enumerate(open_[:args.runs]):
                msg = {"id": f"bench-{i}", "thread": tid, "text": "bench", "at": store.now(), "state": "running",
                       "startedAt": store.now(), "live": ""}
                store.state["messages"].append(msg)
                store.state["threads"][tid]["run"] = "running"
                runs.append((tid, msg))
        store.save_and_push()

        def run(tid: str, msg: dict) -> None:       # as runs._read_run: every step changes the live text
            rnd = random.Random(tid)  # noqa: S311 - timing only
            lines: list[str] = []
            n = 0
            while not stop.is_set():
                stop.wait(rnd.uniform(0.2, 1.2))
                n += 1
                lines.append(f"· step {n}: " + "x" * rnd.randint(20, 200))
                with store.lock:
                    msg["live"] = "\n".join(lines)[-4000:]
                    store.state["threads"][tid]["lastOutputAt"] = store.now()
                if n % 15 == 0:                       # a reply to a steered message, a cloud session's facts
                    store.save_and_push()
                else:
                    store.save_soon()

        for tid, msg in runs:
            threading.Thread(target=run, args=(tid, msg), daemon=True).start()

        def cards() -> None:                        # a permission card that waits, for the probe's card click
            ctid = open_[args.runs] if len(open_) > args.runs else open_[-1]
            n = 0
            while not stop.is_set():
                with store.lock:
                    up = any(p.get("bench") and p.get("state") == "waiting" for p in store.state["permissions"])
                    if not up:
                        n += 1
                        store.state["permissions"].append({"id": f"bench-card-{n}", "thread": ctid, "state": "waiting",
                                                           "tool": "Bash", "input": {"command": "echo probe"},
                                                           "at": store.now(), "bench": True})
                if not up:
                    store.save_and_push()
                stop.wait(1.0)

        threading.Thread(target=cards, daemon=True).start()
        lock_wait: list[float] = []
        lag: list[float] = []

        def lock_probe() -> None:
            while not stop.is_set():
                t0 = time.perf_counter()
                with store.lock:
                    pass
                lock_wait.append((time.perf_counter() - t0) * 1000)
                t1 = time.perf_counter()
                time.sleep(0.005)
                lag.append(max(0.0, (time.perf_counter() - t1) * 1000 - 5))
                time.sleep(0.045)

        threading.Thread(target=lock_probe, daemon=True).start()
        size = (tmp / "state.json").stat().st_size
        print(f"bench: code from {tree}, copy of {src} ({size / 1e6:.1f} MB, {len(store.state['threads'])} threads, "
              f"{len(store.state['messages'])} messages), {len(runs)} simulated runs, port {args.port}")
        got = tmp / "probe.json"                    # the probe runs in a process of its own, as a browser does
        subprocess.run([sys.executable, "-I", str(pathlib.Path(__file__).resolve()), "probe", "--url",
                        f"http://127.0.0.1:{args.port}/", "--state", str(tmp / "state.json"), "--seconds",
                        str(args.seconds), "--json", str(got)], env={**os.environ, "BOARD_PROBE_COOKIE": cookie}, check=False)
        out = json.loads(got.read_text(encoding="utf-8")) if got.exists() else {}
        stop.set()
        print(line("favicon every 0.2 s", out.get("favicon") or []))
        print(line("reload every 3 s", out.get("reload") or []) + f", whole state {out.get('state_bytes', 0) / 1e6:.2f} MB")
        for k, v in (out.get("clicks") or {}).items():
            print(line(k, v))
        print(f"saves seen: {out.get('saves')}, failed requests: {out.get('errors')}")
        if out.get("slow"):
            print("slow requests:", ", ".join(out["slow"][:30]) + (" ..." if len(out["slow"]) > 30 else ""))
        print(line("lock wait (every 50 ms)", lock_wait))
        print(line("5 ms sleep woke late by", lag))
        for name, xs in sorted(spent.items()):
            print(line(name, list(xs)) + f", total {sum(xs) / 1000:.1f} s")
        time.sleep(0.5)
        srv.shutdown()
        store.flush()
        import atexit
        atexit.unregister(store.flush)              # the copy is removed below: nothing to write at exit
        print(f"state.json at the end: {(tmp / 'state.json').stat().st_size / 1e6:.1f} MB"
              + "".join(f", {p.name} {p.stat().st_size / 1e6:.1f} MB" for p in sorted(tmp.glob("*.json*"))
                        if p.name != "state.json" and p.is_file()))
        if args.json:
            pathlib.Path(args.json).write_text(json.dumps({**out, "lock": lock_wait, "lag": lag, "spent": spent}),
                                               encoding="utf-8")
        return 0
    finally:
        time.sleep(0.5)
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("bench")
    b.add_argument("--state", default=str(HERE / "data" / "state.json"))
    b.add_argument("--seconds", type=float, default=45)
    b.add_argument("--runs", type=int, default=20)
    b.add_argument("--port", type=int, default=7851)
    b.add_argument("--with-log", action="store_true", help="copy the decisions log too")
    b.add_argument("--tree", default="", help="the board's code from this folder (default: this one)")
    b.add_argument("--plain", action="store_true", help="no timing of the save's steps, only the probe")
    b.add_argument("--switch", type=float, default=0.0, help="the interpreter's thread switch interval in s (default: as is)")
    b.add_argument("--json", default="", help="write the raw numbers here")
    p = sub.add_parser("probe")
    p.add_argument("--url", required=True)
    p.add_argument("--state", required=True)
    p.add_argument("--seconds", type=float, default=45)
    p.add_argument("--cookie", default=os.environ.get("BOARD_PROBE_COOKIE", ""), help="the board's cookie (name=value)")
    p.add_argument("--json", default="", help="write the raw numbers here")
    args = ap.parse_args()
    if args.cmd == "bench":
        return bench(args)
    from urllib.parse import urlparse
    u = urlparse(args.url)
    out = probe(u.hostname or "127.0.0.1", u.port or 80, pathlib.Path(args.state), args.seconds, args.cookie)
    if args.json:
        pathlib.Path(args.json).write_text(json.dumps(out), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
