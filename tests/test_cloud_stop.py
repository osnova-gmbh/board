"""Stopping a Claude cloud thread sends the stop into its claude.ai session at once, through a real `claude` process."""
import json
import os
import pathlib
import stat
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
DATA = pathlib.Path(tempfile.mkdtemp(prefix="board-cloud-stop-"))
os.environ["BOARD_DATA"] = str(DATA)
sys.path.insert(0, str(ROOT))
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]
from board import cloud, config, runs, store

assert config.DATA == DATA, "tests must never touch the real data folder"

FAKE = '''import json, pathlib, sys
pathlib.Path(sys.argv[1]).write_text(json.dumps(sys.argv[2:]), encoding="utf-8")
print(json.dumps({"ok": True}))
'''


class CloudStop(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="fake-claude-", dir=DATA))
        self.calls = self.dir / "calls.json"
        script = self.dir / "fake_claude.py"
        script.write_text(FAKE, encoding="utf-8")
        if os.name == "nt":
            launcher = self.dir / "claude.cmd"
            launcher.write_text(f'@"{sys.executable}" "{script}" "{self.calls}" %*\r\n', encoding="utf-8")
        else:
            launcher = self.dir / "claude"
            launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "{self.calls}" "$@"\n', encoding="utf-8")
            launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
        self.saved = (config.CLAUDE, dict(store.state["threads"]), list(store.state["messages"]))
        config.CLAUDE = str(launcher)
        self.addCleanup(self.restore)

    def restore(self):
        config.CLAUDE = self.saved[0]
        store.state["threads"] = self.saved[1]
        store.state["messages"] = self.saved[2]

    def thread(self, **extra):
        t = {"id": "T1", "title": "cloud work", "cwd": str(ROOT), "status": "working", "run": "running", "cloud": True,
             "cloudProvider": "claude", "engine": "claude", "cloudSid": "session_01TESTSTOP", **extra}
        store.state["threads"] = {"T1": t}
        store.state["messages"] = [{"id": "m1", "thread": "T1", "state": "running", "text": "build it", "at": store.now()}]
        return t

    def wait_for_call(self):
        deadline = time.time() + 60
        while time.time() < deadline and not self.calls.exists():
            time.sleep(0.1)
        self.assertTrue(self.calls.exists(), "the stop never reached a claude process")
        return json.loads(self.calls.read_text(encoding="utf-8"))

    def decisions(self, session):
        """The cloud-stop lines of this test's session: the stop is logged by its own thread after the send, and
        earlier tests of this file log lines for other sessions in the same decision log."""
        deadline = time.time() + 30
        while time.time() < deadline:
            rows = [d for d in store.recent_decisions("T1", n=50)
                    if d.get("decision") == "cloud-stop" and d.get("session") == session]
            if rows:
                return rows
            time.sleep(0.1)
        return []

    def test_a_running_claude_cloud_turn_gets_the_stop_in_its_session_at_once(self):
        self.thread()
        runs.stop_run("T1", by="supervisor:claude-desktop")
        args = self.wait_for_call()
        self.assertEqual(args[0], "-p")
        self.assertEqual(args[1], cloud.STOP_ORDER)
        self.assertEqual(args[2:4], ["--cloud", "session_01TESTSTOP"])
        rows = self.decisions("session_01TESTSTOP")
        self.assertTrue(rows and rows[-1]["sent"], rows)
        self.assertEqual(rows[-1]["source"], "supervisor:claude-desktop")
        self.assertEqual(store.state["messages"][0]["state"], "stopped")

    def test_an_idle_cloud_thread_or_one_without_a_session_sends_nothing(self):
        self.thread(run="idle")
        store.state["messages"] = []
        runs.stop_run("T1")
        self.thread(cloudSid="")
        runs.stop_run("T1")
        time.sleep(1.5)
        self.assertFalse(self.calls.exists())

    def test_a_refused_send_is_recorded_as_not_reached(self):
        (self.dir / "fake_claude.py").write_text(
            'import json, sys\nprint(json.dumps({"ok": False, "error": "cloud session is archived"}))\n', encoding="utf-8")
        self.assertFalse(cloud.stop_session("T1", "session_01GONE", "user"))
        rows = self.decisions("session_01GONE")
        self.assertTrue(rows and not rows[-1]["sent"], rows)
        self.assertIn("did not reach", rows[-1]["message"])


if __name__ == "__main__":
    unittest.main()
