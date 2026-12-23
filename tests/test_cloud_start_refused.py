"""A session whose sandbox the cloud refused ("Too many tasks at once") never gets the task: a new one is made once the
board's launch queue lets it go (tests/test_cloud_launch_queue.py), and no 429-style rate limit holds the other runs."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-cloud-refused-"))
sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
import stand_in

FAST = {"BOARD_CLOUD_SEND_RETRY_S": "0.2", "BOARD_CLOUD_START_POLL_S": "0.5", "BOARD_CLOUD_READY_POLL_S": "0.5",
        "BOARD_CLOUD_BUSY_WAIT_S": "2", "BOARD_CLOUD_WAIT_REPORT_S": "1"}


class RefusedSandbox(unittest.TestCase):
    def test_a_refused_new_session_is_replaced_and_the_task_goes_only_into_the_working_one(self):
        run = pathlib.Path(tempfile.mkdtemp(prefix="run-", dir=TMP))
        claude = stand_in.make_claude(run / "bin")
        ctl = run / "ctl.json"
        ctl.write_text(json.dumps({"dir": str(run / "fake"), "busy_creates": 1}), encoding="utf-8")
        launch = run / "cloud-launches.json"
        cfg = {"claude": str(claude), "name": "n", "repos": ["https://github.com/o/r"], "model": "m", "env_id": "e",
               "text": "say ready", "poll": 1, "launch_file": str(launch)}
        (run / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        p = subprocess.run([sys.executable, "-I", str(HERE / "board" / "runners" / "cloud_runner.py"), str(run / "run.json")],
                           capture_output=True, text=True, encoding="utf-8", timeout=240,
                           env=dict(os.environ, FAKE_CLAUDE_CTL=str(ctl), **FAST))
        out = p.stdout
        events = [json.loads(x) for x in out.splitlines() if x.startswith("{")]
        self.assertEqual((run / "fake" / "creates.txt").read_text(), "2", out[-2000:] + p.stderr[-2000:])
        retries = [e for e in events if e["type"] == "board.retry"]
        self.assertEqual([(e["failure"], e["attempt"]) for e in retries], [("session-refused", 1)])
        self.assertNotIn("is archived", out)
        started = [e["session"] for e in events if e.get("type") == "board.cloud"]
        self.assertEqual(len(started), 1, out[-2000:])
        sends = [json.loads(x) for x in (run / "fake" / "calls.jsonl").read_text(encoding="utf-8").splitlines()
                 if '"cloud-send"' in x] if (run / "fake" / "calls.jsonl").exists() else []
        self.assertTrue(sends, "the task never went into a session")
        self.assertEqual({s.get("session") for s in sends}, {started[0]})
        self.assertTrue(any(e.get("type") == "board.waiting" and e.get("why") == "too many tasks" for e in events))
        # the wait was this run's own: the board's other runs may still create sessions at once
        self.assertEqual(json.loads(launch.read_text(encoding="utf-8")).get("limited", 0), 0)
        # the refused trigger is switched off, so the cloud never fires it again; the working one stays as it is
        refused, working = (run / "fake" / "triggers.txt").read_text(encoding="utf-8").split()
        updates = [json.loads(x) for x in (run / "fake" / "updates.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(updates, [{"trigger": refused, "body": {"enabled": False}}])
        self.assertNotIn(working, [u["trigger"] for u in updates])
        self.assertIn(f"the cloud task {refused} is switched off (refused)", out)

    def test_replacement_runner_does_not_repeat_spent_session_attempts(self):
        run = pathlib.Path(tempfile.mkdtemp(prefix="resume-", dir=TMP))
        claude = stand_in.make_claude(run / "bin")
        ctl = run / "ctl.json"
        ctl.write_text(json.dumps({"dir": str(run / "fake"), "busy_creates": 1}), encoding="utf-8")
        settings = run / "settings.json"
        # The attempts are this test's subject: the overflow to Codex cloud (cloudoverflow.allowed) would end the run at
        # the first busy refusal wherever a Codex CLI is installed, so the result depended on the machine, not the code.
        settings.write_text(json.dumps({"cloud_helper": False, "cloud_overflow": False}), encoding="utf-8")
        # A Codex cloud client stands ready on every machine here, as on a PC that has one installed: without the
        # setting above the first busy refusal ends the run as an overflow, wherever the test runs.
        help_text = run / "codex_help.py"
        help_text.write_text("print('Usage: codex-exec [--cloud] [--json]')\n", encoding="utf-8")
        codex = stand_in.make_python_cli(run / "bin", help_text, name="codex-exec")
        env = dict(os.environ, BOARD_CLAUDE=str(claude), BOARD_SETTINGS=str(settings), BOARD_DATA=str(run / "data"),
                   FAKE_CLAUDE_CTL=str(ctl), BOARD_CODEX_CLOUD=codex, **FAST)
        seen = subprocess.check_output([sys.executable, "-c", "from board import cloud; print(cloud.available('codex'))"],
                                       cwd=HERE, env=env, text=True)
        self.assertEqual(seen.split()[-1], "True")
        # Use the actual launcher with the message fields from continue_cut_off.
        # A first launch has no session to attach to, even after a restart.
        plan = """
import json
from board.engines.base import RunContext
from board.engines.cloud import ENGINE
thread = {"cloud": True, "engine": "claude", "cloudRepos": ["https://github.com/o/r"],
          "retry": {"relay": {"failure": "session-refused", "attempt": 11}}}
msg = {"resumed": True, "attachSince": "2026-01-01T00:00:00Z"}
print(json.dumps([ENGINE.plan_run(RunContext("T1", thread, m, name, "continue")).args
                  for m, name in [(msg, "replacement"), ({}, "fresh")]]))
"""
        replacement, fresh = json.loads(subprocess.check_output([sys.executable, "-c", plan], cwd=HERE, env=env))
        self.assertNotIn("attach_since", json.loads(pathlib.Path(replacement[-1]).read_text(encoding="utf-8")))
        p = subprocess.run(replacement, capture_output=True, text=True, encoding="utf-8", timeout=120, env=env)
        events = [json.loads(x) for x in p.stdout.splitlines() if x.startswith("{")]
        # the spent attempts are not repeated: the count goes on from them (the 12th refusal) ...
        self.assertEqual([(e["failure"], e["attempt"]) for e in events if e["type"] == "board.retry"],
                         [("session-refused", 12)], p.stdout[-2000:])
        # ... and no count ends the run any more: it waits in the board's launch queue and launches again
        self.assertEqual((run / "fake" / "creates.txt").read_text(), "2")
        result = events[-1]
        self.assertFalse(result["is_error"], result)
        self.assertNotIn("12 times", result["result"])
        self.assertFalse(json.loads(pathlib.Path(fresh[-1]).read_text(encoding="utf-8")).get("relay_retry"))

    def test_new_sessions_are_created_at_once_not_queued_board_wide(self):
        env = {k: v for k, v in os.environ.items() if k != "BOARD_CLOUD_LAUNCH_GAP"}
        code = "import sys; sys.argv=['x']; from board.runners import cloud_runner; import board.cloud as c; print(cloud_runner.LAUNCH_GAP, c.LAUNCH_GAP)"
        p = subprocess.run([sys.executable, "-c", code], cwd=HERE, capture_output=True, text=True, env=env, timeout=60)
        runner, board = (float(x) for x in p.stdout.split())
        self.assertLess(runner, 1)
        self.assertEqual(runner, board)


if __name__ == "__main__":
    unittest.main()
