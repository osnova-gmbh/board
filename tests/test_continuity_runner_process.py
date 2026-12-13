"""The cloud runner as a real process, against the stand-in Claude CLI (tests/fixtures/continuity/fake_claude.py) with
the account out: it must end the run with the limit notice, at the send and in the middle of a session, and the board
must read that ending as the account's limit (continuity.classify). This guards on every push what the end-to-end check
(tests/continuity_e2e.py, Windows, real Pi, not in CI) proves by hand. Run:  python -I tests\\test_continuity_runner_process.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-runner-process-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import config, continuity
assert config.DATA == TMP / "data", "tests must never touch the real data folder"

sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
import stand_in
NOTICE = "You've hit your 5-hour limit · resets 4:30am (Europe/Berlin)"


class CloudRunnerAtTheLimit(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="run-", dir=TMP))
        self.claude = stand_in.make_claude(self.dir / "bin")
        if not self.claude:
            self.skipTest("no stand-in Claude program here (Windows without pip: no launcher to make an exe from)")
        self.ctl = self.dir / "ctl.json"

    def run_runner(self, session, text, limit_from, poll=2):
        self.ctl.write_text(json.dumps({"dir": str(self.dir / "fake"), "notice": NOTICE, "limit_from": limit_from,
                                        "limit_until": time.time() + 3600}), encoding="utf-8")
        cfg = {"claude": str(self.claude), "name": "n", "repos": ["https://github.com/o/r"], "model": "m", "env_id": "e",
               "text": text, "session": session, "poll": poll, "end_on_limit": True}
        (self.dir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        p = subprocess.run([sys.executable, "-I", str(HERE / "cloud_runner.py"), str(self.dir / "run.json")],
                           capture_output=True, text=True, timeout=90, env=dict(os.environ, FAKE_CLAUDE_CTL=str(self.ctl)))
        return [json.loads(x) for x in p.stdout.splitlines() if x.startswith("{")]

    def assert_ends_at_the_limit(self, events):
        end = events[-1]
        self.assertEqual((end["type"], end["is_error"]), ("result", True))
        self.assertIn("hit your 5-hour limit", end["result"])
        got = continuity.classify("cloud", end["result"])
        self.assertEqual(got.get("kind"), "limit", end["result"])

    def test_at_the_message_the_run_ends_with_the_notice(self):
        events = self.run_runner("session_abc", "do the work", limit_from=time.time() - 5)
        self.assert_ends_at_the_limit(events)

    def test_in_the_middle_of_a_session_the_run_ends_with_the_notice(self):
        """The account runs out after the message went in: every read fails, and the run ends instead of waiting."""
        events = self.run_runner("session_abc", "do the work FAKE-SLOW 120", limit_from=time.time() + 3)
        self.assertTrue(any(e.get("type") == "board.unread" for e in events), "the reads failed on the notice")
        self.assert_ends_at_the_limit(events)


if __name__ == "__main__":
    unittest.main()
