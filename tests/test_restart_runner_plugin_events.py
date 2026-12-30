"""Regressions found by the live-VM runs: a surviving fixture-agent runner across a restart, plugin events,
plugin shutdown on SIGTERM, compaction telemetry on /api/usage and the helper environment."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-restart-events-test-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
os.environ["BOARD_SETTINGS"] = str(TMP / "board-settings.json")
os.environ["BOARD_DOTENV"] = "0"
(TMP / "data").mkdir(parents=True, exist_ok=True)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

sys.path.insert(0, str(HERE / "tests"))
from http_board import HTTPBoard
from board import app, events, plugins, session_attach, store
from board.engines import claude as claude_engine

assert str(TMP) in str(store.config.DATA), "tests must never touch the real data folder"

SEED = r"""
import json, sys
from board import store
store.state["threads"]["T1"] = {"id": "T1", "engine": sys.argv[1], "runner": True, "runnerEngine": sys.argv[1],
                                "steerDir": "steer-folder", "status": "need"}
store.flush()
"""
LOAD = r"""
import json
from board import store
t = store.state["threads"]["T1"]
print(json.dumps({"runner": t.get("runner"), "steerDir": t.get("steerDir")}))
"""


def _run(code: str, data: pathlib.Path, *args: str) -> str:
    env = {**os.environ, "BOARD_DATA": str(data), "BOARD_SETTINGS": str(data / "s.json"), "BOARD_DOTENV": "0"}
    r = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(HERE)!r})\n{code}", *args],
                       capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""


class RestartKeepsRunner(unittest.TestCase):
    def reload(self, engine: str) -> dict:
        data = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        _run(SEED, data, engine)
        return json.loads(_run(LOAD, data))

    def test_fixture_agent_runner_survives_a_restart(self):
        self.assertEqual(self.reload("fixture-agent"), {"runner": True, "steerDir": "steer-folder"})

    def test_a_runner_of_another_engine_is_still_dropped(self):
        data = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        _run(SEED.replace('"runnerEngine": sys.argv[1]', '"runnerEngine": "codex"'), data, "claude")
        self.assertEqual(json.loads(_run(LOAD, data)), {"runner": False, "steerDir": None})

    def test_attach_descriptor_takes_a_fixture_agent_thread(self):
        d = session_attach.attach_descriptor("fixture-agent", "T2594-ab12cd34", "/srv/x")
        self.assertEqual(d["engine"], "fixture-agent")
        with self.assertRaises(ValueError):
            session_attach.check_session_id("fixture-agent", "../evil")


class PluginEvents(unittest.TestCase):
    def test_a_plugin_event_is_recorded(self):
        ctx = plugins.PluginContext("demo-plugin") if hasattr(plugins, "PluginContext") else None
        self.assertIsNotNone(ctx)
        before = len(events.events_box()["pending"])
        self.assertTrue(ctx.emit_event("alert", "disk is filling"))
        pending = events.events_box()["pending"]
        self.assertEqual(len(pending), before + 1)
        self.assertEqual(pending[-1]["decision"], "plugin:demo-plugin:alert")

    def test_malformed_plugin_kinds_and_orch_are_refused(self):
        for kind in ("plugin::x", "plugin:a:", "plugin:a b:x", "plugin:a:x\ny", "plugin:" + "a" * 80 + ":x", "bogus"):
            self.assertFalse(events.record_event("BOARD", kind, "x"), kind)
        self.assertFalse(events.record_event("ORCH", "plugin:demo:alert", "x"))


class GracefulExit(unittest.TestCase):
    def test_sigterm_handler_stops_plugins_and_exits(self):
        with mock.patch.object(plugins, "stop_all") as stop:
            with self.assertRaises(SystemExit):
                app._terminate(15, None)
        stop.assert_called_once()

    def test_a_failing_plugin_stop_does_not_block_exit(self):
        with mock.patch.object(plugins, "stop_all", side_effect=RuntimeError("boom")):
            with self.assertRaises(SystemExit):
                app._terminate(15, None)


class CompactionTelemetry(unittest.TestCase):
    def test_helper_env_drops_the_window_when_mode_is_off(self):
        seen: dict = {}

        def fake_run(args, **kw):
            seen.update(kw["env"])
            return subprocess.CompletedProcess(args, 0, stdout="{}", stderr="")

        with mock.patch.dict(os.environ, {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "300000"}), \
                mock.patch.object(claude_engine.config, "clean_env", return_value=dict(os.environ)), \
                mock.patch.object(claude_engine.subprocess, "run", fake_run):
            claude_engine.Claude().ask("hi", str(TMP))
        self.assertNotIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW", seen)


class UsageRoute(HTTPBoard):
    def test_usage_route_carries_compaction_next_to_the_engines(self):
        u = json.loads(self.request("/api/usage")[1])
        self.assertIsInstance(u.get("compaction"), dict)
        self.assertIn("engines", u)


if __name__ == "__main__":
    unittest.main()
