"""After a restart the board looks at a cloud thread's session before it sends anything: a session that still works,
or finished while the board was down, is watched again with no message; one that stands still gets the continue."""
import datetime
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-cloud-reattach-"))
sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
import fake_claude
import stand_in

SID = "session_reattach"


def iso(at):
    return datetime.datetime.fromtimestamp(at, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Reattach(unittest.TestCase):
    def run_runner(self, events, cut_started):
        run = pathlib.Path(tempfile.mkdtemp(prefix="run-", dir=TMP))
        claude = stand_in.make_claude(run / "bin")
        ctl = run / "ctl.json"
        c = {"dir": str(run / "fake")}
        ctl.write_text(json.dumps(c), encoding="utf-8")
        (run / "fake").mkdir(parents=True)
        fake_claude.save_session(c, SID, {"events": events})
        cfg = {"claude": str(claude), "name": "n", "repos": ["https://github.com/o/r"], "model": "m", "env_id": "e",
               "text": "The board was down while you were working. Continue where you stopped.", "session": SID,
               "poll": 1, "attach_since": iso(cut_started)}
        (run / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        p = subprocess.run([sys.executable, "-I", str(HERE / "cloud_runner.py"), str(run / "run.json")],
                           capture_output=True, text=True, encoding="utf-8", timeout=180,
                           env=dict(os.environ, FAKE_CLAUDE_CTL=str(ctl), BOARD_CLOUD_SEND_RETRY_S="0.2"))
        inbox = run / "fake" / f"inbox-{SID}.jsonl"
        sent = inbox.read_text(encoding="utf-8").splitlines() if inbox.exists() else []
        events_out = [json.loads(x) for x in p.stdout.splitlines() if x.startswith("{")]
        return sent, events_out, p

    def test_a_session_that_finished_while_the_board_was_down_is_read_not_sent_to(self):
        now = time.time()
        sent, out, p = self.run_runner([[now - 300, "user", "do the task"], [now - 200, "assistant", "Working on it."],
                                        [now - 101, "assistant", "DONE: the task is finished"],
                                        [now - 100, "result", "success is_error=false — DONE: the task is finished"]],
                                       cut_started=now - 310)
        self.assertEqual(sent, [], "nothing goes into a session that already answered")
        self.assertEqual(out[-1]["type"], "result", p.stdout[-1500:] + p.stderr[-1500:])
        self.assertIn("the task is finished", out[-1]["result"])

    def test_a_session_still_working_is_watched_and_its_answer_arrives_without_a_message(self):
        now = time.time()
        sent, out, p = self.run_runner([[now - 120, "user", "do the task"], [now - 30, "assistant", "Still going."],
                                        [now + 3, "assistant", "DONE: finished after the restart"],
                                        [now + 4, "result", "success is_error=false — DONE: finished after the restart"]],
                                       cut_started=now - 130)
        self.assertEqual(sent, [])
        self.assertIn("finished after the restart", out[-1]["result"], p.stdout[-1500:])

    def test_a_session_standing_still_gets_the_continue(self):
        now = time.time()
        sent, _out, p = self.run_runner([[now - 7200, "user", "do the task"], [now - 7100, "assistant", "Hmm."]],
                                       cut_started=now - 7210)
        self.assertEqual(len(sent), 1, p.stdout[-1500:] + p.stderr[-1500:])
        self.assertIn("Continue where you stopped", json.loads(sent[0])["text"])


if __name__ == "__main__":
    unittest.main()
