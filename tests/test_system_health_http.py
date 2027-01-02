"""Serve the real hardware endpoint over loopback with isolated Board data."""
import json

from test_real_http_lifecycle import BoardCase


class SystemHealthHTTP(BoardCase):
    def enable_health(self):
        from board import plugins
        self.addCleanup(plugins.stop_all)
        self.api("plugins/toggle", {"id": "system-health", "enabled": True})

    def test_hardware_report_and_settings_reload(self):
        self.start_server()
        self.enable_health()
        first = self.api("health/system")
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
        self.assertEqual(first["sampled_at"], second["sampled_at"])

    def test_system_health_keeps_browser_authentication(self):
        self.start_server()
        self.request("/api/health/system", auth=False, expected=401)
        self.enable_health()
        self.api("health/system")
