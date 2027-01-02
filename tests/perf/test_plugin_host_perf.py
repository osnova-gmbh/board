"""Plugin host v2 performance and concurrency checks on real code paths (subprocess import, live HTTP, real SQLite store).

Budgets are deliberately generous (CI machines are noisy): they catch a regression to blocking or deadlocking
behaviour, not a few milliseconds. Measured numbers are printed and, when BOARD_PERF_REPORT is set, written there as JSON
so docs/perf/plugin-host-v2-perf-review.md can be refreshed from a run.
"""
from __future__ import annotations

import http.client
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from typing import Any

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-plugin-perf-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
os.environ["BOARD_SETTINGS"] = str(TMP / "board-settings.json")
os.environ["BOARD_DOTENV"] = "0"
(TMP / "data").mkdir(parents=True, exist_ok=True)
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from board import config, events, plugins, store, web

RESULTS: dict[str, Any] = {}


def pct(samples: list[float], q: float) -> float:
    ordered = sorted(samples)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def summary(samples: list[float]) -> dict[str, float]:
    return {"n": len(samples), "p50_ms": round(pct(samples, .50) * 1000, 3), "p95_ms": round(pct(samples, .95) * 1000, 3),
            "p99_ms": round(pct(samples, .99) * 1000, 3), "max_ms": round(max(samples) * 1000, 3)}


class Probe(plugins.BasePlugin):
    """A plugin whose start/stop/tick take ``delay`` seconds, like a plugin doing file or network I/O."""

    def __init__(self, pid: str, delay: float = 0.0) -> None:
        self.manifest = plugins.PluginManifest(id=pid, name=pid, version="1.0.0", description="perf probe")
        self.delay = delay
        self.starts = self.stops = self.ticks = 0
        self.active_ticks = self.max_active_ticks = 0
        self._guard = threading.Lock()

    def start(self, ctx: plugins.PluginContext) -> None:
        time.sleep(self.delay)
        self.starts += 1

    def stop(self, ctx: plugins.PluginContext) -> None:
        time.sleep(self.delay)
        self.stops += 1

    def tick(self, ctx: plugins.PluginContext, now: float) -> dict[str, Any]:
        with self._guard:
            self.active_ticks += 1
            self.max_active_ticks = max(self.max_active_ticks, self.active_ticks)
        time.sleep(self.delay)
        with self._guard:
            self.active_ticks -= 1
            self.ticks += 1
        return {"ok": True}

    def handle_action(self, ctx: plugins.PluginContext, action: str, params: Any) -> dict[str, Any]:
        return {"echo": action}


class ColdStartTests(unittest.TestCase):
    def _run(self, code: str) -> dict[str, Any]:
        env = {**os.environ, "BOARD_DATA": str(TMP / "cold-data"), "BOARD_DOTENV": "0", "PYTHONDONTWRITEBYTECODE": "1"}
        out = subprocess.run([sys.executable, "-I", "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout.strip().splitlines()[-1])

    def test_importing_plugin_host_does_not_load_plugins_or_start_threads(self) -> None:
        code = (
            "import sys, time, json, threading\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "base = threading.active_count()\n"
            "t0 = time.perf_counter(); import board.plugins as p; dt = time.perf_counter() - t0\n"
            "print(json.dumps({'import_s': dt, 'builtins_loaded': 'board.plugins_builtin.storage_manager' in sys.modules"
            " or 'board.plugins_builtin.morning_report' in sys.modules, 'registered': p.REGISTRY.list_ids(),"
            " 'threads_started': threading.active_count() - base}))\n"
        )
        cold = self._run(code)
        RESULTS["cold_import_board_plugins"] = cold
        self.assertFalse(cold["builtins_loaded"], "built-in plugin modules must load lazily, not at import")
        self.assertEqual(cold["registered"], [], "registration is deferred until first use")
        self.assertEqual(cold["threads_started"], 0, "importing the host must not start background work")
        self.assertLess(cold["import_s"], 10.0)

    def test_first_use_registers_builtins_and_second_use_is_cheap(self) -> None:
        code = (
            "import sys, time, json\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "import board.plugins as p\n"
            "t0 = time.perf_counter(); ids = p.ensure_builtins_registered(); first = time.perf_counter() - t0\n"
            "t0 = time.perf_counter()\n"
            "for _ in range(1000): p.ensure_builtins_registered()\n"
            "again = (time.perf_counter() - t0) / 1000\n"
            "print(json.dumps({'first_s': first, 'again_s': again, 'ids': ids, 'running': [i for i in ids if p.REGISTRY._records[i].running]}))\n"
        )
        warm = self._run(code)
        RESULTS["lazy_first_use"] = warm
        self.assertIn("storage-manager", warm["ids"])
        self.assertEqual(warm["running"], [], "registration starts nothing")
        self.assertLess(warm["again_s"], 0.001, "repeat calls must be a flag check, not a rescan")


class HostFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="board-plugin-perf-http-"))
        (self.work / "data").mkdir()
        self.settings_file = self.work / "board-settings.json"
        self.settings_file.write_text(json.dumps({"agents": "claude", "plugins": {}}), encoding="utf-8")
        self._old = (config.SETTINGS_FILE, config.DATA, plugins.REGISTRY, plugins._builtins_loaded)
        config.SETTINGS_FILE, config.DATA = self.settings_file, self.work / "data"
        plugins.REGISTRY = plugins.PluginRegistry(data_root=config.DATA)
        plugins._builtins_loaded = True
        self.addCleanup(self._restore)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_port
        self._hosts = (web.HOSTS, web.ORIGINS)
        web.HOSTS, web.ORIGINS = {f"127.0.0.1:{self.port}"}, {f"http://127.0.0.1:{self.port}"}
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_srv)

    def _stop_srv(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=5)
        web.HOSTS, web.ORIGINS = self._hosts

    def _restore(self) -> None:
        plugins.REGISTRY.stop_all()
        config.SETTINGS_FILE, config.DATA, plugins.REGISTRY, plugins._builtins_loaded = self._old

    def req(self, method: str, path: str, body: dict[str, Any] | None = None, timeout: float = 30) -> tuple[int, Any]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        headers = {"Host": f"127.0.0.1:{self.port}", "Cookie": f"{web.COOKIE}={config.SESSION}",
                   "Origin": f"http://127.0.0.1:{self.port}"}
        raw = None
        if body is not None:
            raw = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode() or "null")
        finally:
            conn.close()


class NonBlockingLifecycleTests(HostFixture):
    def test_slow_plugin_start_does_not_stall_reads_or_other_plugins(self) -> None:
        slow, fast = Probe("slow-io", delay=0.6), Probe("fast-io")
        plugins.REGISTRY.register(slow)
        plugins.REGISTRY.register(fast)
        toggler = threading.Thread(target=lambda: self.req("POST", "/api/plugins/toggle", {"id": "slow-io", "enabled": True}))
        toggler.start()
        time.sleep(0.1)                                   # the slow start() is now running
        lat_read, lat_toggle_other = [], []
        deadline = time.monotonic() + 0.4
        while time.monotonic() < deadline:
            t0 = time.perf_counter()
            status, _ = self.req("GET", "/api/plugins?id=fast-io")
            lat_read.append(time.perf_counter() - t0)
            self.assertEqual(status, 200)
        t0 = time.perf_counter()
        status, _ = self.req("POST", "/api/plugins/toggle", {"id": "fast-io", "enabled": True})
        lat_toggle_other.append(time.perf_counter() - t0)
        self.assertEqual(status, 200)
        toggler.join(timeout=10)
        self.assertFalse(toggler.is_alive())
        RESULTS["reads_during_slow_start"] = summary(lat_read)
        RESULTS["toggle_other_during_slow_start_ms"] = round(lat_toggle_other[0] * 1000, 3)
        self.assertLess(max(lat_read), 0.3, "a slow plugin start() must not block GET /api/plugins for other plugins")
        self.assertLess(lat_toggle_other[0], 0.3, "toggling another plugin must not wait for a slow start()")
        self.assertEqual((slow.starts, fast.starts), (1, 1))

    def test_slow_tick_does_not_block_registry_reads_and_ticks_never_overlap(self) -> None:
        probe = Probe("slow-tick", delay=0.3)
        plugins.REGISTRY.register(probe)
        plugins.REGISTRY.set_enabled("slow-tick", True)
        workers = [threading.Thread(target=plugins.REGISTRY.tick_due, kwargs={"force": True}) for _ in range(4)]
        for w in workers:
            w.start()
        time.sleep(0.05)
        t0 = time.perf_counter()
        view = plugins.REGISTRY.view(plugin_id="slow-tick")
        read_s = time.perf_counter() - t0
        for w in workers:
            w.join(timeout=10)
        RESULTS["registry_view_during_slow_tick_ms"] = round(read_s * 1000, 3)
        self.assertLess(read_s, 0.2)
        self.assertTrue(view["plugin"]["running"])
        self.assertEqual(probe.max_active_ticks, 1, "a plugin's tick() must never run concurrently with itself")
        self.assertGreaterEqual(probe.ticks, 1)

    def test_toggle_storm_on_one_plugin_ends_consistent_with_settings(self) -> None:
        probe = Probe("flappy")
        plugins.REGISTRY.register(probe)
        errors: list[BaseException] = []

        def flip(n: int) -> None:
            try:
                for i in range(25):
                    plugins.REGISTRY.set_enabled("flappy", (n + i) % 2 == 0)
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=flip, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        self.assertFalse([t for t in threads if t.is_alive()], "toggle storm deadlocked")
        self.assertEqual(errors, [])
        persisted = json.loads(self.settings_file.read_text())["plugins"]["flappy"]["enabled"]
        running = plugins.REGISTRY.describe_one("flappy")["running"]
        self.assertEqual(persisted, running, "the running state must match the last persisted toggle")
        self.assertEqual(probe.starts - probe.stops, 1 if running else 0, "start/stop calls must stay balanced")


class LifecycleRaceTests(HostFixture):
    def _enable_in_settings(self, plugin_id: str) -> None:
        self.settings_file.write_text(json.dumps({"agents": "claude", "plugins": {plugin_id: {"enabled": True}}}), encoding="utf-8")

    def test_plugin_unregistered_while_start_enabled_waits_is_never_started(self) -> None:
        probe = Probe("orphan-check")
        plugins.REGISTRY.register(probe)
        self._enable_in_settings("orphan-check")
        rec = plugins.REGISTRY._records["orphan-check"]
        started: list[list[str]] = []
        with rec.transition:                      # a transition of this plugin is in flight: the selected start must wait
            starter = threading.Thread(target=lambda: started.append(plugins.REGISTRY.start_enabled()))
            starter.start()
            time.sleep(0.3)                        # start_enabled has selected the record and is blocked on the lock
            remover = threading.Thread(target=plugins.REGISTRY.unregister, args=("orphan-check",))
            remover.start()
            time.sleep(0.3)
        starter.join(timeout=10)
        remover.join(timeout=10)
        self.assertFalse(starter.is_alive() or remover.is_alive(), "start_enabled/unregister deadlocked")
        self.assertEqual(started, [[]], "an unregistered plugin must not be reported as started")
        self.assertEqual(probe.starts, 0, "an unregistered plugin must never be started")
        self.assertEqual(plugins.REGISTRY.list_ids(), [])

    def test_plugin_disabled_while_tick_waits_is_not_started(self) -> None:
        probe = Probe("disabled-check")
        plugins.REGISTRY.register(probe)
        self._enable_in_settings("disabled-check")
        rec = plugins.REGISTRY._records["disabled-check"]
        result: list[dict[str, Any]] = []
        with rec.transition:
            ticker = threading.Thread(target=lambda: result.append(plugins.REGISTRY.tick_due(force=True)))
            ticker.start()
            time.sleep(0.3)
            self.settings_file.write_text(json.dumps({"agents": "claude", "plugins": {"disabled-check": {"enabled": False}}}), encoding="utf-8")
        ticker.join(timeout=10)
        self.assertFalse(ticker.is_alive())
        self.assertEqual((probe.starts, probe.ticks), (0, 0), "a plugin disabled while waiting must stay stopped")


class ConcurrentStressTests(HostFixture):
    def test_http_store_and_event_stress_has_no_deadlock_and_keeps_wal_consistent(self) -> None:
        for i in range(4):
            plugins.REGISTRY.register(Probe(f"stress-{i}", delay=0.002))
            plugins.REGISTRY.set_enabled(f"stress-{i}", True)
        store.flush()
        errors: list[str] = []
        lat: dict[str, list[float]] = {"http_view": [], "http_action": [], "event": [], "flush": []}
        lock = threading.Lock()
        emitted = [0]
        stop_at = time.monotonic() + 6

        def record(kind: str, dt: float) -> None:
            with lock:
                lat[kind].append(dt)

        def guarded(fn):
            def run() -> None:
                try:
                    fn()
                except BaseException as exc:
                    errors.append(f"{fn.__name__}: {type(exc).__name__}: {exc}")
            return run

        def http_view() -> None:
            while time.monotonic() < stop_at:
                t0 = time.perf_counter()
                st, _ = self.req("GET", "/api/plugins", timeout=20)
                record("http_view", time.perf_counter() - t0)
                assert st == 200, st

        def http_action() -> None:
            n = 0
            while time.monotonic() < stop_at:
                t0 = time.perf_counter()
                st, body = self.req("POST", "/api/plugins/action", {"id": f"stress-{n % 4}", "action": "ping"}, timeout=20)
                record("http_action", time.perf_counter() - t0)
                assert st == 200 and body["result"] == {"echo": "ping"}, (st, body)
                n += 1

        def emit() -> None:
            while time.monotonic() < stop_at:
                t0 = time.perf_counter()
                with store.lock:
                    store.state.setdefault("threads", {})
                ok = events.record_event("BOARD", "plugin:stress-0:tick", f"stress {emitted[0]}", level="soon")
                record("event", time.perf_counter() - t0)
                assert ok
                with lock:
                    emitted[0] += 1

        def ticker() -> None:
            while time.monotonic() < stop_at:
                plugins.REGISTRY.tick_due(force=True)

        def flusher() -> None:
            while time.monotonic() < stop_at:
                t0 = time.perf_counter()
                store.flush()
                record("flush", time.perf_counter() - t0)
                time.sleep(0.05)

        jobs = [guarded(http_view)] * 3 + [guarded(http_action)] * 3 + [guarded(emit)] * 2 + [guarded(ticker), guarded(flusher)]
        threads = [threading.Thread(target=j, daemon=True) for j in jobs]
        cpu0, wall0 = time.process_time(), time.perf_counter()
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        wall, cpu = time.perf_counter() - wall0, time.process_time() - cpu0
        hung = [t for t in threads if t.is_alive()]
        self.assertFalse(hung, f"{len(hung)} stress threads did not finish: deadlock")
        self.assertEqual(errors, [])

        store.flush()
        import sqlite3
        db = config.STATE_FILE.with_name("board.db")
        self.assertTrue(db.exists())
        con = sqlite3.connect(db)
        try:
            self.assertEqual(con.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            con.close()

        RESULTS["stress"] = {"wall_s": round(wall, 3), "cpu_s": round(cpu, 3), "cpu_over_wall": round(cpu / wall, 2),
                             "events_emitted": emitted[0], **{k: summary(v) for k, v in lat.items() if v}}
        self.assertGreater(len(lat["http_view"]), 20)
        self.assertGreater(len(lat["http_action"]), 20)
        self.assertLess(pct(lat["http_view"], .99), 2.0, "GET /api/plugins p99 under contention")
        self.assertLess(pct(lat["http_action"], .99), 2.0, "POST /api/plugins/action p99 under contention")


class GilContentionTests(HostFixture):
    def test_route_latency_under_increasing_pure_python_load(self) -> None:
        """Controlled GIL probe: the same request, with 0, 2 and 4 threads spinning pure Python beside the server."""
        plugins.REGISTRY.register(Probe("gil-probe"))
        for _ in range(10):
            self.req("GET", "/api/plugins?id=gil-probe")
        out: dict[str, Any] = {}
        for spinners in (0, 2, 4):
            stop = threading.Event()

            def spin(stop: threading.Event = stop) -> None:
                n = 0
                while not stop.is_set():
                    n += sum(range(200))

            workers = [threading.Thread(target=spin, daemon=True) for _ in range(spinners)]
            for w in workers:
                w.start()
            lat = []
            for _ in range(12):
                t0 = time.perf_counter()
                st, _ = self.req("GET", "/api/plugins?id=gil-probe")
                lat.append(time.perf_counter() - t0)
                self.assertEqual(st, 200)
            stop.set()
            for w in workers:
                w.join(timeout=5)
            out[str(spinners)] = summary(lat)
        RESULTS["route_latency_vs_spinner_threads"] = out
        self.assertLess(out["0"]["p99_ms"], 500, "an idle server answers a route lookup quickly")
        self.assertLess(out["0"]["p50_ms"], out["4"]["p50_ms"], "CPU-bound threads beside the server must show up as added latency")


class LatencyTests(HostFixture):
    def test_route_lookup_and_event_dispatch_percentiles(self) -> None:
        plugins.REGISTRY.register(Probe("lat-a"))
        plugins.REGISTRY.set_enabled("lat-a", True)
        for _ in range(20):                                # warm-up
            self.req("GET", "/api/plugins?id=lat-a")
        http_lat = []
        for _ in range(300):
            t0 = time.perf_counter()
            st, _ = self.req("GET", "/api/plugins?id=lat-a")
            http_lat.append(time.perf_counter() - t0)
            self.assertEqual(st, 200)
        get_lat, valid_lat = [], []
        for i in range(5000):
            t0 = time.perf_counter()
            plugins.REGISTRY.get("lat-a")
            get_lat.append(time.perf_counter() - t0)
            t0 = time.perf_counter()
            events.known_kind(f"plugin:lat-a:kind{i % 7}")
            valid_lat.append(time.perf_counter() - t0)
        dispatch_lat = []
        for i in range(300):
            t0 = time.perf_counter()
            events.record_event("BOARD", "plugin:lat-a:tick", f"latency {i}", level="soon")
            dispatch_lat.append(time.perf_counter() - t0)
        RESULTS["latency"] = {"http_route_get_plugin": summary(http_lat), "registry_get": summary(get_lat),
                              "event_kind_validation": summary(valid_lat), "event_dispatch_record_event": summary(dispatch_lat)}
        self.assertLess(pct(http_lat, .99), 0.5)
        self.assertLess(pct(get_lat, .99), 0.005)
        self.assertLess(pct(dispatch_lat, .99), 0.5)


def tearDownModule() -> None:
    target = os.environ.get("BOARD_PERF_REPORT")
    if target:
        pathlib.Path(target).write_text(json.dumps(RESULTS, indent=2, sort_keys=True), encoding="utf-8")
    print("\nPERF " + json.dumps(RESULTS, sort_keys=True))


if __name__ == "__main__":
    unittest.main()
