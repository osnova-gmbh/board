"""Plugin Host v2 hardening: drop-in plugins discovered without importing them, async bus subscribers bounded and awaited,
CLI commands for board operations and for plugins without describe(), plugin routes that follow the plugin object
through replacement and removal, and plugin POST routes that accept a query string.

Run:  uv run pytest tests/test_plugin_host_hardening.py -q
"""
from __future__ import annotations

import asyncio
import http.client
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from typing import Any

HERE = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-plugin-hardening-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
os.environ.setdefault("BOARD_SETTINGS", str(TMP / "board-settings.json"))
os.environ.setdefault("BOARD_DOTENV", "0")
(TMP / "data").mkdir(parents=True, exist_ok=True)

# Keep the lazy package, its host and PluginManifest in the same board snapshot.
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, plugins, web
from board.plugins import host, routes
from board.plugins.event_bus import EventBus
from board.plugins.registry import LazyPlugin

TEMPLATE = HERE / "plugins" / "template"
SCRIPT = HERE / "scripts" / "board_cli.py"


def _install_template(data: pathlib.Path, plugin_id: str = "my-plugin") -> pathlib.Path:
    dest = data / "plugins" / plugin_id
    shutil.copytree(TEMPLATE, dest, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    return dest


def _cli(data: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "BOARD_DATA": str(data), "BOARD_SETTINGS": str(data / "board-settings.json"),
           "BOARD_DOTENV": "0"}
    return subprocess.run([sys.executable, "-I", str(SCRIPT), *args], cwd=str(HERE), env=env, capture_output=True,
                          text=True, timeout=180)


def _fresh(code: str, data: pathlib.Path) -> Any:
    env = {**os.environ, "BOARD_DATA": str(data), "BOARD_SETTINGS": str(data / "board-settings.json"),
           "BOARD_DOTENV": "0", "PYTHONPATH": str(HERE)}
    out = subprocess.run([sys.executable, "-c", code], cwd=str(HERE), env=env, capture_output=True, text=True,
                         timeout=120)
    if out.returncode:
        raise AssertionError(out.stderr[-3000:])
    return json.loads(out.stdout.strip().splitlines()[-1])


class DropInPluginsAreLazy(unittest.TestCase):
    def setUp(self) -> None:
        self.data = pathlib.Path(tempfile.mkdtemp(prefix="board-hardening-dropin-"))
        (self.data / "board-settings.json").write_text("{}", encoding="utf-8")
        _install_template(self.data)

    def test_discovery_and_cli_listing_import_no_drop_in_module(self) -> None:
        res = _fresh(
            "import json, sys\n"
            "from board import plugins\n"
            "plugins.ensure_builtins_registered()\n"
            "loaded = plugins.REGISTRY.is_loaded('my-plugin')\n"
            "mods = [m for m in sys.modules if m.startswith('_board_dropin_')]\n"
            "m = plugins.REGISTRY._records['my-plugin'].plugin.manifest\n"
            "print(json.dumps({'ids': plugins.REGISTRY.list_ids(), 'loaded': loaded, 'mods': mods,"
            " 'version': m.version, 'source': m.source, 'enabled': plugins.REGISTRY.is_enabled('my-plugin')}))",
            self.data)
        self.assertIn("my-plugin", res["ids"])
        self.assertEqual((res["loaded"], res["mods"]), (False, []))
        self.assertEqual((res["version"], res["source"], res["enabled"]), ("0.1.0", "directory", False))
        out = _cli(self.data, "--json", "board", "plugins")
        self.assertEqual(out.returncode, 0, out.stderr)
        listed = {p["id"]: p for p in json.loads(out.stdout)["plugins"]}
        self.assertFalse(listed["my-plugin"]["loaded"])

    def test_first_use_imports_it_and_a_broken_entry_shows_on_its_card(self) -> None:
        reg = host.PluginRegistry(data_root=self.data)
        old = config.SETTINGS_FILE, config.DATA
        config.SETTINGS_FILE, config.DATA = self.data / "board-settings.json", self.data
        try:
            host.discover_external(reg)
            self.assertFalse(reg.is_loaded("my-plugin"))
            item = reg.describe_one("my-plugin")
            self.assertTrue(item["loaded"])
            self.assertEqual(item["card"]["actions"], [{"action": "ping", "label": "Send ping"}])
            (self.data / "plugins" / "broken").mkdir()
            (self.data / "plugins" / "broken" / "plugin.json").write_text(json.dumps({
                "id": "broken", "name": "Broken", "version": "1.0.0", "description": "d",
                "entry": "plugin.py:create_plugin"}), encoding="utf-8")
            (self.data / "plugins" / "broken" / "plugin.py").write_text("raise RuntimeError('boom')\n",
                                                                        encoding="utf-8")
            found = host.discover_external(reg)
            self.assertIn("broken", found["added"])            # validated from plugin.json, not imported yet
            broken = reg.describe_one("broken")
            self.assertFalse(broken["status"]["ok"])
            self.assertIn("RuntimeError", broken["status"]["error"])
            self.assertNotIn("boom", json.dumps(broken))
        finally:
            reg.stop_all()
            config.SETTINGS_FILE, config.DATA = old

    def test_a_drop_in_that_exits_on_import_or_start_is_contained_by_the_tick_loop(self) -> None:
        reg = host.PluginRegistry(data_root=self.data)
        old = config.SETTINGS_FILE, config.DATA
        config.SETTINGS_FILE, config.DATA = self.data / "board-settings.json", self.data
        try:
            for pid, body in (
                ("exits-on-import", "import pathlib, sys\n"
                                    "p = pathlib.Path(__file__).with_name('imports.txt')\n"
                                    "p.write_text(p.read_text() + 'x' if p.exists() else 'x')\n"
                                    "sys.exit(7)\n"),
                ("exits-on-start", "import sys\nfrom board.plugins.host import BasePlugin\n"
                                   "class P(BasePlugin):\n"
                                   "    def __init__(self, manifest):\n"
                                   "        self.manifest = manifest\n"
                                   "    def start(self, ctx):\n"
                                   "        sys.exit(8)\n"
                                   "def create_plugin(manifest):\n"
                                   "    return P(manifest)\n"),
            ):
                folder = self.data / "plugins" / pid
                folder.mkdir()
                (folder / "plugin.json").write_text(json.dumps({
                    "id": pid, "name": pid, "version": "1.0.0", "description": "d",
                    "entry": "plugin.py:create_plugin"}), encoding="utf-8")
                (folder / "plugin.py").write_text(body, encoding="utf-8")
            found = host.discover_external(reg)
            self.assertTrue({"exits-on-import", "exits-on-start"} <= set(found["added"]), found)
            for pid in ("exits-on-import", "exits-on-start"):
                reg.set_enabled(pid, True, persist=True)
            for _ in range(2):                          # a SystemExit used to escape tick_due and end the loop
                out = reg.tick_due(force=True)
                # the load error names the exception type only: plugin text stays off the card (board/plugins/registry.py)
                self.assertTrue(out["errors"]["exits-on-import"].endswith("failed to load: SystemExit"),
                                out["errors"]["exits-on-import"])
                self.assertIn("SystemExit: 8", out["errors"]["exits-on-start"])
                self.assertIn("my-plugin", reg.list_ids())
            imports = (self.data / "plugins" / "exits-on-import" / "imports.txt").read_text()
            self.assertEqual(imports, "x")             # the failed import is remembered, not rerun every tick
            self.assertFalse(reg.describe_one("exits-on-start")["running"])
        finally:
            reg.stop_all()
            config.SETTINGS_FILE, config.DATA = old

    def test_a_drop_in_whose_entry_is_missing_is_still_refused_at_discovery(self) -> None:
        (self.data / "plugins" / "my-plugin" / "plugin.py").unlink()
        reg = host.PluginRegistry(data_root=self.data)
        found = host.discover_external(reg)
        self.assertNotIn("my-plugin", found["added"])
        self.assertIn("dir:my-plugin", found["errors"])


class AsyncSubscribersAreBounded(unittest.TestCase):
    def test_blocked_async_callbacks_run_one_at_a_time_within_the_queue_bound(self) -> None:
        bus = EventBus(workers=4)
        release = threading.Event()
        running = 0
        peak = 0
        done: list[int] = []
        lock = threading.Lock()

        async def slow(e: Any) -> None:
            nonlocal running, peak
            with lock:
                running += 1
                peak = max(peak, running)
            while not release.is_set():
                await asyncio.sleep(0.005)
            with lock:
                running -= 1
            done.append(e.payload)

        bus.subscribe("a", slow, max_queue=1)
        bus.publish("a", 0)
        deadline = time.monotonic() + 5
        while running == 0 and time.monotonic() < deadline:
            time.sleep(0.005)
        for i in range(1, 50):
            bus.publish("a", i)
        time.sleep(0.2)
        self.assertEqual(peak, 1, "one async callback at a time per subscriber")
        self.assertFalse(bus.flush(0.2), "flush must not report done while a callback still runs")
        sub = bus.stats()["subscriptions"][0]
        self.assertLessEqual(sub["pending"], 1)
        self.assertEqual(sub["dropped"], 48)              # 1 running, 1 queued, 48 dropped: nothing piles up
        release.set()
        self.assertTrue(bus.flush(5))
        self.assertEqual(done, [0, 49])                    # drop_oldest keeps the newest
        bus.close()

    def test_close_cancels_a_stuck_async_callback_and_returns(self) -> None:
        bus = EventBus(workers=1)

        async def stuck(e: Any) -> None:
            await asyncio.sleep(3600)

        sub = bus.subscribe("s", stuck)
        bus.publish("s", 1)
        time.sleep(0.1)
        t0 = time.perf_counter()
        bus.close(timeout=0.5)
        self.assertLess(time.perf_counter() - t0, 3.0)
        self.assertEqual(sub.errors, 1)                     # the cancelled callback is counted, never raised


class CliCoversBoardAndPluginActions(unittest.TestCase):
    def setUp(self) -> None:
        self.data = pathlib.Path(tempfile.mkdtemp(prefix="board-hardening-cli-"))
        (self.data / "board-settings.json").write_text("{}", encoding="utf-8")
        _install_template(self.data)

    def test_board_storage_resources_and_super_commands(self) -> None:
        out = _cli(self.data, "describe", "board")
        self.assertEqual(out.returncode, 0, out.stderr)
        cmds = {o["command"] for o in json.loads(out.stdout)["providers"][0]["operations"]}
        self.assertLessEqual({"storage-inventory", "storage-prune", "resources", "super-feed", "super-chat"}, cmds)
        out = _cli(self.data, "--json", "board", "storage-inventory", "--categories", "temp_dirs")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("categories", json.loads(out.stdout))
        out = _cli(self.data, "--json", "board", "storage-prune", "--categories", "temp_dirs")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(json.loads(out.stdout).get("dryRun", True))
        out = _cli(self.data, "--json", "board", "storage-inventory", "--categories", "nope")
        self.assertEqual(out.returncode, 1)
        out = _cli(self.data, "--json", "board", "resources")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("resources", json.loads(out.stdout))
        out = _cli(self.data, "--json", "board", "super-chat", "--limit", "5")
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_a_plugin_without_describe_gets_its_card_actions_as_commands(self) -> None:
        out = _cli(self.data, "describe", "my-plugin")
        self.assertEqual(out.returncode, 0, out.stderr)
        cmds = [o["command"] for o in json.loads(out.stdout)["providers"][0]["operations"]]
        self.assertEqual(cmds, ["status", "ping", "action"])
        self.assertEqual(_cli(self.data, "board", "enable", "--id", "my-plugin").returncode, 0)
        out = _cli(self.data, "--json", "my-plugin", "ping", "--params", '{"note": "hi"}')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["note"], "hi")
        out = _cli(self.data, "--json", "my-plugin", "action", "--name", "ping")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(json.loads(out.stdout)["pong"])


def _route_plugin(answer: str) -> Any:
    class P(host.BasePlugin):
        manifest = host.PluginManifest(id="swap-demo", name="Swap", version="1.0.0", description="d")

        def routes(self) -> list[dict]:
            return [{"method": "GET", "path": "who", "handler": lambda q: (200, {"who": answer}), "page_only": False},
                    {"method": "POST", "path": "echo", "handler": lambda q: (200, {"q": q.q("x"), "body": dict(q.body)})}]
    return P()


class RoutesFollowThePlugin(unittest.TestCase):
    def setUp(self) -> None:
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="board-hardening-routes-"))
        self.data = self.work / "data"
        self.data.mkdir()
        settings = self.work / "board-settings.json"
        settings.write_text(json.dumps({"plugins": {"swap-demo": {"enabled": True}}}), encoding="utf-8")
        self._old = config.SETTINGS_FILE, config.DATA, plugins.REGISTRY, plugins._builtins_loaded
        config.SETTINGS_FILE, config.DATA = settings, self.data
        plugins.REGISTRY = plugins.PluginRegistry(data_root=self.data)
        plugins._builtins_loaded = True
        routes.forget_plugin_routes("swap-demo")
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        self.port = self.srv.server_port
        self._hosts = web.HOSTS, web.ORIGINS
        web.HOSTS = {f"127.0.0.1:{self.port}"}
        web.ORIGINS = {f"http://127.0.0.1:{self.port}"}
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(3)
        web.HOSTS, web.ORIGINS = self._hosts
        routes.forget_plugin_routes("swap-demo")
        config.SETTINGS_FILE, config.DATA, plugins.REGISTRY, plugins._builtins_loaded = self._old
        shutil.rmtree(self.work, ignore_errors=True)

    def call(self, method: str, path: str, body: Any = None) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        h = {"Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}",
             "Cookie": f"{web.COOKIE}={config.SESSION}"}
        data = json.dumps(body).encode() if body is not None else None
        if data is not None:
            h["Content-Type"] = "application/json"
        try:
            conn.request(method, path, body=data, headers=h)
            r = conn.getresponse()
            text = r.read().decode()
            return r.status, (json.loads(text) if text else {})
        finally:
            conn.close()

    def test_replacing_or_removing_a_plugin_replaces_or_removes_its_handlers(self) -> None:
        plugins.REGISTRY.register(_route_plugin("first"))
        self.assertEqual(self.call("GET", "/api/plugin/swap-demo/who"), (200, {"who": "first"}))
        plugins.REGISTRY.register(_route_plugin("second"), replace=True)
        self.assertEqual(self.call("GET", "/api/plugin/swap-demo/who"), (200, {"who": "second"}))
        plugins.REGISTRY.register(LazyPlugin(_route_plugin("lazy").manifest, lambda: _route_plugin("lazy")),
                                  replace=True)
        self.assertEqual(self.call("GET", "/api/plugin/swap-demo/who"), (200, {"who": "lazy"}))
        plugins.REGISTRY.unregister("swap-demo")
        self.assertEqual(self.call("GET", "/api/plugin/swap-demo/who")[0], 404)

    def test_concurrent_first_requests_all_find_the_routes(self) -> None:
        plugins.REGISTRY.register(_route_plugin("once"))
        codes: list[int] = []
        barrier = threading.Barrier(12)

        def hit() -> None:
            barrier.wait()
            codes.append(self.call("GET", "/api/plugin/swap-demo/who")[0])

        threads = [threading.Thread(target=hit) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(codes, [200] * 12)

    def test_a_plugin_post_route_accepts_a_query_string(self) -> None:
        plugins.REGISTRY.register(_route_plugin("q"))
        self.assertEqual(self.call("POST", "/api/plugin/swap-demo/echo", {"k": 1}), (200, {"q": "", "body": {"k": 1}}))
        self.assertEqual(self.call("POST", "/api/plugin/swap-demo/echo?x=7", {"k": 1}),
                         (200, {"q": "7", "body": {"k": 1}}))
        st, body = self.call("POST", "/api/plugins/toggle?src=cli", {"id": "swap-demo", "enabled": True})
        self.assertEqual(st, 200, body)


if __name__ == "__main__":
    unittest.main()


class SettingsWritersShareOneLock(unittest.TestCase):
    """A plugin toggle and a Settings save landing together both survive in board-settings.json."""

    def test_concurrent_plugin_toggles_and_settings_saves_lose_nothing(self) -> None:
        from board import runsettings
        data = pathlib.Path(tempfile.mkdtemp(prefix="board-hardening-settings-"))
        old = config.SETTINGS_FILE
        config.SETTINGS_FILE = data / "board-settings.json"
        config.SETTINGS_FILE.write_text("{}", encoding="utf-8")
        errors: list[str] = []
        modes = ["off", "boundary", "pre_idle", "both"]
        start = threading.Barrier(8)

        def toggle(n: int) -> None:
            start.wait()
            for i in range(25):
                errors.append(host._persist_plugin_enabled(f"p{n}", i % 2 == 0))

        def save(n: int) -> None:
            start.wait()
            for i in range(25):
                errors.append(runsettings.save("compaction.mode", modes[(n + i) % len(modes)]))

        try:
            threads = [threading.Thread(target=toggle, args=(n,)) for n in range(4)]
            threads += [threading.Thread(target=save, args=(n,)) for n in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=60)
            self.assertEqual([e for e in errors if e], [])
            final = json.loads(config.SETTINGS_FILE.read_text(encoding="utf-8"))
            self.assertEqual({f"p{n}": {"enabled": True} for n in range(4)},
                             {k: v for k, v in final.get("plugins", {}).items()})
            self.assertIn(final["compaction"]["mode"], modes)
            self.assertIs(runsettings._save_lock, config.SETTINGS_WRITE_LOCK)
        finally:
            config.SETTINGS_FILE = old


class SlowPluginStartBlocksOnlyItself(unittest.TestCase):
    """A plugin whose start() hangs (Key Vault, network, a first import) leaves the registry answering."""

    def test_registry_reads_and_other_plugins_proceed_while_one_start_hangs(self) -> None:
        data = pathlib.Path(tempfile.mkdtemp(prefix="board-hardening-slowstart-"))
        old = config.SETTINGS_FILE
        config.SETTINGS_FILE = data / "board-settings.json"
        config.SETTINGS_FILE.write_text("{}", encoding="utf-8")
        entered, release = threading.Event(), threading.Event()
        reg = host.PluginRegistry(data_root=data)

        class Slow(host.BasePlugin):
            manifest = host.PluginManifest(id="slow-start", name="Slow", version="1.0.0", description="d")

            def start(self, ctx: host.PluginContext) -> None:
                entered.set()
                # a start() that waits on another thread which itself asks the registry must not deadlock
                probe = threading.Thread(target=reg.list_ids)
                probe.start()
                probe.join(timeout=5)
                assert not probe.is_alive(), "the registry lock was held while start() ran"
                release.wait(timeout=30)

        class Quick(host.BasePlugin):
            manifest = host.PluginManifest(id="quick", name="Quick", version="1.0.0", description="d")

        reg.register(Slow())
        reg.register(Quick())
        toggler = threading.Thread(target=reg.set_enabled, args=("slow-start", True))
        try:
            toggler.start()
            self.assertTrue(entered.wait(timeout=10))
            t0 = time.monotonic()
            self.assertEqual(reg.list_ids(), ["quick", "slow-start"])
            self.assertFalse(reg.describe_one("slow-start")["running"])
            self.assertTrue(reg.set_enabled("quick", True)["running"])
            self.assertLess(time.monotonic() - t0, 5.0)
            release.set()
            toggler.join(timeout=10)
            self.assertFalse(toggler.is_alive())
            self.assertTrue(reg.describe_one("slow-start")["running"])
            self.assertEqual(reg.stop_all(), ["quick", "slow-start"])
        finally:
            release.set()
            reg.stop_all()
            config.SETTINGS_FILE = old
