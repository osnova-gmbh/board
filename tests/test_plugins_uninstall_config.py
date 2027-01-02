"""Uninstalling and configuring plugins: the guards behind POST /api/plugins/uninstall and /api/plugins/config."""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-plugins-uc-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
os.environ["BOARD_SETTINGS"] = str(TMP / "board-settings.json")
os.environ["BOARD_DOTENV"] = "0"
(TMP / "data").mkdir(parents=True, exist_ok=True)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import config, plugins

assert config.DATA == TMP / "data"


class UninstallConfigureTests(unittest.TestCase):
    def test_builtin_cannot_be_uninstalled_and_unknown_ids_are_unknown(self):
        plugins.ensure_builtins_registered()
        builtin = plugins.REGISTRY.list_ids()[0]
        with self.assertRaises(ValueError):
            plugins.uninstall_plugin(builtin)
        with self.assertRaises(KeyError):
            plugins.uninstall_plugin("no-such-plugin")
        with self.assertRaises(ValueError):
            plugins.uninstall_plugin("../escape")

    def test_install_configure_uninstall_round_trip(self):
        src = HERE / "plugins" / "template"
        res = plugins.install_plugin(src)
        pid = res["id"]
        folder = config.DATA / "plugins" / pid
        self.assertTrue(folder.is_dir())
        info = plugins.configure_plugin(pid, {"label": "hi"})
        self.assertEqual(info["settings"], {"label": "hi"})
        self.assertTrue(plugins._matches_schema_type(3, "integer") and not plugins._matches_schema_type("3", "integer"))
        self.assertTrue(plugins._matches_schema_type(True, "boolean") and not plugins._matches_schema_type(1, "boolean"))
        for text in ("0012", "false", "1e3", " 7"):                  # a string setting keeps exactly what was typed
            self.assertEqual(plugins.configure_plugin(pid, {"label": text})["settings"], {"label": text})
            saved_now = json.loads(config.SETTINGS_FILE.read_text(encoding="utf-8"))
            self.assertEqual(saved_now["plugins"][pid]["label"], text)
        for wrong in (12, False, 1.5):                               # and a value of another type is refused
            with self.assertRaises(ValueError):
                plugins.configure_plugin(pid, {"label": wrong})
        with self.assertRaises(ValueError):
            plugins.configure_plugin(pid, {"not-declared": 1})
        with self.assertRaises(ValueError):
            plugins.configure_plugin(pid, {"enabled": True})
        with self.assertRaises(ValueError):
            plugins.configure_plugin(pid, {"label": {"nested": 1}})
        with self.assertRaises(KeyError):
            plugins.configure_plugin("no-such-plugin", {"label": "x"})
        self.assertEqual(plugins.uninstall_plugin(pid), {"id": pid, "removed": True, "settingsCleared": True})
        self.assertFalse(folder.exists())
        self.assertIsNone(plugins.REGISTRY.get(pid))
        saved = json.loads(config.SETTINGS_FILE.read_text(encoding="utf-8"))
        self.assertNotIn(pid, saved.get("plugins", {}))

    def test_failed_settings_cleanup_is_reported_and_a_second_uninstall_finishes_it(self):
        res = plugins.install_plugin(HERE / "plugins" / "template", force=True)
        pid = res["id"]
        folder = config.DATA / "plugins" / pid
        plugins.configure_plugin(pid, {"label": "keep"})
        good = config.SETTINGS_FILE.read_text(encoding="utf-8")
        config.SETTINGS_FILE.write_text("{ not json", encoding="utf-8")     # the settings file cannot be read
        try:
            out = plugins.uninstall_plugin(pid)
        finally:
            config.SETTINGS_FILE.write_text(good, encoding="utf-8")
        self.assertTrue(out["removed"])
        self.assertFalse(out["settingsCleared"])
        self.assertIn("could not be read", out["settingsError"])
        self.assertFalse(folder.exists())
        self.assertIsNone(plugins.REGISTRY.get(pid))
        self.assertIn(pid, json.loads(config.SETTINGS_FILE.read_text(encoding="utf-8"))["plugins"])
        # retry: the folder is gone, the leftover settings entry is what is removed now
        self.assertEqual(plugins.uninstall_plugin(pid), {"id": pid, "removed": True, "settingsCleared": True})
        self.assertNotIn(pid, json.loads(config.SETTINGS_FILE.read_text(encoding="utf-8")).get("plugins", {}))
        with self.assertRaises(KeyError):                                  # and then the id is unknown
            plugins.uninstall_plugin(pid)


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
