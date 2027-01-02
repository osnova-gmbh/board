"""Comprehensive unit and HTTP tests for Board Plugin System v1 and the Storage Manager prototype.

Covers:
- PluginManifest validation and PluginContext atomic ``data.json`` persistence.
- PluginRegistry deferred registration, hot toggle persistence in ``board-settings.json``,
  ``start_enabled`` / ``stop_all`` / ``tick_due`` lifecycle, interval throttling, settings reconciliation,
  and fault isolation.
- StorageManagerPlugin growth-over-size ring buffer, fast-drop ORCH alerts with cooldown,
  delegation to ``storage.py`` / ``housekeeping.py``, safe action defaults, and the ``cogit_storage``
  optional backend adapter boundary.
- Live HTTP endpoints: ``GET /api/plugins``, ``POST /api/plugins/toggle``, ``POST /api/plugins/action``
  with session auth and user-only security boundaries.
"""
from __future__ import annotations

import http.client
import json
import os
import pathlib
import sys
import tempfile
import threading
import types
import unittest
from collections.abc import Iterable, Mapping
from http.server import ThreadingHTTPServer
from typing import Any
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-plugins-test-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
os.environ["BOARD_SETTINGS"] = str(TMP / "board-settings.json")
os.environ["BOARD_DOTENV"] = "0"
(TMP / "data").mkdir(parents=True, exist_ok=True)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import config, events, plugins, storage, web
from board.plugins_builtin import StorageManagerPlugin, resolve_storage_backend
from board.plugins_builtin.storage_manager import GIB, MAX_RING_SAMPLES, BoardStorageBackend

assert config.DATA == TMP / "data", "tests must never touch the real data folder"
assert config.SETTINGS_FILE == TMP / "board-settings.json", "tests must never touch real board-settings.json"


class _DummyPlugin(plugins.BasePlugin):
    def __init__(self, pid: str = "dummy", *, default_enabled: bool = False, interval: float = 10.0) -> None:
        self.manifest = plugins.PluginManifest(
            id=pid,
            name=f"Dummy {pid}",
            version="0.1.0",
            description="Test plugin",
            default_enabled=default_enabled,
            tick_interval_s=interval,
            capabilities=("test",),
        )
        self.starts = 0
        self.stops = 0
        self.ticks: list[float] = []
        self.fail_tick = False
        self.fail_start = False

    def start(self, ctx: plugins.PluginContext) -> None:
        if self.fail_start:
            raise RuntimeError("boom on start")
        self.starts += 1

    def stop(self, ctx: plugins.PluginContext) -> None:
        self.stops += 1

    def tick(self, ctx: plugins.PluginContext, now: float) -> dict[str, Any]:
        if self.fail_tick:
            raise RuntimeError("boom on tick")
        self.ticks.append(now)
        return {"ticked": len(self.ticks)}

    def status(self, ctx: plugins.PluginContext) -> dict[str, Any]:
        return {"ok": True, "starts": self.starts, "ticks": len(self.ticks)}

    def card(self, ctx: plugins.PluginContext) -> dict[str, Any]:
        return {
            "pluginId": self.manifest.id,
            "title": self.manifest.name,
            "status": "ok",
            "headline": f"ticks={len(self.ticks)}",
            "details": [],
            "metrics": {"ticks": len(self.ticks)},
            "actions": [{"action": "ping", "label": "Ping"}],
        }

    def handle_action(self, ctx: plugins.PluginContext, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if action == "ping":
            return {"pong": True, "echo": params.get("value")}
        raise ValueError(f"unknown action: {action}")


class _FakeStorageBackend:
    """In-memory StorageBackend for deterministic growth/alert/action tests."""

    backend_name = "fake_backend"

    def __init__(self, free_gb_sequence: list[float] | None = None) -> None:
        self._seq = list(free_gb_sequence or [100.0])
        self._idx = 0
        self.prune_calls: list[dict[str, Any]] = []
        self.hk_run_calls: list[tuple[str, bool]] = []
        self.watch_calls: list[float] = []

    def disk_pressure(
        self,
        paths: Iterable[pathlib.Path] | None = None,
        *,
        policy: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        gb = self._seq[min(self._idx, len(self._seq) - 1)]
        if self._idx < len(self._seq) - 1:
            self._idx += 1
        total_gb = 200.0
        free_bytes = int(gb * GIB)
        total_bytes = int(total_gb * GIB)
        level = "critical" if gb <= 5.0 else ("warn" if gb <= 15.0 else "ok")
        return {
            "level": level,
            "volumes": [{"mountKey": "C:", "freeBytes": free_bytes, "totalBytes": total_bytes, "freeGb": gb, "level": level}],
            "minFreeBytes": free_bytes,
            "minFreeGb": round(gb, 2),
            "minFreePct": round(gb * 100.0 / total_gb, 2),
            "checkedAt": float(now or 0.0),
        }

    def inventory(
        self,
        *,
        categories: Iterable[str] | None = None,
        pressure_override: str | None = None,
        policy_override: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        return {"dryRun": True, "categories": list(categories or storage.CATEGORIES), "pressureOverride": pressure_override}

    def prune(
        self,
        *,
        dry_run: bool = True,
        categories: Iterable[str] | None = None,
        pressure_override: str | None = None,
        policy_override: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        call = {"dry_run": dry_run, "categories": categories, "pressure_override": pressure_override}
        self.prune_calls.append(call)
        return {
            "dryRun": dry_run,
            "removed": [] if dry_run else [{"name": "stale-1", "bytes": 1024}],
            "freedBytes": 0 if dry_run else 1024,
            "freedHuman": "0 B" if dry_run else "1.0 KB",
        }

    def pressure_watch_tick(
        self,
        now: float | None = None,
        *,
        force: bool = False,
        paths: Iterable[pathlib.Path] | None = None,
        policy_override: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.watch_calls.append(float(now or 0.0))
        return {"level": "ok", "cleaned": False, "notified": False}

    def housekeeping_view(self, data: pathlib.Path | None = None) -> dict[str, Any]:
        return {
            "jobs": [
                {"name": "disk-cleanup", "title": "Disk cleanup", "kind": "disk", "on": True, "lastRun": None},
                {"name": "old-work-copies", "title": "Old work copies", "kind": "files", "on": False, "lastRun": None},
            ],
            "actions": [],
            "left": [],
            "notes": [],
        }

    def housekeeping_run(self, name: str, *, dry: bool = True) -> dict[str, Any]:
        self.hk_run_calls.append((name, dry))
        return {"job": name, "dry": dry, "actions": [], "summary": f"{'would do' if dry else 'did'} 0 action(s)"}

    def housekeeping_jobs(self) -> tuple[str, ...]:
        return ("disk-cleanup", "old-work-copies", "docker-leftovers")


class PluginSystemCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="board-plug-case-"))
        self.data_dir = self.work / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings_file = self.work / "board-settings.json"
        self.settings_file.write_text(json.dumps({"agents": "claude", "plugins": {}}), encoding="utf-8")
        self._old_settings = config.SETTINGS_FILE
        self._old_data = config.DATA
        config.SETTINGS_FILE = self.settings_file
        config.DATA = self.data_dir
        self.addCleanup(self._restore_config)

    def _restore_config(self) -> None:
        config.SETTINGS_FILE = self._old_settings
        config.DATA = self._old_data

    def test_manifest_validation_rejects_bad_ids_and_intervals(self) -> None:
        for bad_id in ("", "../escape", "UpperCase", "has space", "-leading"):
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(ValueError):
                    plugins.PluginManifest(id=bad_id, name="Bad", version="0.1.0", description="x")
        with self.assertRaises(ValueError):
            plugins.PluginManifest(id="good-id", name="Bad", version="0.1.0", description="x", tick_interval_s=0.5)

    def test_plugin_context_atomic_data_json_persistence(self) -> None:
        ctx = plugins.PluginContext("demo-plug", data_root=self.data_dir)
        self.assertEqual(ctx.load_data(), {})
        ctx.save_data({"count": 3, "items": ["a", "b"]})
        self.assertTrue(ctx.data_file.is_file())
        self.assertEqual(ctx.load_data(), {"count": 3, "items": ["a", "b"]})
        # Corrupt file fails soft to empty dict
        ctx.data_file.write_text("{broken json", encoding="utf-8")
        self.assertEqual(ctx.load_data(), {})

    def test_register_is_deferred_and_toggle_persists_preserving_other_settings(self) -> None:
        reg = plugins.PluginRegistry(data_root=self.data_dir)
        plug = _DummyPlugin("alpha")
        reg.register(plug)
        # Deferred startup: register never starts or ticks the plugin
        self.assertEqual(plug.starts, 0)
        self.assertEqual(plug.ticks, [])
        self.assertFalse(reg.is_enabled("alpha"))

        # Toggle ON persists and starts immediately
        info_on = reg.set_enabled("alpha", True, now=1000.0)
        self.assertTrue(info_on["enabled"])
        self.assertTrue(info_on["running"])
        self.assertEqual(plug.starts, 1)
        saved = json.loads(self.settings_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["agents"], "claude")
        self.assertIs(saved["plugins"]["alpha"]["enabled"], True)

        # Toggle OFF persists and stops cleanly
        info_off = reg.set_enabled("alpha", False, now=1010.0)
        self.assertFalse(info_off["enabled"])
        self.assertFalse(info_off["running"])
        self.assertEqual(plug.stops, 1)
        saved = json.loads(self.settings_file.read_text(encoding="utf-8"))
        self.assertIs(saved["plugins"]["alpha"]["enabled"], False)

    def test_toggle_refuses_to_overwrite_corrupt_settings_file(self) -> None:
        reg = plugins.PluginRegistry(data_root=self.data_dir)
        reg.register(_DummyPlugin("alpha"))
        self.settings_file.write_text("{not valid json", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            reg.set_enabled("alpha", True)
        self.assertEqual(self.settings_file.read_text(encoding="utf-8"), "{not valid json")

    def test_tick_due_respects_interval_reconciles_manual_edits_and_isolates_faults(self) -> None:
        reg = plugins.PluginRegistry(data_root=self.data_dir)
        good = _DummyPlugin("good", interval=60.0)
        bad = _DummyPlugin("bad", interval=60.0)
        bad.fail_tick = True
        reg.register(good)
        reg.register(bad)

        # Manually enable both in board-settings.json (simulates hand edit while Board runs)
        self.settings_file.write_text(
            json.dumps({"plugins": {"good": {"enabled": True}, "bad": {"enabled": True}}}),
            encoding="utf-8",
        )
        with mock.patch.object(plugins.cleanup, "is_test_data", return_value=False):
            r1 = reg.tick_due(now=2000.0)
            self.assertEqual(r1["ticked"], ["good"])
            self.assertIn("bad", r1["errors"])
            self.assertEqual(good.starts, 1)
            self.assertEqual(good.ticks, [2000.0])

            # Within interval (30s later): neither ticks again
            r2 = reg.tick_due(now=2030.0)
            self.assertEqual(r2["ticked"], [])
            self.assertEqual(r2["errors"], {})

            # Past interval (65s later): good ticks again, bad errors isolated
            r3 = reg.tick_due(now=2065.0)
            self.assertEqual(r3["ticked"], ["good"])
            self.assertIn("bad", r3["errors"])

            # Manually disable good -> next tick stops it cleanly
            self.settings_file.write_text(
                json.dumps({"plugins": {"good": {"enabled": False}, "bad": {"enabled": False}}}),
                encoding="utf-8",
            )
            r4 = reg.tick_due(now=2200.0)
            self.assertEqual(r4["ticked"], [])
            self.assertEqual(good.stops, 1)
            self.assertEqual(bad.stops, 1)

    def test_tick_due_skips_when_disabled_by_env_or_test_data(self) -> None:
        reg = plugins.PluginRegistry(data_root=self.data_dir)
        good = _DummyPlugin("good", default_enabled=True)
        reg.register(good)
        with mock.patch.dict(os.environ, {"BOARD_PLUGINS": "0"}):
            res = reg.tick_due(now=3000.0)
            self.assertEqual(res["skipped"], "disabled")
            self.assertEqual(good.ticks, [])
        # Force bypasses test-data / env skip
        res_forced = reg.tick_due(now=3000.0, force=True)
        self.assertEqual(res_forced["ticked"], ["good"])

    def test_start_enabled_and_stop_all(self) -> None:
        reg = plugins.PluginRegistry(data_root=self.data_dir)
        p1 = _DummyPlugin("p1")
        p2 = _DummyPlugin("p2")
        reg.register(p1)
        reg.register(p2)
        self.settings_file.write_text(json.dumps({"plugins": {"p1": {"enabled": True}, "p2": {"enabled": False}}}), encoding="utf-8")
        started = reg.start_enabled(now=100.0)
        self.assertEqual(started, ["p1"])
        self.assertEqual((p1.starts, p2.starts), (1, 0))
        stopped = reg.stop_all(now=120.0)
        self.assertEqual(stopped, ["p1"])
        self.assertEqual((p1.stops, p2.stops), (1, 0))

    def test_run_action_rejects_disabled_plugin(self) -> None:
        reg = plugins.PluginRegistry(data_root=self.data_dir)
        plug = _DummyPlugin("gated", default_enabled=False)
        reg.register(plug)
        with self.assertRaisesRegex(RuntimeError, "disabled"):
            reg.run_action("gated", "ping", {"value": 1})
        reg.set_enabled("gated", True, now=100.0)
        self.assertEqual(reg.run_action("gated", "ping", {"value": 42}), {"pong": True, "echo": 42})
        reg.set_enabled("gated", False, now=110.0)
        with self.assertRaisesRegex(RuntimeError, "disabled"):
            reg.run_action("gated", "ping", {"value": 2})


class StorageManagerPluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="board-sm-plug-"))
        self.data_dir = self.work / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings_file = self.work / "board-settings.json"
        self.settings_file.write_text(json.dumps({"plugins": {}}), encoding="utf-8")
        self._old_settings = config.SETTINGS_FILE
        self._old_data = config.DATA
        config.SETTINGS_FILE = self.settings_file
        config.DATA = self.data_dir
        self.addCleanup(self._restore_config)

    def _restore_config(self) -> None:
        config.SETTINGS_FILE = self._old_settings
        config.DATA = self._old_data

    def test_growth_sampling_and_fast_drop_alert_with_cooldown(self) -> None:
        # Sequence: start at 100 GB, tick 1 at 99 GB (ok), tick 2 at 92 GB (-8 GB in <1h -> alert!),
        # tick 3 at 85 GB within cooldown (no duplicate alert), tick 4 at 78 GB past cooldown (alerts again)
        backend = _FakeStorageBackend([100.0, 99.0, 92.0, 85.0, 78.0])
        plugin = StorageManagerPlugin(backend=backend)
        ctx = plugins.PluginContext(plugin.manifest.id, data_root=self.data_dir)
        self.settings_file.write_text(
            json.dumps({
                "plugins": {
                    "storage-manager": {
                        "enabled": True,
                        "drop_1h_gb": 5.0,
                        "drop_24h_gb": 15.0,
                        "alert_cooldown_s": 600.0,
                    }
                }
            }),
            encoding="utf-8",
        )

        emitted: list[tuple[str, str, str]] = []

        def _fake_emit(thread: str, kind: str, text: str, *, level: str = "soon", now_s: float | None = None) -> bool:
            emitted.append((kind, level, text))
            return True

        with mock.patch.object(events, "record_event", side_effect=_fake_emit):
            plugin.start(ctx)
            r1 = plugin.tick(ctx, now=1_000_000.0)
            self.assertFalse(r1["fastDropAlert"])

            r2 = plugin.tick(ctx, now=1_000_600.0)
            self.assertTrue(r2["fastDropAlert"])
            self.assertIn("fell", r2["fastDropReason"])
            self.assertEqual(len(emitted), 1)
            self.assertEqual(emitted[0][0], "plugin:storage-manager:fast-drop")
            self.assertEqual(emitted[0][1], "now")

            # Inside 600s cooldown -> suppressed
            r3 = plugin.tick(ctx, now=1_000_900.0)
            self.assertFalse(r3["fastDropAlert"])
            self.assertEqual(len(emitted), 1)

            # Past 600s cooldown -> alerts again
            r4 = plugin.tick(ctx, now=1_001_300.0)
            self.assertTrue(r4["fastDropAlert"])
            self.assertEqual(len(emitted), 2)

        card = plugin.card(ctx)
        self.assertEqual(card["pluginId"], "storage-manager")
        self.assertEqual(card["metrics"]["backend"], "fake_backend")
        self.assertLess(card["metrics"]["change1hGb"], 0)
        self.assertGreaterEqual(len(ctx.load_data()["samples"]), 5)

    def test_ring_buffer_is_capped_to_prevent_state_bloat(self) -> None:
        backend = _FakeStorageBackend([80.0])
        plugin = StorageManagerPlugin(backend=backend)
        ctx = plugins.PluginContext(plugin.manifest.id, data_root=self.data_dir)
        base_ts = 2_000_000.0
        ctx.save_data({
            "samples": [{"ts": base_ts - i * 10, "minFreeBytes": 80 * GIB, "level": "ok"} for i in range(MAX_RING_SAMPLES + 100)]
        })
        plugin.tick(ctx, now=base_ts + 60.0)
        self.assertLessEqual(len(ctx.load_data()["samples"]), MAX_RING_SAMPLES)

    def test_actions_default_safe_and_validate_inputs(self) -> None:
        backend = _FakeStorageBackend([90.0])
        plugin = StorageManagerPlugin(backend=backend)
        ctx = plugins.PluginContext(plugin.manifest.id, data_root=self.data_dir)

        # cleanup defaults to dry_run=True
        dry_res = plugin.handle_action(ctx, "cleanup", {"categories": ["artifacts"]})
        self.assertTrue(dry_res["dryRun"])
        self.assertTrue(backend.prune_calls[-1]["dry_run"])

        # explicit dry_run=False delegates cleanly
        real_res = plugin.handle_action(ctx, "cleanup", {"dry_run": False, "categories": ["artifacts"]})
        self.assertFalse(real_res["dryRun"])
        self.assertEqual(real_res["freedBytes"], 1024)

        # housekeeping_run defaults to dry=True and rejects unknown job
        hk_res = plugin.handle_action(ctx, "housekeeping_run", {"job": "old-work-copies"})
        self.assertTrue(hk_res["dry"])
        self.assertEqual(backend.hk_run_calls[-1], ("old-work-copies", True))

        with self.assertRaises(ValueError):
            plugin.handle_action(ctx, "cleanup", {"dry_run": "false"})
        with self.assertRaises(ValueError):
            plugin.handle_action(ctx, "inventory", {"categories": ["nonexistent"]})
        with self.assertRaises(ValueError):
            plugin.handle_action(ctx, "housekeeping_run", {"job": "no-such-job"})
        with self.assertRaises(ValueError):
            plugin.handle_action(ctx, "unknown_action", {})

    def test_empty_category_filters_never_expand_to_unrestricted_cleanup(self) -> None:
        backend = _FakeStorageBackend([90.0])
        plugin = StorageManagerPlugin(backend=backend)
        ctx = plugins.PluginContext(plugin.manifest.id, data_root=self.data_dir)
        for categories in (None, [], [" "], ["artifacts", ""]):
            with self.subTest(categories=categories), self.assertRaisesRegex(ValueError, "categories"):
                plugin.handle_action(ctx, "cleanup", {"dry_run": False, "categories": categories})
        self.assertEqual(backend.prune_calls, [])
        plugin.handle_action(ctx, "cleanup", {})
        self.assertIsNone(backend.prune_calls[-1]["categories"])

    def test_cogit_storage_optional_backend_resolution(self) -> None:
        # Default when cogit_storage is absent -> BoardStorageBackend
        with mock.patch("importlib.util.find_spec", return_value=None):
            b = resolve_storage_backend()
            self.assertIsInstance(b, BoardStorageBackend)
            self.assertEqual(b.backend_name, "board_builtin")

        # When optional cogit_storage is installed and provides create_board_backend -> selected automatically
        fake_cogit_backend = _FakeStorageBackend([75.0])
        fake_cogit_backend.backend_name = "cogit_storage"
        fake_mod = types.ModuleType("cogit_storage")
        fake_mod.create_board_backend = lambda **_kw: fake_cogit_backend  # type: ignore[attr-defined]
        with mock.patch("importlib.util.find_spec", return_value=object()), \
                mock.patch("importlib.import_module", return_value=fake_mod):
            b2 = resolve_storage_backend()
            self.assertIs(b2, fake_cogit_backend)
            self.assertEqual(b2.backend_name, "cogit_storage")

            # BOARD_STORAGE_BACKEND=board forces fallback to BoardStorageBackend
            with mock.patch.dict(os.environ, {"BOARD_STORAGE_BACKEND": "board"}):
                b3 = resolve_storage_backend()
                self.assertIsInstance(b3, BoardStorageBackend)


class PluginsHttpApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="board-plug-http-"))
        self.data_dir = self.work / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings_file = self.work / "board-settings.json"
        self.settings_file.write_text(json.dumps({"agents": "claude", "plugins": {}}), encoding="utf-8")
        self._old_settings = config.SETTINGS_FILE
        self._old_data = config.DATA
        config.SETTINGS_FILE = self.settings_file
        config.DATA = self.data_dir
        self._old_registry = plugins.REGISTRY
        self._old_loaded = plugins._builtins_loaded
        plugins.REGISTRY = plugins.PluginRegistry(data_root=self.data_dir)
        plugins._builtins_loaded = False
        self.backend = _FakeStorageBackend([120.0, 119.5])
        plugins.REGISTRY.register(StorageManagerPlugin(backend=self.backend))
        plugins._builtins_loaded = True
        self.addCleanup(self._cleanup)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        self.port = self.srv.server_port
        self._saved_hosts, self._saved_origins = web.HOSTS, web.ORIGINS
        web.HOSTS = {f"127.0.0.1:{self.port}"}
        web.ORIGINS = {f"http://127.0.0.1:{self.port}"}
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_srv)

    def _stop_srv(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=3)
        web.HOSTS, web.ORIGINS = self._saved_hosts, self._saved_origins

    def _cleanup(self) -> None:
        plugins.REGISTRY.stop_all()
        plugins.REGISTRY = self._old_registry
        plugins._builtins_loaded = self._old_loaded
        config.SETTINGS_FILE = self._old_settings
        config.DATA = self._old_data

    def req(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        authed: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Host": f"127.0.0.1:{self.port}"}
        if authed:
            headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
            headers["Origin"] = f"http://127.0.0.1:{self.port}"
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

    def test_plugins_read_toggle_and_action_routes_enforce_auth_and_work_end_to_end(self) -> None:
        # 1. GET /api/plugins requires session auth (401 unauthenticated)
        st_unauth, _ = self.req("GET", "/api/plugins", authed=False)
        self.assertEqual(st_unauth, 401)

        st, view = self.req("GET", "/api/plugins", authed=True)
        self.assertEqual(st, 200)
        self.assertEqual(view["summary"], {"total": 1, "enabled": 0, "running": 0})
        self.assertEqual(view["plugins"][0]["id"], "storage-manager")
        self.assertFalse(view["plugins"][0]["enabled"])
        self.assertEqual(len(view["cards"]), 1)

        # Single-plugin lookup & 404
        st_one, one = self.req("GET", "/api/plugins?id=storage-manager", authed=True)
        self.assertEqual(st_one, 200)
        self.assertEqual(one["plugin"]["id"], "storage-manager")
        st_404, _ = self.req("GET", "/api/plugins?id=no-such-plugin", authed=True)
        self.assertEqual(st_404, 404)

        # 2. POST /api/plugins/toggle is strictly user/page-only
        self.assertTrue(web.needs_user("/api/plugins/toggle", {"id": "storage-manager", "enabled": True}))
        self.assertNotIn("/api/plugins/toggle", web.AGENT_PATHS)
        self.assertNotIn("/api/plugins/toggle", web.RELAY_ACTIONS)
        st_unauth_toggle, _ = self.req("POST", "/api/plugins/toggle", {"id": "storage-manager", "enabled": True}, authed=False)
        self.assertEqual(st_unauth_toggle, 403)

        # Toggle ON -> persisted + running
        st_on, on_body = self.req("POST", "/api/plugins/toggle", {"id": "storage-manager", "enabled": True}, authed=True)
        self.assertEqual(st_on, 200)
        self.assertTrue(on_body["ok"])
        self.assertTrue(on_body["plugin"]["enabled"])
        self.assertTrue(on_body["plugin"]["running"])
        saved = json.loads(self.settings_file.read_text(encoding="utf-8"))
        self.assertIs(saved["plugins"]["storage-manager"]["enabled"], True)

        # Bad toggle payloads -> 400 / 404
        self.assertEqual(self.req("POST", "/api/plugins/toggle", {"id": "storage-manager", "enabled": "yes"})[0], 400)
        self.assertEqual(self.req("POST", "/api/plugins/toggle", {"id": "missing", "enabled": True})[0], 404)

        # 3. POST /api/plugins/action is strictly user/page-only
        self.assertTrue(web.needs_user("/api/plugins/action", {"id": "storage-manager", "action": "cleanup"}))
        self.assertNotIn("/api/plugins/action", web.AGENT_PATHS)
        self.assertEqual(
            self.req("POST", "/api/plugins/action", {"id": "storage-manager", "action": "sample"}, authed=False)[0],
            403,
        )

        st_act, act_body = self.req(
            "POST",
            "/api/plugins/action",
            {"id": "storage-manager", "action": "cleanup", "params": {"categories": ["artifacts"]}},
            authed=True,
        )
        self.assertEqual(st_act, 200)
        self.assertTrue(act_body["ok"])
        self.assertTrue(act_body["result"]["dryRun"])

        # Bad action -> 400; unknown plugin -> 404
        self.assertEqual(self.req("POST", "/api/plugins/action", {"id": "storage-manager", "action": "nope"})[0], 400)
        self.assertEqual(self.req("POST", "/api/plugins/action", {"id": "missing", "action": "sample"})[0], 404)

        # Toggle OFF -> stopped + persisted
        st_off, off_body = self.req("POST", "/api/plugins/toggle", {"id": "storage-manager", "enabled": False}, authed=True)
        self.assertEqual(st_off, 200)
        self.assertFalse(off_body["plugin"]["enabled"])
        self.assertFalse(off_body["plugin"]["running"])

        # Action on disabled plugin -> 409 Conflict and backend is never invoked
        prunes_before = len(self.backend.prune_calls)
        st_dis, dis_body = self.req(
            "POST",
            "/api/plugins/action",
            {"id": "storage-manager", "action": "cleanup", "params": {"dry_run": False}},
            authed=True,
        )
        self.assertEqual(st_dis, 409)
        self.assertIn("disabled", dis_body["error"])
        self.assertEqual(len(self.backend.prune_calls), prunes_before)


PLUGIN_SOURCE = """
from board import plugins

class {cls}(plugins.BasePlugin):
    manifest = plugins.PluginManifest(id="{pid}", name="{pid}", version="1.0", description="found", default_enabled=True)

{tail}
"""


def _plugin_source(pid: str, tail: str = "PLUGIN = {cls}()") -> str:
    cls = "P" + pid.replace("-", "_").replace("x", "X")
    return PLUGIN_SOURCE.format(cls=cls, pid=pid, tail=tail.format(cls=cls))


class _DiscoveryBase(unittest.TestCase):
    def setUp(self) -> None:
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="board-plug-find-"))
        self.data_dir = self.work / "data"
        self.data_dir.mkdir()
        self.settings_file = self.work / "board-settings.json"
        self.settings_file.write_text(json.dumps({"plugins": {}}), encoding="utf-8")
        self._old_settings, self._old_data = config.SETTINGS_FILE, config.DATA
        config.SETTINGS_FILE, config.DATA = self.settings_file, self.data_dir
        self.addCleanup(self._restore)
        self.registry = plugins.PluginRegistry(data_root=self.data_dir)
        self.ext = self.data_dir / "plugins" / "ext"

    def _restore(self) -> None:
        self.registry.stop_all()
        config.SETTINGS_FILE, config.DATA = self._old_settings, self._old_data

    def set_discovery(self, on: bool | None) -> None:
        cfg: dict[str, Any] = {} if on is None else {plugins.LOCAL_DIR_SETTING: on}
        self.settings_file.write_text(json.dumps({"plugins": cfg}), encoding="utf-8")

    def write_ext(self, name: str, text: str) -> pathlib.Path:
        self.ext.mkdir(parents=True, exist_ok=True)
        path = self.ext / name
        path.write_text(text, encoding="utf-8")
        return path


class EntryPointDiscoveryTests(_DiscoveryBase):
    def setUp(self) -> None:
        super().setUp()
        site = self.work / "site"
        site.mkdir()
        (site / "ep_good_plugin.py").write_text(_plugin_source("ep-good", "def make():\n    return {cls}()"), encoding="utf-8")
        (site / "ep_broken_plugin.py").write_text("raise RuntimeError('broken on import')\n", encoding="utf-8")
        (site / "ep_wrong_plugin.py").write_text("THING = object()\n", encoding="utf-8")
        dist = site / "board_fake_plugins-1.0.dist-info"
        dist.mkdir()
        (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: board-fake-plugins\nVersion: 1.0\n", encoding="utf-8")
        (dist / "entry_points.txt").write_text(
            "[board.plugins]\ngood = ep_good_plugin:make\nbroken = ep_broken_plugin:PLUGIN\n"
            "wrong = ep_wrong_plugin:THING\nmissing = ep_not_there:PLUGIN\n", encoding="utf-8")
        sys.path.insert(0, str(site))
        self.addCleanup(self._unload, site)

    @staticmethod
    def _unload(site: pathlib.Path) -> None:
        sys.path.remove(str(site))
        for name in ("ep_good_plugin", "ep_broken_plugin", "ep_wrong_plugin"):
            sys.modules.pop(name, None)

    def test_a_good_entry_point_registers_off_and_every_bad_one_is_reported_not_raised(self) -> None:
        found = plugins.discover_external(self.registry)
        self.assertEqual(found["added"], ["ep-good"])
        self.assertEqual(sorted(found["errors"]), ["entry-point:broken", "entry-point:missing", "entry-point:wrong"])
        self.assertIn("broken on import", found["errors"]["entry-point:broken"])
        manifest = self.registry.get("ep-good").manifest
        self.assertEqual(manifest.source, "entry-point")
        self.assertFalse(manifest.default_enabled, "the plugin asked to start by itself; a discovered one never does")
        self.assertFalse(self.registry.is_enabled("ep-good"))
        self.assertFalse(self.registry.view()["plugins"][0]["running"])

    def test_a_discovered_id_never_replaces_a_registered_plugin(self) -> None:
        clash = plugins.PluginManifest(id="ep-good", name="mine", version="9", description="built in")
        own = _DummyPlugin()
        own.manifest = clash
        self.registry.register(own)
        found = plugins.discover_external(self.registry)
        self.assertEqual(found["added"], [])
        self.assertIn("already registered", found["errors"]["entry-point:ep-good"])
        self.assertEqual(self.registry.get("ep-good").manifest.version, "9")

    def test_reload_forgets_and_finds_again_without_touching_builtins(self) -> None:
        self.registry.register(_DummyPlugin())
        plugins.discover_external(self.registry)
        first = self.registry.list_ids()
        self.registry.set_enabled("ep-good", True, persist=False)
        self.assertTrue(self.registry.view(plugin_id="ep-good")["plugin"]["running"])
        result = plugins.reload_external(self.registry)
        self.assertEqual(result["added"], ["ep-good"])
        self.assertEqual(self.registry.list_ids(), first)
        self.assertFalse(self.registry.view(plugin_id="ep-good")["plugin"]["running"], "a reloaded plugin starts only when enabled in settings")


class LocalDirectoryDiscoveryTests(_DiscoveryBase):
    def test_off_by_default_nothing_is_read_or_run(self) -> None:
        marker = self.work / "ran.txt"
        self.write_ext("loud.py", _plugin_source("loud", f"open({str(marker)!r}, 'w').close()\nPLUGIN = {{cls}}()"))
        for setting in (None, False, "true", 1):
            with self.subTest(setting=setting):
                self.settings_file.write_text(json.dumps({"plugins": {} if setting is None else {plugins.LOCAL_DIR_SETTING: setting}}), encoding="utf-8")
                self.assertEqual(plugins.discover_external(self.registry), {"added": [], "errors": {}})
        self.assertFalse(marker.exists())
        self.assertEqual(self.registry.list_ids(), [])

    def test_opted_in_files_register_disabled_until_toggled(self) -> None:
        self.write_ext("alpha-one.py", _plugin_source("alpha-one"))
        self.write_ext("beta.py", _plugin_source("beta", "def create_plugin():\n    return {cls}()"))
        self.write_ext("notes.txt", "not python")
        self.set_discovery(True)
        found = plugins.discover_external(self.registry)
        self.assertEqual(sorted(found["added"]), ["alpha-one", "beta"])
        self.assertEqual(found["errors"], {})
        for pid in ("alpha-one", "beta"):
            self.assertEqual(self.registry.get(pid).manifest.source, "local")
            self.assertFalse(self.registry.is_enabled(pid))
        self.assertEqual(self.registry.list_ids(), ["alpha-one", "beta"])
        info = self.registry.set_enabled("beta", True)
        self.assertTrue(info["running"])
        saved = json.loads(self.settings_file.read_text(encoding="utf-8"))["plugins"]
        self.assertIs(saved["beta"]["enabled"], True)
        self.assertIs(saved[plugins.LOCAL_DIR_SETTING], True, "toggling keeps the discovery switch")

    def test_symlinks_odd_names_and_broken_files_are_skipped_with_a_reason(self) -> None:
        outside = self.work / "outside.py"
        outside.write_text(_plugin_source("sneaky"), encoding="utf-8")
        self.write_ext("fine.py", _plugin_source("fine"))
        self.write_ext("Upper.py", _plugin_source("upper"))
        self.write_ext("crash.py", "raise SystemExit(3)\n")
        self.write_ext("empty.py", "X = 1\n")
        try:
            os.symlink(outside, self.ext / "linked.py")
        except (OSError, NotImplementedError):
            self.skipTest("symbolic links are not available here")
        self.set_discovery(True)
        found = plugins.discover_external(self.registry)
        self.assertEqual(found["added"], ["fine"])
        self.assertEqual(sorted(found["errors"]), ["local:Upper.py", "local:crash.py", "local:empty.py", "local:linked.py"])
        self.assertIn("symbolic link", found["errors"]["local:linked.py"])
        self.assertIsNone(self.registry.get("sneaky"))

    def test_a_symlinked_plugin_folder_is_not_followed(self) -> None:
        real = self.work / "elsewhere"
        real.mkdir()
        (real / "x.py").write_text(_plugin_source("x-plug"), encoding="utf-8")
        self.ext.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.symlink(real, self.ext, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symbolic links are not available here")
        self.set_discovery(True)
        found = plugins.discover_external(self.registry)
        self.assertEqual(found["added"], [])
        self.assertIn("symbolic link", next(iter(found["errors"].values())))

    def test_the_switch_is_no_plugin_id(self) -> None:
        with self.assertRaises(ValueError):
            plugins.PluginManifest(id=plugins.LOCAL_DIR_SETTING, name="x", version="1", description="x")


class PluginReloadHttpTests(PluginsHttpApiTests):
    """POST /api/plugins/reload over the same real server: the page's only, no restart needed to see a new file."""

    def test_reload_is_the_pages_and_finds_new_and_removed_plugins(self) -> None:
        self.assertNotIn("/api/plugins/reload", web.AGENT_PATHS)
        self.assertNotIn("/api/plugins/reload", web.RELAY_ACTIONS)
        self.assertTrue(web.needs_user("/api/plugins/reload", {}))
        self.assertEqual(self.req("POST", "/api/plugins/reload", {}, authed=False)[0], 403)

        ext = self.data_dir / "plugins" / "ext"
        ext.mkdir(parents=True)
        (ext / "late.py").write_text(_plugin_source("late"), encoding="utf-8")
        status, body = self.req("POST", "/api/plugins/reload", {})
        self.assertEqual((status, body["added"]), (200, []), "folder discovery is off until the setting says true")

        self.settings_file.write_text(json.dumps({"plugins": {plugins.LOCAL_DIR_SETTING: True}}), encoding="utf-8")
        status, body = self.req("POST", "/api/plugins/reload", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["added"], ["late"])
        self.assertIn("late", body["plugins"])
        self.assertIn("storage-manager", body["plugins"])
        _, view = self.req("GET", "/api/plugins?id=late")
        self.assertEqual(view["plugin"]["source"], "local")
        self.assertFalse(view["plugin"]["enabled"])

        (ext / "late.py").unlink()
        status, body = self.req("POST", "/api/plugins/reload", {})
        self.assertEqual((status, body["removed"], body["added"]), (200, ["late"], []))
        self.assertEqual(self.req("GET", "/api/plugins?id=late")[0], 404)


if __name__ == "__main__":
    unittest.main()
