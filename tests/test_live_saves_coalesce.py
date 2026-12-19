"""A run's live text is saved at most about once a second, not at every step: with 25 runs at work and a 12 MB state,
one save per step kept the state lock busy all the time and the page waited minutes for an answer (13 Dec, after a
restart every re-attached run read its whole log again, one save per line). Run:
python -I tests\\test_live_saves_coalesce.py
"""
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-live-saves-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, runs, store
assert config.DATA == TMP, "tests must never touch the real data folder"


class _AfterLoop(Exception):
    pass


class SaveSoon(unittest.TestCase):
    def test_many_calls_share_one_save(self):
        done = threading.Event()
        with mock.patch.object(store, "SAVE_SOON_S", 0.2), \
                mock.patch.object(store, "save_and_push", side_effect=lambda: done.set()) as save:
            for _ in range(500):
                store.save_soon()
            self.assertEqual(save.call_count, 0, "nothing is saved before the delay")
            self.assertTrue(done.wait(5))
            self.assertEqual(save.call_count, 1, "one save for all 500 calls")
            done.clear()
            store.save_soon()                      # a later change gets its own save
            self.assertTrue(done.wait(5))
            self.assertEqual(save.call_count, 2)


class ReadRun(unittest.TestCase):
    def test_a_long_log_read_again_is_not_one_save_per_line(self):
        log = TMP / "T1-run.jsonl"
        lines = [{"type": "system", "subtype": "init", "model": "x"}]
        for i in range(300):
            lines.append({"type": "assistant", "message": {"content": [{"type": "text", "text": f"step {i}"}]}})
            lines.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"u{i}", "name": "Bash",
                                                                         "input": {"command": "echo hi"}}]}})
        log.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
        msg = {"id": "m1", "thread": "T1", "state": "running", "text": "go", "at": store.now()}
        store.state["threads"]["T1"] = {"title": "t", "status": "working", "run": "running", "driver": "board"}
        store.state["messages"].append(msg)
        dead_pid = 2 ** 22 + 7                   # no such process: the whole log is read at once, as after a restart
        with mock.patch.object(store, "save_and_push") as save, mock.patch.object(store, "save_soon") as soon, \
                mock.patch.object(runs.reviewgate, "still_passed", side_effect=_AfterLoop), \
                mock.patch.object(runs, "pid_alive", return_value=False):
            with self.assertRaises(_AfterLoop):
                runs._read_run("T1", msg, dead_pid, log, runs.RunActivity(), runs.steer.ReplyWatch())
        self.assertEqual(save.call_count, 0, "live text alone never forces a whole save")
        self.assertEqual(soon.call_count, 600)
        self.assertIn("step 299", msg["live"])


if __name__ == "__main__":
    unittest.main()
