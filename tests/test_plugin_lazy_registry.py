"""Lazy plugin loading (board/plugins/__init__.py, board/plugins/registry.py): importing the board imports no plugin
host and no plugin; built-ins register from their manifests and import on first use only; concurrent first uses load
once; the compatibility shims (board.plugins_builtin, board.cogit_plugins) are the very same modules; and a measured
startup import-time receipt (BENCH lines, run with -s).

Run:  uv run pytest tests/test_plugin_lazy_registry.py -q -s
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-lazy-reg-"))
os.environ.setdefault("BOARD_DATA", str(TMP / "data"))
os.environ.setdefault("BOARD_SETTINGS", str(TMP / "board-settings.json"))
os.environ.setdefault("BOARD_DOTENV", "0")
(TMP / "data").mkdir(parents=True, exist_ok=True)

from board import config, plugins
from board.plugins import event_bus, host, registry
from board.plugins.registry import LazyPlugin, PluginLoadError

from board.plugins.builtin.manifests import BUILTIN_SPECS


def _fresh_python(code: str, data: pathlib.Path) -> dict:
    """Run ``code`` in a clean interpreter (isolated data) and return the JSON it prints last."""
    env = {**os.environ, "BOARD_DATA": str(data), "BOARD_SETTINGS": str(data / "board-settings.json"),
           "BOARD_DOTENV": "0", "PYTHONPATH": str(HERE)}
    out = subprocess.run([sys.executable, "-c", code], cwd=str(HERE), env=env, capture_output=True, text=True,
                         timeout=120)
    if out.returncode != 0:
        raise AssertionError(out.stderr[-3000:])
    return json.loads(out.stdout.strip().splitlines()[-1])


class StartupImportsNothing(unittest.TestCase):
    def setUp(self) -> None:
        self.data = pathlib.Path(tempfile.mkdtemp(prefix="board-lazy-start-"))

    def test_importing_the_board_app_imports_no_plugin_host_and_no_plugin(self) -> None:
        mods = _fresh_python(
            "import json, sys, server; print(json.dumps(list(sys.modules)))", self.data)
        targets = {"board.plugins." + target.split(":")[0] for _, target in BUILTIN_SPECS.values()}
        targets.update({"board.plugins.host", "board.plugins.registry", "board.plugins.cogit"})
        self.assertEqual(sorted(set(mods) & targets), [])
        self.assertEqual([m for m in mods if m.startswith("board.plugins.builtin.")], [])

    def test_default_registration_and_rejected_settings_keep_all_targets_cold(self) -> None:
        result = _fresh_python("""
import json, sys, server
from board import plugins
from board.plugins.builtin.manifests import BUILTIN_SPECS
ids = plugins.ensure_builtins_registered()
for pid in BUILTIN_SPECS:
    assert pid in ids
    assert plugins.REGISTRY.registered_manifest(pid) is BUILTIN_SPECS[pid][0]
    try:
        plugins.configure_plugin(pid, {"enabled": False})
    except ValueError:
        pass
    else:
        raise AssertionError(pid)
targets = {"board.plugins." + target.split(":")[0] for _, target in BUILTIN_SPECS.values()}
print(json.dumps({"imports": sorted(targets.intersection(sys.modules)),
                  "loaded": [pid for pid in BUILTIN_SPECS if plugins.REGISTRY.is_loaded(pid)]}))
""", self.data)
        self.assertEqual(result, {"imports": [], "loaded": []})

    def test_viewing_storage_does_not_load_stats_or_reports(self) -> None:
        res = _fresh_python(
            "import json, sys\n"
            "from board import plugins\n"
            "ids = plugins.ensure_builtins_registered()\n"
            "before = [m for m in sys.modules if m.startswith('board.plugins.builtin.') and m.endswith(('manager', 'report', 'stats', 'stats_plugin'))]\n"
            "enabled = {i: plugins.REGISTRY.is_enabled(i) for i in ids}\n"
            "loaded_before = {i: plugins.REGISTRY.is_loaded(i) for i in ids}\n"
            "plugins.view(plugin_id='storage-manager')\n"
            "after = sorted(m for m in sys.modules if m.startswith('board.plugins.builtin.') and m.endswith(('manager', 'report', 'stats', 'stats_plugin')))\n"
            "print(json.dumps({'ids': ids, 'before': before, 'after': after, 'enabled': enabled,"
            " 'loaded_before': loaded_before, 'loaded_after': {i: plugins.REGISTRY.is_loaded(i) for i in ids}}))",
            self.data)
        self.assertEqual(res["ids"], ["agent_runtime", "experiments", "fleet", "history", "morning-pr-report", "orchestration", "stats", "storage-manager"])
        self.assertEqual(res["before"], [])
        self.assertEqual(res["loaded_before"], {"agent_runtime": False, "experiments": False, "fleet": False, "history": False, "morning-pr-report": False, "orchestration": False, "stats": False, "storage-manager": False})
        self.assertEqual(res["enabled"], {"agent_runtime": True, "experiments": False, "fleet": True, "history": True, "morning-pr-report": True, "orchestration": True, "stats": True, "storage-manager": False})
        self.assertEqual(res["after"], ["board.plugins.builtin.storage_manager"])    # only the one viewed
        self.assertEqual(res["loaded_after"], {"agent_runtime": False, "experiments": False, "fleet": False, "history": False, "morning-pr-report": False, "orchestration": False, "stats": False, "storage-manager": True})

    def test_registration_and_first_use_of_every_builtin(self) -> None:
        self.assertTrue({"agent_runtime", "fleet", "history", "morning-pr-report", "orchestration", "stats", "storage-manager"} <= BUILTIN_SPECS.keys())
        for pid, (manifest, target) in BUILTIN_SPECS.items():
            with self.subTest(plugin=pid):
                res = _fresh_python(f"""
import json, sys
from board import plugins
from board.plugins.builtin.manifests import BUILTIN_SPECS
reg = plugins.PluginRegistry()
ids = plugins.ensure_builtins_registered(reg)
enabled = {{i: reg.is_enabled(i) for i in ids}}
modules = {{"board.plugins." + t.split(":")[0] for _, t in BUILTIN_SPECS.values()}}
before = sorted(modules.intersection(sys.modules))
cold = [i for i in ids if reg.is_loaded(i)]
plugin = reg.get({pid!r})
print(json.dumps(dict(enabled=enabled, before=before, cold=cold, identity=plugin is reg.get({pid!r}),
                      loaded=[i for i in ids if reg.is_loaded(i)], module=type(plugin).__module__,
                      manifest=plugin.manifest.id)))
""", self.data)
                self.assertEqual(res["enabled"], {i: m.default_enabled for i, (m, _) in BUILTIN_SPECS.items()})
                self.assertEqual(res["before"], [])
                self.assertEqual(res["cold"], [])
                self.assertTrue(res["identity"])
                self.assertEqual(res["loaded"], [pid])
                self.assertEqual(res["module"], "board.plugins." + target.split(":")[0])
                self.assertEqual(res["manifest"], manifest.id)

    def test_start_enabled_loads_only_enabled_plugins(self) -> None:
        settings = {i: {"enabled": i in {"stats", "storage-manager"}} for i in BUILTIN_SPECS}
        (self.data / "board-settings.json").write_text(json.dumps({"plugins": settings}), encoding="utf-8")
        res = _fresh_python(
            "import json, sys, os\n"
            "os.environ['BOARD_PLUGINS'] = '1'\n"
            "from board import plugins, config\n"
            "reg = plugins.PluginRegistry(data_root=config.DATA)\n"
            "plugins.ensure_builtins_registered(reg)\n"
            "started = reg.start_enabled()\n"
            "reg.stop_all()\n"
            "print(json.dumps({'started': started, 'loaded': {i: reg.is_loaded(i) for i in reg.list_ids()}}))",
            self.data)
        self.assertEqual(res["started"], ["orchestration", "stats", "storage-manager"])
        self.assertEqual(res["loaded"], {i: i in {"orchestration", "stats", "storage-manager"} for i in BUILTIN_SPECS})

    def test_startup_import_time_receipt(self) -> None:
        """BENCH: ``-X importtime`` cumulative microseconds of the plugin package, median of 5 fresh interpreters."""
        def cumulative(stmt: str, name: str) -> int:
            samples = []
            for _ in range(5):
                out = subprocess.run([sys.executable, "-X", "importtime", "-c", stmt], cwd=str(HERE),
                                     env={**os.environ, "PYTHONPATH": str(HERE), "BOARD_DATA": str(self.data),
                                          "BOARD_DOTENV": "0"},
                                     capture_output=True, text=True, timeout=120)
                out.check_returncode()
                for line in out.stderr.splitlines():
                    parts = [p.strip() for p in line.split("|")]
                    if len(parts) == 3 and parts[2] == name:
                        samples.append(int(parts[1]))
            self.assertEqual(len(samples), 5, name)
            samples.sort()
            return samples[len(samples) // 2]

        # The stdlib modules every board process has loaded anyway are preloaded, so the numbers are the plugin code's.
        pre = "import dataclasses, typing, threading, collections.abc, json, re, enum, queue, asyncio; "
        facade = cumulative(pre + "import board.plugins", "board.plugins")
        host_us = cumulative(pre + "import board.plugins.host", "board.plugins.host")
        bus = cumulative(pre + "import board.plugins.event_bus", "board.plugins.event_bus")
        routes = cumulative(pre + "import board.plugins.routes", "board.plugins.routes")
        print(f"\nBENCH startup imports (median of 5, cumulative): board.plugins {facade / 1000:.2f} ms, "
              f"board.plugins.routes {routes / 1000:.2f} ms, board.plugins.event_bus {bus / 1000:.2f} ms; "
              f"deferred until first use: board.plugins.host {host_us / 1000:.2f} ms")
        self.assertLess(facade, 10_000, "import board.plugins must stay a few ms: it imports nothing")
        self.assertLess(routes, 15_000)
        self.assertLess(facade * 5, host_us, "the facade must cost a small fraction of the host it defers")


class _Counting:
    calls = 0
    lock = threading.Lock()


def make_counted() -> host.BasePlugin:
    with _Counting.lock:
        _Counting.calls += 1
    time.sleep(0.05)                                  # widen the race window

    class P(host.BasePlugin):
        manifest = host.PluginManifest(id="counted", name="Counted", version="1.0.0", description="d")

        def status(self, ctx: host.PluginContext) -> dict:
            return {"ok": True, "real": True}
    return P()


class LazyStandIn(unittest.TestCase):
    def setUp(self) -> None:
        self.data = pathlib.Path(tempfile.mkdtemp(prefix="board-lazy-unit-"))
        self.settings = self.data / "board-settings.json"
        self.settings.write_text("{}", encoding="utf-8")
        self._old = config.SETTINGS_FILE, config.DATA
        config.SETTINGS_FILE, config.DATA = self.settings, self.data
        self.addCleanup(self._restore)
        _Counting.calls = 0

    def _restore(self) -> None:
        config.SETTINGS_FILE, config.DATA = self._old

    def manifest(self, pid: str = "counted") -> host.PluginManifest:
        return host.PluginManifest(id=pid, name=pid, version="1.0.0", description="d")

    def test_concurrent_first_uses_load_exactly_once(self) -> None:
        lazy = LazyPlugin(self.manifest(), make_counted)
        barrier = threading.Barrier(32)
        got: list[object] = []

        def use() -> None:
            barrier.wait()
            got.append(lazy.load())

        threads = [threading.Thread(target=use) for _ in range(32)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(_Counting.calls, 1)
        self.assertEqual(len(got), 32)
        self.assertEqual(len({id(p) for p in got}), 1)
        self.assertIn("counted", registry.load_stats())

    def test_manifest_and_enable_state_never_import(self) -> None:
        lazy = LazyPlugin(self.manifest(), "board.plugins.builtin.does_not_exist:Nope")
        reg = host.PluginRegistry(data_root=self.data)
        reg.register(lazy)
        self.assertEqual(reg.list_ids(), ["counted"])
        self.assertFalse(reg.is_enabled("counted"))
        self.assertFalse(reg.is_loaded("counted"))
        self.assertEqual(reg.stop_all(), [])
        lazy.stop(host.PluginContext("counted", data_root=self.data))    # never loaded: nothing to import

    def test_a_broken_target_fails_once_shows_on_the_card_and_can_be_reset(self) -> None:
        attempts = 0

        def factory() -> host.BasePlugin:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise SystemExit("private configuration")
            return make_counted()

        lazy = LazyPlugin(self.manifest(), factory)
        reg = host.PluginRegistry(data_root=self.data)
        reg.register(lazy)
        with self.assertRaises(PluginLoadError) as first:
            lazy.load()
        self.assertNotIn("private configuration", str(first.exception))
        item = reg.describe_one("counted")
        self.assertEqual(item["status"]["ok"], False)
        self.assertIn("failed to load", item["status"]["error"])
        self.assertFalse(item["loaded"])
        self.assertIs(reg.get("counted"), lazy)        # still registered, still inspectable
        self.assertNotIn("private configuration", json.dumps(item))
        self.assertEqual(attempts, 1)
        lazy.reset()
        self.assertIs(reg.get("counted"), lazy.load())
        self.assertEqual(attempts, 2)

    def test_target_declaring_another_id_is_refused(self) -> None:
        lazy = LazyPlugin(self.manifest("other"), make_counted)
        with self.assertRaises(PluginLoadError):
            lazy.load()

    def test_get_and_actions_resolve_the_real_plugin_and_publish_lifecycle_events(self) -> None:
        event_bus.reset_bus()
        self.addCleanup(event_bus.reset_bus)
        seen: list[tuple[str, str]] = []
        event_bus.get_bus().subscribe("plugin.*", lambda e: seen.append((e.topic, e.payload["id"])))
        reg = host.PluginRegistry(data_root=self.data)
        reg.register(LazyPlugin(self.manifest(), make_counted))
        real = reg.get("counted")
        self.assertNotIsInstance(real, LazyPlugin)
        self.assertEqual(real.status(None), {"ok": True, "real": True})
        reg.set_enabled("counted", True, persist=True)
        reg.set_enabled("counted", False, persist=True)
        self.assertTrue(event_bus.get_bus().flush())
        self.assertEqual(seen, [("plugin.loaded", "counted"), ("plugin.started", "counted"),
                                ("plugin.toggled", "counted"), ("plugin.stopped", "counted"),
                                ("plugin.toggled", "counted")])


class SysModulesSwap(unittest.TestCase):
    def test_cli_and_routes_survive_a_sys_modules_swap_of_the_host(self) -> None:
        """A harness or reload that drops board.plugins.host from sys.modules leaves the package attribute pointing at
        the old host; the CLI and the routes resolve the host through sys.modules, so the host they use and the
        modules it imports lazily (the built-in manifests, the stand-ins) are always of one generation."""
        data = pathlib.Path(tempfile.mkdtemp(prefix="board-lazy-swap-"))
        res = _fresh_python(
            "import json, sys\n"
            "from board.plugins import cli, routes\n"
            "from board.plugins import host as old\n"
            "drop = ('board.plugins.host', 'board.plugins.builtin.manifests', 'board.plugins.registry', 'board.plugins.builtin')\n"
            "for k in drop: sys.modules.pop(k, None)\n"
            "names = sorted(cli.providers())\n"
            "for k in drop: sys.modules.pop(k, None)\n"
            "code, body = routes.ROUTER.dispatch(routes.ROUTER.match('GET', '/api/plugins'), routes.RouteRequest('GET', '/api/plugins'))\n"
            "print(json.dumps({'names': names, 'code': code, 'ids': [p['id'] for p in body['plugins']]}))",
            data)
        self.assertIn("stats", res["names"])
        self.assertIn("stats", res["ids"])
        self.assertEqual(res["names"], sorted(["api", "board", *BUILTIN_SPECS]))
        self.assertEqual((res["code"], res["ids"]), (200, sorted(BUILTIN_SPECS)))


class CompatibilityShims(unittest.TestCase):
    def test_old_module_names_are_the_same_module_objects(self) -> None:
        # In a fresh interpreter: other test files in this process purge board.* from sys.modules.
        data = pathlib.Path(tempfile.mkdtemp(prefix="board-lazy-shims-"))
        res = _fresh_python(
            "import json\n"
            "import board.cogit_plugins as old_cogit, board.plugins.cogit as new_cogit\n"
            "import board.plugins.builtin.storage_manager as new_sm, board.plugins_builtin.storage_manager as old_sm\n"
            "import board.plugins_builtin.morning_report as old_mr, board.plugins_builtin.fleet_plugin as old_fp\n"
            "import board.plugins.builtin.fleet_plugin as new_fp\n"
            "from board.plugins.builtin import MorningReportPlugin, FleetPlugin\n"
            "from board.plugins_builtin import StorageManagerPlugin\n"
            "print(json.dumps([old_cogit is new_cogit, old_sm is new_sm, StorageManagerPlugin is new_sm.StorageManagerPlugin,"
            " old_mr.MorningReportPlugin is MorningReportPlugin, old_fp is new_fp, new_fp.FleetPlugin is FleetPlugin]))",
            data)
        self.assertEqual(res, [True] * 6)

    def test_package_forwards_reads_writes_and_patches_to_the_live_host(self) -> None:
        self.assertIs(plugins.PluginRegistry, host.PluginRegistry)
        old = plugins.REGISTRY
        fresh = host.PluginRegistry()
        plugins.REGISTRY = fresh
        try:
            self.assertIs(host.REGISTRY, fresh)
        finally:
            plugins.REGISTRY = old
        self.assertIs(host.REGISTRY, old)
        original = host.stop_all
        with mock.patch.object(plugins, "stop_all") as fake:
            self.assertIs(host.stop_all, fake)
            self.assertIs(plugins.stop_all, fake)
        self.assertIs(host.stop_all, original)
        self.assertIs(plugins.stop_all, original)
        with self.assertRaises(AttributeError):
            plugins.no_such_name  # noqa: B018

    def test_builtin_manifests_are_shared_with_the_plugin_classes(self) -> None:
        data = pathlib.Path(tempfile.mkdtemp(prefix="board-lazy-manifests-"))
        res = _fresh_python(
            "import json\n"
            "from board.plugins import host\n"
            "from board.plugins.builtin import FleetPlugin, MorningReportPlugin, StorageManagerPlugin, manifests\n"
            "print(json.dumps([StorageManagerPlugin.manifest is manifests.STORAGE_MANAGER,"
            " MorningReportPlugin.manifest is manifests.MORNING_PR_REPORT, FleetPlugin.manifest is manifests.FLEET,"
            " set(manifests.BUILTIN_SPECS) == set(host.BUILTIN_PLUGIN_IDS),"
            " StorageManagerPlugin().describe() == manifests.STORAGE_MANAGER_SPEC]))",
            data)
        self.assertEqual(res, [True] * 5)


if __name__ == "__main__":
    unittest.main()
