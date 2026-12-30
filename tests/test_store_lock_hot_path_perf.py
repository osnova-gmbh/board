"""Scale, latency, and correctness regression tests for Board's store.lock hot paths.

Covers the 1,000+ thread / 8,000+ message / 5,000+ permission bottlenecks:
- O(T*P) permission scans inside status.board_tab() / payload.page_state()
- Full-board SSE rebuilds during live streaming (save_soon(tid) -> publish_threads)
- Recursive _same() overhead in store._snapshot() (preserving JSON bool/int/float exactness)
- Repeated SqliteBoardStore.__init__() schema checks
- Lock-free / cached GET /api/health (never blocks on store.lock)
- O(T*M) / O(T*P) scans in runs.stranded(), followups.watch(), orch.board_view(),
  orch.orch_recheck(), cycle.transition(), decisions.waiting_threads(), decisions.auto_accept_due()
- Concurrent 15-thread live streaming alongside GET /api/health and POST /api/threads/new
"""
from __future__ import annotations

import atexit
import calendar
import copy
import http.client
import json
import os
import pathlib
import shutil
import statistics
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from typing import Any
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-hotpath-perf-"))
atexit.register(shutil.rmtree, TMP, True)
os.environ["BOARD_DATA"] = str(TMP / "data")
os.environ["BOARD_CANARY"] = "0"
os.environ["BOARD_CLEANUP"] = "0"
os.environ["BOARD_SELF_UPDATE"] = "0"
os.environ["BOARD_NO_BROWSER"] = "1"
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import config, cycle, decisions, followups, orch, payload, runs, selfupdate, status, store, web

assert config.DATA == TMP / "data", "tests must never touch the real data folder"


def _build_large_state(n_threads: int = 1050, n_messages: int = 8000, n_perms: int = 5200) -> tuple[dict, list[str]]:
    """Build a realistic 1,050-thread / 8,000-message / 5,200-permission Board state."""
    now_iso = store.now()
    old_iso = "2026-12-01T10:00:00Z"
    threads: dict = {
        "ORCH": {
            "id": "ORCH",
            "title": "orchestrator",
            "status": "need",
            "driver": "board",
            "run": "idle",
            "needs": "Check T905 and T906",
            "options": [{"label": "check T905", "text": "Check T905", "rec": True}],
            "updated": now_iso,
            "created": old_iso,
        }
    }
    active_tids: list[str] = []
    for i in range(1, n_threads + 1):
        tid = f"T{i:04d}"
        is_done = i <= n_threads - 140
        is_running = i > n_threads - 15
        threads[tid] = {
            "id": tid,
            "title": f"Thread {i}",
            "goal": f"Goal for {tid}",
            "status": "done" if is_done else ("working" if is_running else "need"),
            "driver": "board",
            "run": "running" if is_running else "idle",
            "needs": "" if is_done or is_running else "Waiting on next step",
            "options": [{"label": "continue", "text": "Continue", "rec": True}],
            "updated": now_iso if is_running else old_iso,
            "created": old_iso,
            "cwd": str(TMP),
            "engine": "codex",
            "lastDecision": {"kind": "ask-user", "at": old_iso} if (not is_done and not is_running and i % 3 == 0) else {},
        }
        if is_running:
            active_tids.append(tid)

    messages: list[dict] = []
    tids = [f"T{i:04d}" for i in range(1, n_threads + 1)]
    for i in range(n_messages):
        tid = tids[i % len(tids)]
        messages.append({
            "id": f"m{i:05d}",
            "thread": tid,
            "text": f"request {i}",
            "answer": f"DONE: finished step {i}\nLEFT: none",
            "at": old_iso,
            "answeredAt": old_iso,
            "state": "answered",
            "principal": "user",
            "summary": f"summary {i}",
        })
    for idx, tid in enumerate(active_tids):
        messages.append({
            "id": f"run-{idx:02d}",
            "thread": tid,
            "text": f"stream work {tid}",
            "at": now_iso,
            "state": "running",
            "principal": "user",
            "live": "starting...",
        })

    permissions: list[dict] = []
    for i in range(n_perms):
        tid = tids[i % len(tids)]
        permissions.append({
            "id": f"p{i:05d}",
            "thread": tid,
            "tool": "Bash",
            "state": "allowed",
            "auto": (i % 4 == 0),
            "at": old_iso,
            "by": "policy",
        })

    state = {
        "threads": threads,
        "messages": messages,
        "permissions": permissions,
        "alwaysAllowed": {},
        "batches": {},
    }
    return state, active_tids


class HotPathCorrectnessTests(unittest.TestCase):
    def test_board_tab_waiting_cards_matches_permissions_scan(self) -> None:
        now_s = time.time()
        perms = [
            {"id": "p1", "thread": "T1", "state": "waiting"},
            {"id": "p2", "thread": "T2", "state": "allowed"},
            {"id": "p3", "thread": "T3", "state": "waiting"},
        ]
        cards = {str(p["thread"]) for p in perms if p.get("state") == "waiting"}
        cases: list[tuple[dict[str, Any], list[dict[str, Any]]]] = [
            ({"id": "T1", "status": "done"}, []),
            ({"id": "T2", "status": "done"}, []),
            ({"id": "T3", "status": "need", "snoozeUntil": "2099-01-01T00:00:00Z"}, []),
            ({"id": "T4", "status": "need", "waitFor": {"text": "PR #1"}}, []),
            ({"id": "T5", "status": "working", "run": "running"}, [{"thread": "T5", "state": "running"}]),
        ]
        for t, msgs in cases:
            expected = status.board_tab(t, msgs, perms, now_s)
            actual = status.board_tab(t, msgs, [], now_s, waiting_cards=cards)
            self.assertEqual(actual, expected, f"mismatch for {t}")

    def test_store_ts_matches_strptime_exact(self) -> None:
        samples = [
            "2026-12-18T00:19:38Z",
            "2024-02-29T23:59:59Z",
            "1970-01-01T00:00:00Z",
            "2026-1-5T1:2:3Z",
            "",
            None,
            "not-a-timestamp",
            "2026-02-30T00:00:00Z",
        ]
        for s in samples:
            try:
                expected = calendar.timegm(time.strptime(s or "", "%Y-%m-%dT%H:%M:%SZ"))
            except (TypeError, ValueError):
                expected = 0
            self.assertEqual(store.ts(s), expected, f"ts mismatch for {s!r}")

    def test_snapshot_spec_distinguishes_bool_int_float_and_nested_mutations(self) -> None:
        base: dict[str, Any] = {
            "threads": {
                "T1": {"id": "T1", "status": "need", "complete": True, "count": 1, "nested": {"flag": False, "items": [1, True]}},
                "T2": {"id": "T2", "status": "done", "title": "unchanged"},
            },
            "messages": [
                {"id": "m1", "thread": "T1", "state": "running", "principal": "user", "auto": True, "score": 1},
                {"id": "m2", "thread": "T2", "state": "answered", "principal": "user", "text": "ok"},
            ],
            "permissions": [
                {"id": "p1", "thread": "T1", "state": "allowed", "auto": True},
            ],
        }
        snap1 = store._snapshot(base, {})
        snap2 = store._snapshot(base, snap1)
        # Unchanged rows share object identity
        self.assertIs(snap2["threads"]["T1"], snap1["threads"]["T1"])
        self.assertIs(snap2["threads"]["T2"], snap1["threads"]["T2"])
        self.assertIs(snap2["messages"], snap1["messages"])
        self.assertIs(snap2["permissions"], snap1["permissions"])

        # JSON distinguishes True vs 1, False vs 0, and 1 vs 1.0 (even inside nested containers)
        mutated = copy.deepcopy(base)
        mutated["threads"]["T1"]["nested"]["items"][1] = 1
        mutated["messages"][0]["auto"] = 1
        mutated["permissions"][0]["auto"] = 1
        snap3 = store._snapshot(mutated, snap2)
        self.assertIsNot(snap3["threads"]["T1"], snap2["threads"]["T1"])
        self.assertIs(snap3["threads"]["T2"], snap2["threads"]["T2"])
        self.assertEqual(snap3["messages"].dirty, [0])
        self.assertEqual(snap3["permissions"].dirty, [0])
        self.assertIs(snap3["messages"][1], snap2["messages"][1])

        # Float vs int distinction (1 -> 1.0)
        mutated2 = copy.deepcopy(base)
        mutated2["messages"][0]["score"] = 1.0
        snap4 = store._snapshot(mutated2, snap2)
        self.assertEqual(snap4["messages"].dirty, [0])

    def test_publish_threads_live_only_contract_and_stats_version(self) -> None:
        feed = payload.Feed(lazy=True)
        st: dict[str, Any] = {
            "threads": {
                "ORCH": {"id": "ORCH", "status": "need", "driver": "board"},
                "T1": {"id": "T1", "status": "working", "run": "running", "driver": "board"},
                "T2": {"id": "T2", "status": "done", "driver": "board"},
            },
            "messages": [
                {"id": "m1", "thread": "T1", "state": "running", "text": "go", "live": "line 1", "at": "2026-12-18T00:00:00Z"},
                {"id": "m2", "thread": "T2", "state": "answered", "text": "old", "answer": "done", "at": "2026-12-18T00:00:00Z"},
            ],
            "permissions": [],
            "alwaysAllowed": {},
            "batches": {},
        }
        q = feed.subscribe(st)
        _ = q.get_nowait()  # initial full snapshot
        seq_before = feed.seq
        stats_before = feed.stats_version

        st["messages"][0]["live"] = "line 1\nline 2"
        feed.publish_threads(st, ("T1",), live_only=True)
        self.assertEqual(feed.seq, seq_before + 1)
        self.assertEqual(feed.stats_version, stats_before, "live_only publish must not invalidate stats_version")
        delta = json.loads(q.get_nowait())
        self.assertEqual(delta["seq"], seq_before + 1)
        self.assertEqual([m["id"] for m in delta["messages"]["set"]], ["m1"])
        self.assertEqual(delta["messages"]["set"][0]["live"], "line 1\nline 2")
        feed.unsubscribe(q)

    def test_health_info_does_not_block_on_store_lock(self) -> None:
        # Warm cache once so git status doesn't dominate timing
        _ = selfupdate.health_info(max_age=5.0)
        locked = threading.Event()
        release = threading.Event()

        def hold_lock() -> None:
            with store.lock:
                locked.set()
                release.wait(90.0)

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()
        self.assertTrue(locked.wait(2.0))
        try:
            # Deterministic, not a stopwatch: health_info must finish while the holder still owns store.lock.
            # If it waited on the lock it could only return after `release`, which is set only after this join.
            outcome: dict[str, Any] = {}

            def probe() -> None:
                outcome["info"] = selfupdate.health_info(max_age=5.0)

            prober = threading.Thread(target=probe, daemon=True)
            prober.start()
            prober.join(timeout=60.0)  # a call blocked on the lock would wait out the whole 90 s hold
            self.assertFalse(prober.is_alive(), "health_info blocked while store.lock was held")
            self.assertFalse(release.is_set())
            self.assertTrue(outcome["info"]["ok"])
        finally:
            release.set()
            holder.join(timeout=2.0)

    def test_board_store_cache_reuses_instance_and_handles_recreate(self) -> None:
        old_sf = config.STATE_FILE
        sub = TMP / "cache-recreate"
        sub.mkdir(exist_ok=True)
        config.STATE_FILE = sub / "state.json"
        db_path = sub / "board.db"
        try:
            repo1 = store.board_store()
            repo1.write_state({"threads": {"T1": {"id": "T1"}}, "messages": [], "permissions": []})
            repo2 = store.board_store()
            self.assertIs(repo1, repo2)
            self.assertIsNotNone(repo2.read_state())
            # Remove and recreate fresh DB at the same path
            for suffix in ("", "-wal", "-shm"):
                p = pathlib.Path(str(db_path) + suffix)
                p.unlink(missing_ok=True)
            repo3 = store.board_store()
            self.assertIsNot(repo1, repo3)
            self.assertIsNone(repo3.read_state())
            repo3.write_state({"threads": {"T2": {"id": "T2"}}, "messages": [], "permissions": []})
            loaded = repo3.read_state()
            assert loaded is not None
            self.assertIn("T2", loaded["threads"])
        finally:
            config.STATE_FILE = old_sf

    @unittest.skipIf(os.name == "nt", "POSIX inode reuse; Windows keys the cache on the file's creation time")
    def test_board_store_cache_misses_when_database_is_replaced_in_place(self) -> None:
        # A deleted board.db replaced by another file before the next call: Linux readily hands the freed
        # inode number to the new file, and st_ctime can't key the cache on POSIX (every write changes it).
        # The new file has no board schema, so a stale cached store (which skipped its setup) can't write.
        import sqlite3
        old_sf = config.STATE_FILE
        sub = TMP / "cache-replace-in-place"
        sub.mkdir(exist_ok=True)
        config.STATE_FILE = sub / "state.json"
        db_path = sub / "board.db"
        fds = pathlib.Path("/proc/self/fd")
        try:
            repo = store.board_store()
            repo.write_state({"threads": {"T1": {"id": "T1"}}, "messages": [], "permissions": []})
            self.assertIs(store.board_store(), repo)
            open_before = len(list(fds.iterdir())) if fds.is_dir() else 0
            for round_no in range(20):
                with self.subTest(round=round_no):
                    old_ino = db_path.stat().st_ino
                    for suffix in ("", "-wal", "-shm"):
                        pathlib.Path(str(db_path) + suffix).unlink(missing_ok=True)
                    con = sqlite3.connect(db_path)
                    try:
                        con.execute("CREATE TABLE unrelated (x)")
                        con.execute("INSERT INTO unrelated VALUES (1)")
                        con.commit()
                    finally:
                        con.close()
                    self.assertNotEqual(db_path.stat().st_ino, old_ino, "the cached file's inode was reused")
                    fresh = store.board_store()
                    self.assertIsNot(fresh, repo)
                    tid = f"T{round_no + 2}"
                    fresh.write_state({"threads": {tid: {"id": tid}}, "messages": [], "permissions": []})
                    loaded = fresh.read_state()
                    assert loaded is not None
                    self.assertEqual(list(loaded["threads"]), [tid])
                    self.assertIs(store.board_store(), fresh)
                    repo = fresh
            if fds.is_dir():  # one pin per cached database: replaced files are released, not leaked
                self.assertLessEqual(len(list(fds.iterdir())), open_before + 1)
        finally:
            config.STATE_FILE = old_sf


def _cpu_slowdown() -> float:
    """How much slower than an unloaded dev machine this one is right now (never below 1x), from a fixed pure-Python
    workload. The in-process microbenchmark bounds below scale with it, so a shared or busy runner does not fail a
    check whose job is to catch work that grows with threads x messages."""
    best = float("inf")
    for _ in range(9):
        t0 = time.perf_counter()
        sum(i * i for i in range(300_000))
        best = min(best, (time.perf_counter() - t0) * 1000)
    return max(1.0, best / CPU_IDLE_WORKLOAD_MS)


# Typical /api/health latency on an idle machine with the 15 streaming threads running (measured ~100 ms).
HEALTH_IDLE_MEDIAN_MS = 100.0
# Best-of-9 time of the _cpu_slowdown workload on an unloaded developer machine.
CPU_IDLE_WORKLOAD_MS = 15.0


class HotPathScaleLatencyTests(unittest.TestCase):
    SCENARIO_ATTEMPTS = 3

    def test_scale_1050_threads_hot_path_and_concurrent_http_latency(self) -> None:
        # Every bound below is wall-clock time on a possibly shared machine. A real regression (work or lock hold
        # that grows with threads x messages) misses its bound on every attempt; a scheduler hiccup does not, so
        # the scenario passes when any of a few fresh attempts meets all of its bounds.
        failures: list[BaseException] = []
        for _ in range(self.SCENARIO_ATTEMPTS):
            try:
                self._scale_scenario()
                return
            except (AssertionError, TimeoutError) as exc:  # a request starved past its socket timeout is the same noise
                failures.append(exc)
        raise AssertionError("; ".join(f"attempt {i + 1}: {exc}" for i, exc in enumerate(failures)))

    def _scale_scenario(self) -> None:
        old_state = store.state
        old_bg = store.background
        old_committed = store._committed
        old_database = store._database
        old_feed = payload.feed
        old_listeners = store.listeners

        scale_state, active_tids = _build_large_state(n_threads=1050, n_messages=8000, n_perms=5200)
        active_msgs = {m["thread"]: m for m in scale_state["messages"] if m.get("state") == "running"}
        new_feed = payload.Feed(lazy=True)
        srv: ThreadingHTTPServer | None = None
        stop_stream = threading.Event()
        streamers: list[threading.Thread] = []

        try:
            with store.lock:
                store.state = scale_state
                store._committed = {}
                store._database = None
                payload.feed = new_feed
                store.listeners = new_feed.listeners
                store.background = False

            # Initial commit & SSE subscriber
            store.flush(cache=False)
            with store.lock:
                sub_q = new_feed.subscribe(store.state)
                _ = sub_q.get_nowait()

            slow = _cpu_slowdown()

            # 1. Measure live-only save_and_push latency (simulating save_soon(tid) ticks)
            store.background = True
            live_times_ms: list[float] = []
            for i in range(25):
                tid = active_tids[i % len(active_tids)]
                with store.lock:
                    active_msgs[tid]["live"] = f"chunk {i} " + ("x" * 200)
                t0 = time.perf_counter()
                tok1 = store._live_only.set(True)
                tok2 = store._live_tids.set(frozenset((tid,)))
                try:
                    store.save_and_push()
                finally:
                    store._live_tids.reset(tok2)
                    store._live_only.reset(tok1)
                live_times_ms.append((time.perf_counter() - t0) * 1000)
                while not sub_q.empty():
                    sub_q.get_nowait()
            live_times_ms.sort()
            p95_live = live_times_ms[int(len(live_times_ms) * 0.95)]
            slow = max(slow, _cpu_slowdown())
            self.assertLess(p95_live, 20.0 * slow, f"live save_and_push p95 too slow: {p95_live:.2f}ms (x{slow:.1f} slowdown, all={live_times_ms})")

            # 2. Measure watcher/helper functions on 1,050 threads / 8,000 messages / 5,200 perms
            with store.lock:
                t0 = time.perf_counter()
                _ = payload.page_state(store.state, lazy=True)
                page_ms = (time.perf_counter() - t0) * 1000

                t0 = time.perf_counter()
                cycle.transition(store.state)
                cycle_ms = (time.perf_counter() - t0) * 1000

                t0 = time.perf_counter()
                _ = runs.stranded()
                stranded_ms = (time.perf_counter() - t0) * 1000

                t0 = time.perf_counter()
                _ = decisions.waiting_threads()
                waiting_ms = (time.perf_counter() - t0) * 1000

            t0 = time.perf_counter()
            _ = followups.watch()
            followups_ms = (time.perf_counter() - t0) * 1000

            t0 = time.perf_counter()
            _ = orch.board_view()
            board_view_ms = (time.perf_counter() - t0) * 1000

            t0 = time.perf_counter()
            orch.orch_recheck()
            recheck_ms = (time.perf_counter() - t0) * 1000

            slow = max(slow, _cpu_slowdown())
            self.assertLess(page_ms, 100.0 * slow, f"page_state(lazy=True) too slow: {page_ms:.1f}ms")
            self.assertLess(cycle_ms, 50.0 * slow, f"cycle.transition() too slow: {cycle_ms:.1f}ms")
            self.assertLess(stranded_ms, 50.0 * slow, f"runs.stranded() too slow: {stranded_ms:.1f}ms")
            self.assertLess(waiting_ms, 50.0 * slow, f"decisions.waiting_threads() too slow: {waiting_ms:.1f}ms")
            self.assertLess(followups_ms, 80.0 * slow, f"followups.watch() too slow: {followups_ms:.1f}ms")
            self.assertLess(board_view_ms, 80.0 * slow, f"orch.board_view() too slow: {board_view_ms:.1f}ms")
            self.assertLess(recheck_ms, 20.0 * slow, f"orch.orch_recheck() too slow: {recheck_ms:.1f}ms")

            # 3. Concurrent HTTP latency under 15 active streaming threads + background writer
            store.start_writer()
            srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

            def stream_worker(tid: str) -> None:
                n = 0
                while not stop_stream.is_set():
                    n += 1
                    with store.lock:
                        active_msgs[tid]["live"] = f"{tid} live tick {n}"
                    store.save_soon(tid)
                    stop_stream.wait(0.05)

            for tid in active_tids:
                th = threading.Thread(target=stream_worker, args=(tid,), daemon=True)
                th.start()
                streamers.append(th)

            # Drain subscriber queue in background so it never fills up
            def drain_sub() -> None:
                while not stop_stream.is_set():
                    while not sub_q.empty():
                        try:
                            sub_q.get_nowait()
                        except Exception:
                            break
                    stop_stream.wait(0.05)

            drainer = threading.Thread(target=drain_sub, daemon=True)
            drainer.start()

            old_hosts = set(web.HOSTS)
            old_origins = set(web.ORIGINS)
            web.HOSTS.add(f"127.0.0.1:{port}")
            web.ORIGINS.add(f"http://127.0.0.1:{port}")
            try:
                # Warm health git cache once, then measure 8 concurrent-load /api/health calls
                def http_req(method: str, path: str, body: dict | None = None, *, authed: bool = False) -> tuple[int, dict, float]:
                    t0 = time.perf_counter()
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        headers = {"Host": f"127.0.0.1:{port}"}
                        raw = b""
                        if authed:
                            headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
                            headers["Origin"] = f"http://127.0.0.1:{port}"
                        if body is not None:
                            raw = json.dumps(body).encode("utf-8")
                            headers["Content-Type"] = "application/json"
                        conn.request(method, path, body=raw if body is not None else None, headers=headers)
                        resp = conn.getresponse()
                        data = json.loads(resp.read().decode("utf-8"))
                        return resp.status, data, (time.perf_counter() - t0) * 1000
                    finally:
                        conn.close()

                # Warm health
                st_code, _, _ = http_req("GET", "/api/health")
                self.assertEqual(st_code, 200)

                health_ms: list[float] = []
                for _ in range(8):
                    st_code, data, dt = http_req("GET", "/api/health")
                    self.assertEqual(st_code, 200)
                    self.assertTrue(data["ok"])
                    health_ms.append(dt)
                self.assertLess(max(health_ms), 500.0, f"GET /api/health stalled under load: {health_ms}")

                # Measure POST /api/threads/new under active 15-thread live streaming
                new_thread_ms: list[float] = []
                with mock.patch.object(runs, "start_run"), \
                        mock.patch.object(web.cloud, "place", return_value=(False, "local test")), \
                        mock.patch.object(web.agents, "pick_engine", return_value=("codex", "", "")):
                    # The first creation pays one-time costs (imports, lazy caches): warm it like /api/health above.
                    for idx in range(-1, 5):
                        st_code, data, dt = http_req(
                            "POST",
                            "/api/threads/new",
                            {
                                "title": f"perf probe {idx}",
                                "cwd": str(TMP),
                                "first_message": f"hello perf {idx}",
                                "size": "small",
                                "engine": "codex",
                                "cloud": False,
                            },
                            authed=True,
                        )
                        self.assertEqual(st_code, 200, f"POST /api/threads/new failed: {data}")
                        self.assertTrue(data.get("ok"))
                        if idx >= 0:
                            new_thread_ms.append(dt)
                # /api/health never takes store.lock, so its median measured at the same moment is the machine's
                # current slowness. A shared runner that is 2x busier makes both endpoints 2x slower; a store.lock
                # stall slows only the POST. Budgets therefore scale with that slowdown (never below 1x).
                # The machine's load changes while the POSTs run (a neighbouring test process starts up), so it is read
                # again right after them and the slower of the two counts.
                health_after: list[float] = []
                for _ in range(5):
                    st_code, _, dt = http_req("GET", "/api/health")
                    self.assertEqual(st_code, 200)
                    health_after.append(dt)
                slowdown = max(slow, statistics.median(health_ms) / HEALTH_IDLE_MEDIAN_MS,
                               statistics.median(health_after) / HEALTH_IDLE_MEDIAN_MS)
                # A store.lock stall caused by the 1,050-thread state delays every request while the streamers keep saving,
                # so the second-fastest of five must still be quick; on a shared Windows runner a neighbouring test process
                # can starve single requests for seconds (observed 20 ms next to 2,955 ms), which says nothing about the lock.
                second_fastest = sorted(new_thread_ms)[1]
                self.assertLess(second_fastest, 500.0 * slowdown,
                                f"POST /api/threads/new stalled under load (x{slowdown:.1f} slowdown): {new_thread_ms}")
            finally:
                web.HOSTS.clear()
                web.HOSTS.update(old_hosts)
                web.ORIGINS.clear()
                web.ORIGINS.update(old_origins)
        finally:
            stop_stream.set()
            for th in streamers:
                th.join(timeout=2.0)
            if srv is not None:
                srv.shutdown()
                srv.server_close()
            if store.background:
                store.stop_writer()
            with store.lock:
                new_feed.unsubscribe(sub_q) if "sub_q" in locals() else None
                store.state = old_state
                store._committed = old_committed
                store._database = old_database
                payload.feed = old_feed
                store.listeners = old_listeners
                store.background = old_bg


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
