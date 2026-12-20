"""A session whose sandbox the cloud refused ("Too many tasks at once") never gets the task: a new one is made after a
wait that is this run's own, never the board's other runs'."""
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
        p = subprocess.run([sys.executable, "-I", str(HERE / "cloud_runner.py"), str(run / "run.json")],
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

    def test_replacement_runner_does_not_repeat_spent_session_attempts(self):
        run = pathlib.Path(tempfile.mkdtemp(prefix="resume-", dir=TMP))
        claude = stand_in.make_claude(run / "bin")
        ctl = run / "ctl.json"
        ctl.write_text(json.dumps({"dir": str(run / "fake"), "busy_creates": 1}), encoding="utf-8")
        cfg = {"claude": str(claude), "name": "n", "repos": ["https://github.com/o/r"], "model": "m", "env_id": "e",
               "text": "continue", "poll": 1, "attach_since": "2026-01-01T00:00:00Z",
               "relay_retry": {"failure": "session-refused", "attempt": 11}}
        (run / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        p = subprocess.run([sys.executable, "-I", str(HERE / "cloud_runner.py"), str(run / "run.json")],
                           capture_output=True, text=True, encoding="utf-8", timeout=60,
                           env=dict(os.environ, FAKE_CLAUDE_CTL=str(ctl), **FAST))
        self.assertEqual((run / "fake" / "creates.txt").read_text(), "1")
        self.assertTrue(json.loads(p.stdout.splitlines()[-1])["is_error"])

    def test_new_sessions_are_created_at_once_not_queued_board_wide(self):
        env = {k: v for k, v in os.environ.items() if k != "BOARD_CLOUD_LAUNCH_GAP"}
        code = "import sys; sys.argv=['x']; import cloud_runner, board.cloud as c; print(cloud_runner.LAUNCH_GAP, c.LAUNCH_GAP)"
        p = subprocess.run([sys.executable, "-c", code], cwd=HERE, capture_output=True, text=True, env=env, timeout=60)
        runner, board = (float(x) for x in p.stdout.split())
        self.assertLess(runner, 1)
        self.assertEqual(runner, board)


if __name__ == "__main__":
    unittest.main()
