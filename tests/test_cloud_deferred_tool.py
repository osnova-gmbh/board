"""Claude Code may defer RemoteTrigger (no schema until ToolSearch loads it): the board's helper must still make its call."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-cloud-deferred-"))
sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
import stand_in


class DeferredRemoteTrigger(unittest.TestCase):
    def test_a_new_cloud_session_starts_when_remote_trigger_is_a_deferred_tool(self):
        run = pathlib.Path(tempfile.mkdtemp(prefix="run-", dir=TMP))
        claude = stand_in.make_claude(run / "bin")
        ctl = run / "ctl.json"
        ctl.write_text(json.dumps({"dir": str(run / "fake"), "deferred": True}), encoding="utf-8")
        cfg = {"claude": str(claude), "name": "n", "repos": ["https://github.com/o/r"], "model": "m", "env_id": "e",
               "text": "say ready", "poll": 1}
        (run / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        p = subprocess.run([sys.executable, "-I", str(HERE / "board" / "runners" / "cloud_runner.py"), str(run / "run.json")],
                           capture_output=True, text=True, encoding="utf-8", timeout=180,
                           env=dict(os.environ, FAKE_CLAUDE_CTL=str(ctl), BOARD_CLOUD_SEND_RETRY_S="0.2"))
        events = [json.loads(x) for x in p.stdout.splitlines() if x.startswith("{")]
        self.assertNotIn("RemoteTrigger call was not made", p.stdout)
        started = [e for e in events if e.get("type") == "board.cloud"]
        self.assertEqual(len(started), 1, p.stdout[-2000:] + p.stderr[-2000:])
        self.assertTrue(started[0]["session"].startswith("session_"))


if __name__ == "__main__":
    unittest.main()
