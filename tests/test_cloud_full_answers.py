"""A Claude cloud answer longer than get_run_log shows: the runner (cloud_runner.py, a real process) reads the rest from
the session, against the stand-in Claude CLI (tests/fixtures/continuity/fake_claude.py), whose log cuts every event
after 2,000 characters with "… [+N chars]" and puts it on one line, as the real one does. The whole answer, its line
breaks and its MERGE REQUEST line come through; when the rest can't be read, the answer keeps its marker, says so,
and the board keeps it on the message as incomplete, never as a whole answer. Run:
python -I tests\\test_cloud_full_answers.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-cloud-full-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import cloudmerge, config, runs, store
assert config.DATA == TMP / "data", "tests must never touch the real data folder"

sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
import fake_claude
import stand_in

LENGTH = 8600
SHA = "0123456789abcdef" * 2 + "01234567"


class LongCloudAnswers(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="run-", dir=TMP))
        self.claude = stand_in.make_claude(self.dir / "bin")
        self.ctl = self.dir / "ctl.json"
        store.state["threads"], store.state["messages"] = {}, []

    def run_runner(self, fetch=None):
        """The runner on a known session with a message whose answer is LENGTH characters long: its stdout lines."""
        self.ctl.write_text(json.dumps({"dir": str(self.dir / "fake"), **({"fetch": fetch} if fetch else {})}),
                            encoding="utf-8")
        cfg = {"claude": str(self.claude), "name": "n", "repos": ["https://github.com/o/r"], "model": "m", "env_id": "e",
               "text": f"write the report FAKE-LONG {LENGTH}", "session": "session_abc", "poll": 1}
        (self.dir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        p = subprocess.Popen([sys.executable, "-I", str(HERE / "cloud_runner.py"), str(self.dir / "run.json")],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                             env=dict(os.environ, FAKE_CLAUDE_CTL=str(self.ctl)))
        out, err = p.communicate(timeout=180)
        self.log = self.dir / "T5-r1.jsonl"
        self.log.write_text(out, encoding="utf-8")
        self.pid = p.pid                                       # ended: the board reads its log to the end and closes it
        events = [json.loads(x) for x in out.splitlines() if x.startswith("{")]
        self.assertTrue(events and events[-1]["type"] == "result", out[-2000:] + err[-2000:])
        # the log the runner read did cut the answer: the live line shows the marker
        said = [c.get("text") or "" for e in events if e["type"] == "assistant" for c in e["message"]["content"]]
        self.assertTrue(any(fake_claude.CUT_MARK.search(s) for s in said), said[-3:])
        return events

    def board_reads(self):
        """The board reads the runner's log for a cloud thread's message, as it does a real run's."""
        store.state["threads"]["T5"] = {"id": "T5", "title": "report", "engine": "claude", "run": "running",
                                        "status": "working", "cwd": str(TMP), "cloud": True}
        # the merge step itself (gh, GitHub) is not this test's: it would start as soon as the answer holds a request
        msg = {"id": "m1", "thread": "T5", "text": "write the report", "state": "running", "at": store.now(),
               "mergeAsked": True}
        store.state["messages"].append(msg)
        with mock.patch.object(store, "save_and_push"), mock.patch.object(runs.summaries, "summarize_then_settle"), \
                mock.patch.object(runs.decisions, "decide_next"):
            runs.read_run("T5", msg, self.pid, self.log)
        return msg

    def test_a_long_answer_comes_through_whole_with_its_merge_request(self):
        events = self.run_runner()
        expected = fake_claude.long_answer(LENGTH)
        self.assertGreater(len(expected), 8000)
        end = events[-1]
        self.assertFalse(end["is_error"])
        self.assertNotIn("board_incomplete", end)
        self.assertEqual(end["result"], expected)                       # every character, its line breaks too
        self.assertEqual(cloudmerge.parse(end["result"]), [("osnova-gmbh/board", 42, SHA)])
        msg = self.board_reads()
        self.assertEqual(msg["state"], "answered")
        self.assertNotIn("incomplete", msg)
        self.assertEqual(cloudmerge.parse(msg["answer"]), [("osnova-gmbh/board", 42, SHA)])

    def test_an_answer_whose_rest_cannot_be_read_is_marked_incomplete(self):
        for fetch, why in (("ignore", "without printing the parts"), ("garble", "did not add up"), ("drop", "of its")):
            with self.subTest(fetch=fetch):
                self.setUp()
                events = self.run_runner(fetch)
                end = events[-1]
                self.assertIn(why, end["board_incomplete"]["why"])
                self.assertEqual(end["board_incomplete"]["missing"], len(" ".join(
                    fake_claude.long_answer(LENGTH).split())) - fake_claude.LOG_CUT)
                self.assertRegex(end["result"], r"… \[\+\d+ chars\]")     # the cut stays visible
                self.assertIn("could not read the rest of this answer", end["result"])
                self.assertNotIn(fake_claude.MERGE_LINE, end["result"])
                msg = self.board_reads()
                self.assertEqual(msg["incomplete"]["why"], end["board_incomplete"]["why"])
                self.assertIn("could not read the rest of this answer", msg["answer"])
                self.assertEqual(cloudmerge.parse(msg["answer"]), [])


if __name__ == "__main__":
    unittest.main()
