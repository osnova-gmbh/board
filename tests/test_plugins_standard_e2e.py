"""Real end-to-end tests for Board's standard plugin format, installation, CLI, HTTP API, and live server restart.

Covers:
1. Strict manifest validation (`validate_manifest`) and fail-closed rejection of invalid manifests, path traversal,
   symlinks, incompatible `min_board_version`, zip-slip archives, and zip symlink entries.
2. Zero `.pth` hacks and zero `sys.path` mutation during discovery and installation.
3. Standard drop-in directory and `.zip` installation (`install_plugin`, `POST /api/plugins/install`,
   `board plugin install/list/enable/disable/remove`), built-in protection, and `data.json` preservation on `force=True`.
4. Real live `server.py` subprocess E2E with isolated SQLite `BOARD_DATA`:
   - Install a real 2nd standard-format plugin (`plugin.json` + `plugin.py` implementing `start`, `stop`, `tick`,
     custom action, and `ctx.emit_event`) with zero `.pth` hacks and zero manual `REGISTRY.register()`.
   - Verify auto-discovery in `GET /api/plugins` (disabled by default) and `HTTP 409` on disabled action.
   - Enable via `POST /api/plugins/toggle` (`HTTP 200`) -> confirm `start()` fired.
   - Invoke custom action via `POST /api/plugins/action` (`HTTP 200`) -> confirm action output and `ctx.emit_event`.
   - Disable via `POST /api/plugins/toggle` (`HTTP 200`) -> confirm `stop()` fired and subsequent action returns `HTTP 409`.
   - Re-enable, terminate & restart REAL `server.py` on the same `BOARD_DATA`, and confirm the installed standard
     plugin is auto-discovered, remains enabled & running across restart, and custom action returns `HTTP 200`.
"""
from __future__ import annotations

import http.client
import json
import os
import pathlib
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import ThreadingHTTPServer
from typing import Any

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-plug-std-e2e-"))
os.environ.setdefault("BOARD_DATA", str(TMP / "data"))
os.environ.setdefault("BOARD_SETTINGS", str(TMP / "board-settings.json"))
os.environ.setdefault("BOARD_DOTENV", "0")
(TMP / "data").mkdir(parents=True, exist_ok=True)
HERE = pathlib.Path(__file__).resolve().parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from board import cli, config, plugins, web
from board.plugins_builtin import StorageManagerPlugin


STANDARD_PLUGIN_PY = """\
from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from board import plugins


class TelemetryEchoPlugin(plugins.BasePlugin):
    \"\"\"Real standard-format plugin exercising lifecycle, persistence, tick, actions, and events.\"\"\"

    def start(self, ctx: plugins.PluginContext) -> None:
        data = ctx.load_data()
        starts = list(data.get("starts") or [])
        starts.append({"pid": os.getpid(), "seq": len(starts) + 1})
        data["starts"] = starts
        data["startCount"] = len(starts)
        data["active"] = True
        ctx.save_data(data)

    def stop(self, ctx: plugins.PluginContext) -> None:
        data = ctx.load_data()
        stops = list(data.get("stops") or [])
        stops.append({"pid": os.getpid(), "seq": len(stops) + 1})
        data["stops"] = stops
        data["stopCount"] = len(stops)
        data["active"] = False
        ctx.save_data(data)

    def tick(self, ctx: plugins.PluginContext, now: float) -> dict[str, Any]:
        data = ctx.load_data()
        ticks = int(data.get("ticks") or 0) + 1
        data["ticks"] = ticks
        data["lastTickAt"] = now
        ctx.save_data(data)
        return {"ticks": ticks, "pid": os.getpid()}

    def status(self, ctx: plugins.PluginContext) -> dict[str, Any]:
        data = ctx.load_data()
        return {
            "ok": True,
            "pid": os.getpid(),
            "active": bool(data.get("active")),
            "startCount": int(data.get("startCount") or 0),
            "stopCount": int(data.get("stopCount") or 0),
            "ticks": int(data.get("ticks") or 0),
            "actionCount": int(data.get("actionCount") or 0),
            "emittedCount": int(data.get("emittedCount") or 0),
        }

    def card(self, ctx: plugins.PluginContext) -> dict[str, Any]:
        st = self.status(ctx)
        return {
            "pluginId": self.manifest.id,
            "title": self.manifest.name,
            "status": "ok" if st["active"] else "disabled",
            "headline": f"starts={st['startCount']} actions={st['actionCount']}",
            "details": [f"pid={st['pid']}", f"ticks={st['ticks']}"],
            "metrics": st,
            "actions": [{"action": "echo_and_emit", "label": "Echo & emit event"}],
        }

    def handle_action(
        self,
        ctx: plugins.PluginContext,
        action: str,
        params: Mapping[str, Any],
    ) -> dict[str, Any]:
        if action == "echo_and_emit":
            msg = str(params.get("message") or "ping")
            emitted = ctx.emit_event("custom-action", f"Telemetry echo: {msg}", level="soon")
            data = ctx.load_data()
            data["actionCount"] = int(data.get("actionCount") or 0) + 1
            data["lastMessage"] = msg
            if emitted:
                data["emittedCount"] = int(data.get("emittedCount") or 0) + 1
            ctx.save_data(data)
            return {
                "ok": True,
                "echo": msg,
                "emitted": emitted,
                "pid": os.getpid(),
                "actionCount": data["actionCount"],
            }
        raise ValueError(f"unsupported action: {action}")


def create_plugin() -> TelemetryEchoPlugin:
    return TelemetryEchoPlugin()
"""


def _write_standard_plugin_dir(
    root: pathlib.Path,
    *,
    plugin_id: str = "telemetry-echo",
    version: str = "1.0.0",
    entry: str = "plugin.py:create_plugin",
    extra_manifest: dict[str, Any] | None = None,
    code: str = STANDARD_PLUGIN_PY,
) -> pathlib.Path:
    root.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "id": plugin_id,
        "name": f"Telemetry Echo ({plugin_id})",
        "version": version,
        "description": "Real standard-format test plugin for E2E verification.",
        "entry": entry,
        "min_board_version": "0.1.0",
        "tick_interval_s": 5.0,
        "capabilities": ["cards", "events", "actions"],
        "permissions": ["events", "data"],
        "settings_schema": {
            "type": "object",
            "properties": {"prefix": {"type": "string", "default": "echo"}},
        },
    }
    if extra_manifest:
        manifest.update(extra_manifest)
    (root / "plugin.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    (root / "plugin.py").write_text(code, encoding="utf-8")
    return root


def _build_zip_from_dir(src_dir: pathlib.Path, zip_path: pathlib.Path, *, wrap_folder: str = "") -> pathlib.Path:
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(src_dir.rglob("*")):
            if file_path.is_dir():
                continue
            rel = file_path.relative_to(src_dir).as_posix()
            arcname = f"{wrap_folder}/{rel}" if wrap_folder else rel
            zf.write(file_path, arcname=arcname)
    return zip_path


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_json(
    port: int,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    cookie: str = "",
    origin: bool = True,
) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    headers = {"Host": f"127.0.0.1:{port}"}
    if cookie:
        headers["Cookie"] = cookie
    if origin:
        headers["Origin"] = f"http://127.0.0.1:{port}"
    raw = None
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        payload = resp.read().decode("utf-8", errors="replace")
        return resp.status, json.loads(payload) if payload else {}
    finally:
        conn.close()


class ManifestValidationAndSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="board-plug-val-"))
        self.data_dir = self.work / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings_file = self.work / "board-settings.json"
        self.settings_file.write_text(json.dumps({"plugins": {}}), encoding="utf-8")
        self._old_settings, self._old_data = config.SETTINGS_FILE, config.DATA
        config.SETTINGS_FILE, config.DATA = self.settings_file, self.data_dir
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        config.SETTINGS_FILE, config.DATA = self._old_settings, self._old_data
        shutil.rmtree(self.work, ignore_errors=True)

    def test_validate_manifest_accepts_valid_schema_and_rejects_malformed_inputs(self) -> None:
        good = plugins.validate_manifest({
            "id": "sample-plug_1",
            "name": "Sample Plugin",
            "version": "1.2.3-rc.1",
            "description": "Clean test plugin.",
            "entry": "sub/plugin.py:create_plugin",
            "min_board_version": "0.1.0",
            "tick_interval_s": 15,
            "capabilities": ["cards", "events"],
            "permissions": ["data", "events"],
            "settings_schema": {"type": "object", "properties": {}},
        })
        self.assertEqual(good["id"], "sample-plug_1")
        self.assertEqual(good["entry"], "sub/plugin.py:create_plugin")
        self.assertEqual(good["tick_interval_s"], 15.0)

        bad_cases: list[tuple[str, Any]] = [
            ("non-dict", ["not", "a", "dict"]),
            ("bad-id-upper", {"id": "BadId", "name": "X", "version": "1.0.0", "description": "d", "entry": "p.py:f"}),
            ("bad-id-traversal", {"id": "../escape", "name": "X", "version": "1.0.0", "description": "d", "entry": "p.py:f"}),
            ("reserved-ext", {"id": "ext", "name": "X", "version": "1.0.0", "description": "d", "entry": "p.py:f"}),
            ("bad-semver", {"id": "ok", "name": "X", "version": "1.0", "description": "d", "entry": "p.py:f"}),
            ("empty-name", {"id": "ok", "name": "   ", "version": "1.0.0", "description": "d", "entry": "p.py:f"}),
            ("entry-traversal", {"id": "ok", "name": "X", "version": "1.0.0", "description": "d", "entry": "../evil.py:f"}),
            ("entry-abs", {"id": "ok", "name": "X", "version": "1.0.0", "description": "d", "entry": "/etc/evil.py:f"}),
            ("entry-backslash", {"id": "ok", "name": "X", "version": "1.0.0", "description": "d", "entry": r"a\b.py:f"}),
            ("entry-not-py", {"id": "ok", "name": "X", "version": "1.0.0", "description": "d", "entry": "p.txt:f"}),
            ("entry-dunder", {"id": "ok", "name": "X", "version": "1.0.0", "description": "d", "entry": "p.py:__init__"}),
            ("bad-tick-bool", {"id": "ok", "name": "X", "version": "1.0.0", "description": "d", "entry": "p.py:f", "tick_interval_s": True}),
            ("bad-tick-small", {"id": "ok", "name": "X", "version": "1.0.0", "description": "d", "entry": "p.py:f", "tick_interval_s": 0.2}),
            ("bad-schema-type", {"id": "ok", "name": "X", "version": "1.0.0", "description": "d", "entry": "p.py:f", "settings_schema": []}),
            ("bad-min-ver", {"id": "ok", "name": "X", "version": "1.0.0", "description": "d", "entry": "p.py:f", "min_board_version": "abc"}),
            ("bad-perms", {"id": "ok", "name": "X", "version": "1.0.0", "description": "d", "entry": "p.py:f", "permissions": "events"}),
        ]
        for label, payload in bad_cases:
            with self.subTest(case=label):
                with self.assertRaises(ValueError):
                    plugins.validate_manifest(payload)

    def test_zip_install_zip_slip_zip_symlink_and_invalid_manifest_fail_closed(self) -> None:
        reg = plugins.PluginRegistry(data_root=self.data_dir)
        plugins.ensure_builtins_registered(reg)

        # 1. Valid .zip with single top-level directory installs cleanly without mutating sys.path
        src = _write_standard_plugin_dir(self.work / "src-zip-ok", plugin_id="zip-demo", version="1.0.0")
        zip_ok = _build_zip_from_dir(src, self.work / "zip-demo.zip", wrap_folder="zip-demo-v1")
        sys_path_before = list(sys.path)
        installed = plugins.install_plugin(zip_ok, data_dir=self.data_dir, registry=reg)
        self.assertEqual(sys.path, sys_path_before, "install_plugin must never mutate sys.path")
        self.assertEqual(installed["id"], "zip-demo")
        self.assertEqual(installed["plugin"]["source"], "directory")
        self.assertFalse(installed["plugin"]["enabled"], "newly installed plugin must stay disabled by default")

        # Duplicate install fails without force=True, succeeds with force=True while preserving data.json
        with self.assertRaises(FileExistsError):
            plugins.install_plugin(zip_ok, data_dir=self.data_dir, registry=reg)
        data_file = self.data_dir / "plugins" / "zip-demo" / "data.json"
        data_file.write_text(json.dumps({"savedByUser": 99}), encoding="utf-8")
        src_v2 = _write_standard_plugin_dir(self.work / "src-zip-v2", plugin_id="zip-demo", version="1.1.0")
        zip_v2 = _build_zip_from_dir(src_v2, self.work / "zip-demo-v2.zip")
        upgraded = plugins.install_plugin(zip_v2, data_dir=self.data_dir, force=True, registry=reg)
        self.assertEqual(upgraded["manifest"]["version"], "1.1.0")
        self.assertEqual(json.loads(data_file.read_text(encoding="utf-8")), {"savedByUser": 99})

        # 2. Zip-slip traversal rejected before extraction
        zip_slip = self.work / "zip-slip.zip"
        with zipfile.ZipFile(zip_slip, "w") as zf:
            zf.writestr("plugin.json", json.dumps({
                "id": "evil-slip", "name": "Evil", "version": "1.0.0", "description": "bad", "entry": "plugin.py:create_plugin"
            }))
            zf.writestr("../escaped.txt", "pwned")
        with self.assertRaisesRegex(ValueError, "traversal"):
            plugins.install_plugin(zip_slip, data_dir=self.data_dir, registry=reg)
        self.assertFalse((self.data_dir / "plugins" / "escaped.txt").exists())
        self.assertIsNone(reg.get("evil-slip"))

        # 3. Absolute path in zip rejected
        zip_abs = self.work / "zip-abs.zip"
        with zipfile.ZipFile(zip_abs, "w") as zf:
            zf.writestr("/abs/evil.py", "print('bad')")
        with self.assertRaisesRegex(ValueError, "absolute"):
            plugins.install_plugin(zip_abs, data_dir=self.data_dir, registry=reg)

        # 4. Symlink entry inside zip rejected on every platform (even without OS symlink privileges)
        zip_sym = self.work / "zip-symlink.zip"
        with zipfile.ZipFile(zip_sym, "w") as zf:
            zf.writestr("plugin.json", json.dumps({
                "id": "evil-sym", "name": "Sym", "version": "1.0.0", "description": "bad", "entry": "plugin.py:create_plugin"
            }))
            zi = zipfile.ZipInfo("plugin.py")
            zi.create_system = 3  # Unix
            zi.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(zi, "/etc/passwd")
        with self.assertRaisesRegex(ValueError, "symlink"):
            plugins.install_plugin(zip_sym, data_dir=self.data_dir, registry=reg)
        self.assertIsNone(reg.get("evil-sym"))

        # 5. Incompatible min_board_version rejected
        src_future = _write_standard_plugin_dir(
            self.work / "src-future",
            plugin_id="future-plug",
            extra_manifest={"min_board_version": "99.0.0"},
        )
        with self.assertRaisesRegex(ValueError, "requires board"):
            plugins.install_plugin(src_future, data_dir=self.data_dir, registry=reg)

        # 6. Built-in plugin cannot be overwritten or removed
        src_builtin = _write_standard_plugin_dir(self.work / "src-builtin", plugin_id="storage-manager")
        with self.assertRaises(FileExistsError):
            plugins.install_plugin(src_builtin, data_dir=self.data_dir, force=True, registry=reg)
        with self.assertRaisesRegex(ValueError, "built-in"):
            plugins.remove_plugin("storage-manager", data_dir=self.data_dir, registry=reg)

    def test_filesystem_symlink_in_dropin_plugin_is_rejected(self) -> None:
        outside = self.work / "outside.py"
        outside.write_text(STANDARD_PLUGIN_PY, encoding="utf-8")
        plug_dir = self.data_dir / "plugins" / "sym-plug"
        plug_dir.mkdir(parents=True, exist_ok=True)
        (plug_dir / "plugin.json").write_text(json.dumps({
            "id": "sym-plug",
            "name": "Sym Plug",
            "version": "1.0.0",
            "description": "Symlink test",
            "entry": "plugin.py:create_plugin",
        }), encoding="utf-8")
        try:
            os.symlink(outside, plug_dir / "plugin.py")
            os_symlink_created = True
        except (OSError, NotImplementedError):
            os_symlink_created = False

        reg = plugins.PluginRegistry(data_root=self.data_dir)
        if os_symlink_created:
            found = plugins.discover_plugins(reg)
            self.assertEqual(found["added"], [])
            self.assertIn("dir:sym-plug", found["errors"])
            self.assertIn("symbolic link", found["errors"]["dir:sym-plug"])
            self.assertIsNone(reg.get("sym-plug"))
        else:
            # Verify the symlink guard fails closed even on hosts where os.symlink requires elevated privileges.
            from unittest import mock

            (plug_dir / "plugin.py").write_text(STANDARD_PLUGIN_PY, encoding="utf-8")
            real_is_link = plugins._is_link

            def _fake_link(path: pathlib.Path) -> bool:
                return path.name == "plugin.py" or real_is_link(path)

            with mock.patch.object(plugins, "_is_link", side_effect=_fake_link):
                found = plugins.discover_plugins(reg)
                self.assertEqual(found["added"], [])
                self.assertIn("dir:sym-plug", found["errors"])
                self.assertIn("symbolic link", found["errors"]["dir:sym-plug"])
                self.assertIsNone(reg.get("sym-plug"))

    def test_cli_plugin_commands_and_existing_flags(self) -> None:
        # Existing CLI flags still parse cleanly
        parser = cli.build_parser()
        parsed = parser.parse_args(["--port", "7899", "--data", str(self.data_dir), "--no-browser"])
        self.assertEqual((parsed.port, parsed.data, parsed.no_browser, parsed.command), (7899, str(self.data_dir), True, None))

        src = _write_standard_plugin_dir(self.work / "cli-src", plugin_id="cli-demo", version="1.0.0")
        rc_install = cli.main(["plugin", "install", str(src), "--data", str(self.data_dir)])
        self.assertEqual(rc_install, 0)

        # Duplicate install without --force returns exit code 1
        self.assertEqual(cli.main(["plugin", "install", str(src), "--data", str(self.data_dir)]), 1)
        # With --force returns 0
        self.assertEqual(cli.main(["plugin", "install", str(src), "--force", "--data", str(self.data_dir)]), 0)

        # List, enable, disable, remove
        self.assertEqual(cli.main(["plugin", "list", "--data", str(self.data_dir)]), 0)
        self.assertEqual(cli.main(["plugin", "list", "--json", "--data", str(self.data_dir)]), 0)
        self.assertEqual(cli.main(["plugin", "enable", "cli-demo", "--data", str(self.data_dir)]), 0)
        saved = json.loads(self.settings_file.read_text(encoding="utf-8"))
        self.assertIs(saved["plugins"]["cli-demo"]["enabled"], True)

        self.assertEqual(cli.main(["plugin", "disable", "cli-demo", "--data", str(self.data_dir)]), 0)
        saved = json.loads(self.settings_file.read_text(encoding="utf-8"))
        self.assertIs(saved["plugins"]["cli-demo"]["enabled"], False)

        # Refuses removing built-in
        self.assertEqual(cli.main(["plugin", "remove", "storage-manager", "--data", str(self.data_dir)]), 1)
        # Removes drop-in cleanly
        self.assertEqual(cli.main(["plugin", "remove", "cli-demo", "--data", str(self.data_dir)]), 0)
        self.assertFalse((self.data_dir / "plugins" / "cli-demo").exists())
        # Second remove returns 1 (unknown)
        self.assertEqual(cli.main(["plugin", "remove", "cli-demo", "--data", str(self.data_dir)]), 1)


class PluginInstallHttpApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="board-plug-http-inst-"))
        self.data_dir = self.work / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings_file = self.work / "board-settings.json"
        self.settings_file.write_text(json.dumps({"plugins": {}}), encoding="utf-8")
        self._old_settings, self._old_data = config.SETTINGS_FILE, config.DATA
        config.SETTINGS_FILE, config.DATA = self.settings_file, self.data_dir
        self._old_registry, self._old_loaded = plugins.REGISTRY, plugins._builtins_loaded
        plugins.REGISTRY = plugins.PluginRegistry(data_root=self.data_dir)
        plugins.REGISTRY.register(StorageManagerPlugin())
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
        config.SETTINGS_FILE, config.DATA = self._old_settings, self._old_data
        shutil.rmtree(self.work, ignore_errors=True)

    def test_post_api_plugins_install_enforces_auth_csrf_and_returns_card_and_errors(self) -> None:
        self.assertTrue(web.needs_user("/api/plugins/install", {}))
        self.assertNotIn("/api/plugins/install", web.AGENT_PATHS)
        self.assertNotIn("/api/plugins/install", web.RELAY_ACTIONS)

        src = _write_standard_plugin_dir(self.work / "http-plug-src", plugin_id="http-demo", version="1.0.0")
        cookie = f"{web.COOKIE}={config.SESSION}"

        # Unauthenticated -> 403
        st, _ = _http_json(self.port, "POST", "/api/plugins/install", {"source": str(src)}, cookie="", origin=True)
        self.assertEqual(st, 403)

        # Missing Origin (CSRF) -> 403
        st, _ = _http_json(self.port, "POST", "/api/plugins/install", {"source": str(src)}, cookie=cookie, origin=False)
        self.assertEqual(st, 403)

        # Bad payloads -> 400
        self.assertEqual(_http_json(self.port, "POST", "/api/plugins/install", {"source": ""}, cookie=cookie)[0], 400)
        self.assertEqual(_http_json(self.port, "POST", "/api/plugins/install", {"source": str(src), "force": "yes"}, cookie=cookie)[0], 400)
        self.assertEqual(_http_json(self.port, "POST", "/api/plugins/install", {"source": str(self.work / "missing")}, cookie=cookie)[0], 400)

        # Valid install -> 200, disabled by default, returns manifest + plugin + card
        st, body = _http_json(self.port, "POST", "/api/plugins/install", {"source": str(src)}, cookie=cookie)
        self.assertEqual(st, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["id"], "http-demo")
        self.assertEqual(body["manifest"]["version"], "1.0.0")
        self.assertFalse(body["plugin"]["enabled"])
        self.assertEqual(body["card"]["pluginId"], "http-demo")

        # Reinstall without force -> 409 Conflict
        st_dup, dup_body = _http_json(self.port, "POST", "/api/plugins/install", {"source": str(src)}, cookie=cookie)
        self.assertEqual(st_dup, 409)
        self.assertIn("already installed", dup_body["error"])

        # Reinstall with force=True -> 200
        st_force, force_body = _http_json(self.port, "POST", "/api/plugins/install", {"source": str(src), "force": True}, cookie=cookie)
        self.assertEqual(st_force, 200, force_body)
        self.assertTrue(force_body["ok"])


class RealServerStandardPluginE2ETests(unittest.TestCase):
    """Boots a REAL isolated `server.py` subprocess with isolated SQLite `BOARD_DATA` and verifies full restart lifecycle."""

    def setUp(self) -> None:
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="board-plug-live-e2e-"))
        self.data_dir = self.work / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings_file = self.work / "board-settings.json"
        self.settings_file.write_text(json.dumps({"plugins": {}}), encoding="utf-8")
        self.authority_file = self.work / "authority.md"
        self.authority_file.write_text("# Test Authority\n", encoding="utf-8")
        self.policy_file = self.work / "policy.json"
        self.policy_file.write_text(json.dumps({"preset": "strict"}), encoding="utf-8")
        self._procs: list[tuple[subprocess.Popen[bytes], pathlib.Path]] = []
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        for proc, _log in self._procs:
            self._stop_proc(proc)
        shutil.rmtree(self.work, ignore_errors=True)

    @staticmethod
    def _stop_proc(proc: subprocess.Popen[bytes]) -> None:
        if proc.poll() is not None:
            return
        if os.name == "nt":
            # Kill the full process tree so Windows venv launcher stubs also stop their child python.exe.
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            return
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)

    def _start_server(self, port: int, session_token: str) -> tuple[subprocess.Popen[bytes], pathlib.Path]:
        env = {
            **os.environ,
            "BOARD_PORT": str(port),
            "BOARD_DATA": str(self.data_dir),
            "BOARD_SETTINGS": str(self.settings_file),
            "BOARD_AUTHORITY": str(self.authority_file),
            "BOARD_POLICY": str(self.policy_file),
            "BOARD_SESSION": session_token,
            "BOARD_NO_BROWSER": "1",
            "BOARD_DOTENV": "0",
            "BOARD_CLEANUP": "0",
            "BOARD_HOUSEKEEPING": "0",
            "BOARD_ALLOW_OTHER_BRANCH": "1",
            "BOARD_PLUGINS": "1",
        }
        log_path = self.work / f"server-{port}.log"
        log_fh = log_path.open("wb")
        try:
            proc = subprocess.Popen(
                [sys.executable, "-I", str(HERE / "server.py")],
                cwd=str(HERE),
                env=env,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
            )
        finally:
            log_fh.close()
        self._procs.append((proc, log_path))

        deadline = time.monotonic() + 30.0
        last_err = ""
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                out = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
                raise AssertionError(f"server.py exited early ({proc.returncode}):\n{out[-2000:]}")
            try:
                st, health = _http_json(port, "GET", "/api/health", cookie="", origin=False)
                if st == 200 and health:
                    return proc, log_path
            except OSError as exc:
                last_err = f"{type(exc).__name__}: {exc}"
            time.sleep(0.2)
        self._stop_proc(proc)
        out = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
        raise AssertionError(f"server.py did not become healthy on port {port} ({last_err}):\n{out[-2000:]}")

    def test_real_server_discovers_template_and_runs_scoped_storage_cleanup(self) -> None:
        plugins.install_plugin(HERE / "plugins" / "template", data_dir=self.data_dir)
        history = self.work / "history"
        conversations = history / "conversations"
        conversations.mkdir(parents=True)
        old, fresh = conversations / "old.pb", conversations / "fresh.pb"
        old.write_bytes(b"x" * 2048)
        fresh.write_bytes(b"keep")
        past = time.time() - 30 * 86400
        os.utime(old, (past, past))
        self.settings_file.write_text(json.dumps({
            "plugins": {},
            "storage": {"agy_cli_dir": str(history), "agy_cli_cleanup": True, "agy_cli_min_age_days": 14},
        }), encoding="utf-8")

        port, session = _free_port(), secrets.token_hex(24)
        cookie = f"board_session_{port}={session}"
        self._start_server(port, session)
        status, overview = _http_json(port, "GET", "/api/plugins", cookie=cookie)
        self.assertEqual(status, 200, overview)
        entries = {p["id"]: p for p in overview["plugins"]}
        for name, source in (("storage-manager", "builtin"), ("my-plugin", "directory")):
            self.assertEqual(entries[name]["source"], source)
            self.assertFalse(entries[name]["enabled"])
            status, body = _http_json(port, "POST", "/api/plugins/toggle",
                                      {"id": name, "enabled": True}, cookie=cookie)
            self.assertEqual(status, 200, body)
            self.assertTrue(body["plugin"]["running"])

        def action(name: str, verb: str, params: dict[str, Any]) -> dict[str, Any]:
            status, body = _http_json(port, "POST", "/api/plugins/action",
                                      {"id": name, "action": verb, "params": params}, cookie=cookie)
            self.assertEqual(status, 200, body)
            return body["result"]

        self.assertTrue(action("my-plugin", "ping", {})["pong"])
        scope = {"categories": ["agy_cli_history"]}
        preview = action("storage-manager", "cleanup", scope)
        self.assertTrue(preview["dryRun"])
        self.assertEqual(pathlib.Path(preview["discovered"]["agyCliRoot"]), history.resolve())
        self.assertEqual(preview["summary"]["wouldFreeBytes"], 2048)
        self.assertEqual(old.read_bytes(), b"x" * 2048)

        result = action("storage-manager", "cleanup", {**scope, "dry_run": False})
        self.assertFalse(result["dryRun"])
        self.assertEqual(result["failed"], [])
        self.assertEqual([pathlib.Path(item["path"]) for item in result["removed"]], [old.resolve()])
        self.assertEqual(result["freedBytes"], 2048)
        self.assertFalse(old.exists())
        self.assertEqual(fresh.read_bytes(), b"keep")
        self.assertEqual(action("storage-manager", "inventory", scope)["summary"]["eligibleCount"], 0)

    def test_real_server_standard_plugin_install_toggle_action_and_restart_persistence(self) -> None:
        # 1. Build a real 2nd standard-format plugin and install it via CLI `board plugin install` (ZERO .pth hacks!)
        plugin_src = _write_standard_plugin_dir(self.work / "telemetry-echo-src", plugin_id="telemetry-echo", version="1.0.0")
        cli_env = {
            **os.environ,
            "BOARD_DATA": str(self.data_dir),
            "BOARD_SETTINGS": str(self.settings_file),
            "BOARD_DOTENV": "0",
        }
        install_proc = subprocess.run(
            [sys.executable, "-m", "board.cli", "plugin", "install", str(plugin_src)],
            cwd=str(HERE),
            env=cli_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(install_proc.returncode, 0, install_proc.stderr + install_proc.stdout)
        self.assertIn("telemetry-echo", install_proc.stdout)
        self.assertTrue((self.data_dir / "plugins" / "telemetry-echo" / "plugin.json").is_file())
        self.assertTrue((self.data_dir / "plugins" / "telemetry-echo" / "plugin.py").is_file())

        # Verify `board plugin list` sees both storage-manager and telemetry-echo (disabled)
        list_proc = subprocess.run(
            [sys.executable, "-m", "board.cli", "plugin", "list", "--json"],
            cwd=str(HERE),
            env=cli_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(list_proc.returncode, 0, list_proc.stderr)
        listed = {p["id"]: p for p in json.loads(list_proc.stdout)["plugins"]}
        self.assertIn("storage-manager", listed)
        self.assertIn("telemetry-echo", listed)
        self.assertFalse(listed["telemetry-echo"]["enabled"])

        # 2. Boot REAL server.py #1 on isolated SQLite BOARD_DATA
        port1 = _free_port()
        session = "e2e-plugin-session-token-12345"
        cookie1 = f"board_session_{port1}={session}"
        proc1, _log1 = self._start_server(port1, session)
        self.assertTrue((self.data_dir / "board.db").is_file(), "server.py must initialize isolated SQLite board.db")

        # 3. Auto-discovered in GET /api/plugins (disabled by default)
        st, overview = _http_json(port1, "GET", "/api/plugins", cookie=cookie1)
        self.assertEqual(st, 200, overview)
        by_id = {p["id"]: p for p in overview["plugins"]}
        self.assertIn("storage-manager", by_id)
        self.assertIn("telemetry-echo", by_id)
        self.assertEqual(by_id["telemetry-echo"]["source"], "directory")
        self.assertFalse(by_id["telemetry-echo"]["enabled"])
        self.assertFalse(by_id["telemetry-echo"]["running"])

        # 4. Action on disabled plugin returns HTTP 409
        st_dis, dis_body = _http_json(
            port1,
            "POST",
            "/api/plugins/action",
            {"id": "telemetry-echo", "action": "echo_and_emit", "params": {"message": "blocked"}},
            cookie=cookie1,
        )
        self.assertEqual(st_dis, 409, dis_body)
        self.assertIn("disabled", dis_body["error"])

        # 5. Enable via POST /api/plugins/toggle (HTTP 200) -> start() fires
        st_on, on_body = _http_json(
            port1,
            "POST",
            "/api/plugins/toggle",
            {"id": "telemetry-echo", "enabled": True},
            cookie=cookie1,
        )
        self.assertEqual(st_on, 200, on_body)
        self.assertTrue(on_body["plugin"]["enabled"])
        self.assertTrue(on_body["plugin"]["running"])
        self.assertEqual(on_body["plugin"]["status"]["startCount"], 1)
        self.assertTrue(on_body["plugin"]["status"]["active"])

        # 6. Custom action via POST /api/plugins/action (HTTP 200) & ctx.emit_event
        st_act, act_body = _http_json(
            port1,
            "POST",
            "/api/plugins/action",
            {"id": "telemetry-echo", "action": "echo_and_emit", "params": {"message": "hello-live-1"}},
            cookie=cookie1,
        )
        self.assertEqual(st_act, 200, act_body)
        self.assertTrue(act_body["ok"])
        self.assertEqual(act_body["result"]["echo"], "hello-live-1")
        self.assertTrue(act_body["result"]["emitted"])
        self.assertEqual(act_body["result"]["actionCount"], 1)
        pid1 = act_body["result"]["pid"]
        self.assertNotEqual(pid1, os.getpid(), "plugin must execute inside the real server.py subprocess")

        # 7. Disable via POST /api/plugins/toggle (HTTP 200) -> stop() fires & subsequent action returns HTTP 409
        st_off, off_body = _http_json(
            port1,
            "POST",
            "/api/plugins/toggle",
            {"id": "telemetry-echo", "enabled": False},
            cookie=cookie1,
        )
        self.assertEqual(st_off, 200, off_body)
        self.assertFalse(off_body["plugin"]["enabled"])
        self.assertFalse(off_body["plugin"]["running"])
        self.assertEqual(off_body["plugin"]["status"]["stopCount"], 1)
        self.assertFalse(off_body["plugin"]["status"]["active"])

        st_blocked, _ = _http_json(
            port1,
            "POST",
            "/api/plugins/action",
            {"id": "telemetry-echo", "action": "echo_and_emit", "params": {"message": "should-fail"}},
            cookie=cookie1,
        )
        self.assertEqual(st_blocked, 409)

        # 8. Re-enable, terminate server #1, and restart REAL server.py #2 on the SAME BOARD_DATA
        st_re_on, re_on_body = _http_json(
            port1,
            "POST",
            "/api/plugins/toggle",
            {"id": "telemetry-echo", "enabled": True},
            cookie=cookie1,
        )
        self.assertEqual(st_re_on, 200, re_on_body)
        self.assertEqual(re_on_body["plugin"]["status"]["startCount"], 2)

        self._stop_proc(proc1)

        port2 = _free_port()
        cookie2 = f"board_session_{port2}={session}"
        proc2, _log2 = self._start_server(port2, session)

        # 9. Confirm plugin auto-discovered, remains enabled & running across restart, and start() fired in server #2
        st2, one2 = _http_json(port2, "GET", "/api/plugins?id=telemetry-echo", cookie=cookie2)
        self.assertEqual(st2, 200, one2)
        plug2 = one2["plugin"]
        self.assertEqual(plug2["source"], "directory")
        self.assertTrue(plug2["enabled"])
        self.assertTrue(plug2["running"])
        self.assertEqual(plug2["status"]["startCount"], 3)
        pid2 = plug2["status"]["pid"]
        self.assertNotEqual(pid2, pid1, "restarted server.py must run in a fresh process")
        self.assertNotEqual(pid2, os.getpid())

        # 10. Custom action returns HTTP 200 on restarted server
        st_act2, act_body2 = _http_json(
            port2,
            "POST",
            "/api/plugins/action",
            {"id": "telemetry-echo", "action": "echo_and_emit", "params": {"message": "hello-after-restart"}},
            cookie=cookie2,
        )
        self.assertEqual(st_act2, 200, act_body2)
        self.assertEqual(act_body2["result"]["echo"], "hello-after-restart")
        self.assertEqual(act_body2["result"]["pid"], pid2)
        self.assertEqual(act_body2["result"]["actionCount"], 2)

        # 11. Stop server #2 and verify `board plugin remove` removes the drop-in cleanly
        self._stop_proc(proc2)
        rm_proc = subprocess.run(
            [sys.executable, "-m", "board.cli", "plugin", "remove", "telemetry-echo"],
            cwd=str(HERE),
            env=cli_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(rm_proc.returncode, 0, rm_proc.stderr + rm_proc.stdout)
        self.assertFalse((self.data_dir / "plugins" / "telemetry-echo").exists())


if __name__ == "__main__":
    unittest.main()


def test_plugin_controls_validate_and_preserve_private_settings(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(config, "SETTINGS_FILE", path)
    path.write_text(json.dumps({"plugins": {"demo": {"internal": 42, "enabled": True}}}))
    registry = plugins.PluginRegistry(data_root=tmp_path)
    plugin = plugins.BasePlugin()
    plugin.manifest = plugins.PluginManifest(
        id="demo", name="Demo", version="1", description="Demo",
        settings_schema={"properties": {"count": {"type": "integer", "minimum": 1, "default": 2}}},
    )
    registry.register(plugin)
    assert registry.configure("demo", None) == {"count": 2}
    for change in ({"enabled": False}, {"count": True}, {"count": 0}, {"internal": 0}):
        with unittest.TestCase().assertRaises(ValueError):
            registry.configure("demo", change)
    assert registry.configure("demo", {"count": 3}) == {"count": 3}
    assert json.loads(path.read_text())["plugins"]["demo"] == {"internal": 42, "enabled": True, "count": 3}
