"""Serve the real hardware endpoint over loopback with isolated Board data."""
from contextlib import closing
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest

from provider_environment import isolate_provider_discovery
from test_real_http_lifecycle import BoardCase

ROOT = Path(__file__).resolve().parents[1]


class SystemHealthHTTP(BoardCase):
    def enable_health(self):
        from board import plugins
        self.addCleanup(plugins.stop_all)
        self.api("plugins/toggle", {"id": "system-health", "enabled": True})

    def first_reading(self):
        # A slow first sample (PowerShell on a busy PC) finishes in the background after the plugin starts
        deadline = time.monotonic() + 30
        while not (report := self.api("health/system")).get("sampled_at"):
            self.assertLess(time.monotonic(), deadline, report)
            time.sleep(0.2)
        return report

    def test_hardware_report_and_settings_reload(self):
        self.start_server()
        self.enable_health()
        first = self.first_reading()
        self.assertGreater(first["disk_free_mb"], 0)
        self.assertGreaterEqual(first["cpu_count"], 1)
        self.assertFalse(first["stale"])
        self.assertIn("unavailable", first)
        self.assertIn("state", first["guard"])
        self.web.config.SETTINGS_FILE.write_text(json.dumps({"health_guard": {"min_ram_free_mb": 999999999}}))
        second = self.api("health/system?cached=1")
        self.assertEqual(second["guard"]["thresholds"]["min_ram_free_mb"], 999999999)
        if second["ram_free_mb"] is not None:
            self.assertEqual(second["guard"]["state"], "pause")
            self.assertEqual(second["admission"]["state"], "pause")
        self.assertEqual(first["sampled_at"], second["sampled_at"])

    def test_system_health_keeps_browser_authentication(self):
        self.start_server()
        self.request("/api/health/system", auth=False, expected=401)
        self.enable_health()
        self.api("health/system")


class FleetWorkerProtection(unittest.TestCase):
    """A real Board process in fleet mode: its hardware protection samples on the scheduler and holds local work, while
    an optional plugin that is switched on stays off, as fleet mode keeps housekeeping off."""

    def get(self, path, cookie=""):
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=20)) as client:
            client.request("GET", path, headers={"Cookie": cookie} if cookie else {})
            response = client.getresponse()
            return response.status, response.getheader("Set-Cookie") or "", response.read()

    def test_fleet_worker_samples_and_holds_local_work(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="board-fleet-health-")))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        env = {key: value for key, value in os.environ.items() if not key.startswith("BOARD_")}
        isolate_provider_discovery(env, data)
        env.update(BOARD_PORT=str(self.port), BOARD_DATA=str(data), BOARD_SETTINGS=str(data / "settings.json"),
                   BOARD_AUTHORITY=str(data / "authority.md"), BOARD_POLICY=str(data / "policy.json"),
                   BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0", BOARD_NO_BROWSER="1", BOARD_DOTENV="0",
                   BOARD_FLEET_MODE="1", BOARD_PLUGINS="1")
        (data / "settings.json").write_text(json.dumps({
            "ci_watch": False, "settle_routine": False, "health_guard": {"min_ram_free_mb": 999999999},
            "plugins": {"storage-manager": {"enabled": True}}}), encoding="utf-8")
        (data / "policy.json").write_text(json.dumps({"preset": "strict"}), encoding="utf-8")
        log = data / "server.log"
        with log.open("wb") as out, subprocess.Popen([sys.executable, "-I", "server.py"], cwd=ROOT, env=env,
                                                     stdout=out, stderr=subprocess.STDOUT) as proc:
            try:
                deadline = time.monotonic() + 60
                while True:
                    self.assertIsNone(proc.poll(), log.read_text(errors="replace"))
                    self.assertLess(time.monotonic(), deadline, log.read_text(errors="replace"))
                    try:
                        if self.get("/api/health")[0] == 200:
                            break
                    except (OSError, HTTPException):
                        pass
                    time.sleep(0.1)
                status, cookie, _ = self.get("/login")
                self.assertEqual(status, 303)
                cookie = cookie.split(";", 1)[0]
                # The scheduler's own rounds tick the plugin; nothing here asks it to sample.
                deadline = time.monotonic() + 60
                while True:
                    status, _, body = self.get("/api/plugins?id=system-health", cookie)
                    self.assertEqual(status, 200, body[:300])
                    plugin = json.loads(body)["plugin"]
                    if plugin["tickCount"] >= 1:
                        break
                    self.assertLess(time.monotonic(), deadline, (plugin, log.read_text(errors="replace")))
                    time.sleep(0.5)
                self.assertTrue(plugin["running"], plugin)
                self.assertEqual(plugin["lastError"], "")
                status, _, body = self.get("/api/health/system", cookie)
                report = json.loads(body)
                self.assertTrue(report["running"] and not report["stale"], report)
                if report["ram_free_mb"] is not None:
                    self.assertEqual(report["admission"]["state"], "pause", report)
                    self.assertIn("free RAM", report["admission"]["reason"])
                status, _, body = self.get("/api/plugins?id=storage-manager", cookie)
                storage = json.loads(body)["plugin"]
                self.assertTrue(storage["enabled"] and not storage["running"], storage)
                self.assertEqual(storage["tickCount"], 0)
                self.assertIn("hardware protection stays on", log.read_text(errors="replace"))
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
