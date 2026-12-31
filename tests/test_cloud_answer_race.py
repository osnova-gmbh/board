"""A cloud task's question stays pending when the answer that would clear it stops being its answer between a start's
two locks (the user's answer must come after the question; nothing else may end the pause)."""
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-cloud-answer-race-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import config, delivery, runs, store

assert config.DATA == TMP, "tests must never touch the real data folder"


class CloudAnswerRace(unittest.TestCase):
    def setUp(self):
        store.state.update(threads={}, messages=[], permissions=[])
        store.procs.clear()
        self.t = {"id": "T1", "title": "cloud", "cwd": str(TMP), "status": "need", "run": "idle", "driver": "board",
                  "engine": "claude", "cloudPaused": "q1", "options": []}
        store.state["threads"]["T1"] = self.t
        self.msg = {"id": "m1", "thread": "T1", "text": "answer", "state": "queued", "at": store.now()}
        store.state["messages"].append(self.msg)

    def start(self, answers):
        with mock.patch.object(delivery, "answers_question", side_effect=answers), \
                mock.patch.object(runs, "_start_run") as started, \
                mock.patch.object(store, "save_and_push"):
            runs.start_run("T1", self.msg)
        return started

    def test_a_message_that_stopped_answering_between_the_locks_keeps_the_question_pending(self):
        started = self.start([True, False])          # first lock: it answers; second lock: it no longer does
        self.assertEqual(self.t.get("cloudPaused"), "q1")
        self.assertNotIn("cloudAnswer", self.msg)
        self.assertTrue(started.called)

    def test_a_message_that_answers_at_both_locks_ends_the_pause_once(self):
        self.start([True, True])
        self.assertNotIn("cloudPaused", self.t)
        self.assertEqual(self.msg.get("cloudAnswer"), "q1")


if __name__ == "__main__":
    unittest.main()
