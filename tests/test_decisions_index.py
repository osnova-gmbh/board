"""The decisions log (board/store.py): read once into a per-thread index in memory, appended to as entries are logged,
rotated at the turn of the month; the statistics read the rotated months too; and the engine's prompt carries only
what is current (open threads, the last day's decisions about the course of the thread).
Run:  python -I tests\\test_decisions_index.py
"""
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-decisions-index-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import config, decisions, stats, store, textrules
assert config.DATA == TMP, "tests must never touch the real data folder"


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


def fresh(lines):
    """The log file holds exactly these lines, and the index is built again from them."""
    for f in store.log_files():
        f.unlink()
    if lines:
        store.DECISIONS_LOG.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
    store._index_for[0] = None


class Index(unittest.TestCase):
    def test_the_file_is_read_once_and_new_entries_join_the_index(self):
        fresh([{"thread": "T1", "decision": "continue", "at": stamp(50)}, {"thread": "T2", "decision": "park", "at": stamp(40)}])
        self.assertEqual([d["decision"] for d in store.recent_decisions("T1", n=5)], ["continue"])      # builds the index
        with mock.patch.object(pathlib.Path, "read_text", side_effect=AssertionError("the file was read again")):
            store.log_decision({"thread": "T1", "decision": "park"})
            self.assertEqual([d["decision"] for d in store.recent_decisions("T1", n=5)], ["continue", "park"])
            self.assertEqual([d["decision"] for d in store.recent_decisions("T2", n=5)], ["park"])
            self.assertEqual(store.recent_decisions("nobody"), [])

    def test_n_and_since_work_as_before(self):
        fresh([{"thread": "T1", "decision": f"d{i}", "at": stamp(1000 - i)} for i in range(10)]
              + [{"thread": "T1", "decision": "old", "at": stamp(10 * 3600)}])
        store._index_for[0] = None
        self.assertEqual(len(store.recent_decisions("T1", n=3)), 3)
        self.assertEqual(store.recent_decisions("T1", n=3)[-1]["decision"], "old")      # the last in the file
        last_hour = store.recent_decisions("T1", n=50, since_s=3600)
        self.assertNotIn("old", [d["decision"] for d in last_hour])
        self.assertEqual(len(last_hour), 10)

    def test_a_thread_keeps_at_most_the_last_400_entries_in_memory(self):
        fresh([{"thread": "T1", "decision": f"d{i}", "at": stamp(5000 - i)} for i in range(450)])
        got = store.recent_decisions("T1", n=1000)
        self.assertEqual(len(got), store.INDEX_KEEP)
        self.assertEqual(got[0]["decision"], "d50")

    def test_a_broken_line_is_skipped_and_the_log_is_never_rewritten(self):
        fresh([])
        store.DECISIONS_LOG.write_text(json.dumps({"thread": "T1", "decision": "a", "at": stamp(5)}) + "\nnot json\n", encoding="utf-8")
        store._index_for[0] = None
        self.assertEqual([d["decision"] for d in store.recent_decisions("T1")], ["a"])
        store.log_decision({"thread": "T1", "decision": "b"})
        self.assertEqual(len(store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines()), 3)


    def test_a_log_changed_outside_the_board_is_read_again(self):
        fresh([{"thread": "T1", "decision": "a", "at": stamp(5)}])
        self.assertEqual(len(store.recent_decisions("T1")), 1)
        store.log_decision({"thread": "T1", "decision": "b"})
        store.DECISIONS_LOG.unlink()                              # deleted by hand, or by a test
        self.assertEqual(store.recent_decisions("T1"), [])
        store.log_decision({"thread": "T1", "decision": "c"})
        self.assertEqual([d["decision"] for d in store.recent_decisions("T1")], ["c"])


class Rotation(unittest.TestCase):
    def test_lines_from_an_earlier_month_move_to_their_own_file_at_start(self):
        fresh([{"thread": "T1", "decision": "continue", "at": "2026-11-20T10:00:00Z"},
               {"thread": "T1", "decision": "park", "at": "2026-11-30T23:59:00Z"}])
        got = store.recent_decisions("T1")                      # builds the index: rotates first
        self.assertEqual([d["decision"] for d in got], ["continue", "park"], "the brakes still see across the turn")
        self.assertTrue((TMP / "decisions-2026-11.jsonl").exists())
        self.assertFalse(store.DECISIONS_LOG.exists())
        store.log_decision({"thread": "T1", "decision": "new"})
        self.assertEqual(len(store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines()), 1)
        self.assertEqual(len((TMP / "decisions-2026-11.jsonl").read_text(encoding="utf-8").splitlines()), 2)
        self.assertEqual([d["decision"] for d in store.recent_decisions("T1")], ["continue", "park", "new"])

    def test_the_turn_of_the_month_while_the_board_runs(self):
        fresh([{"thread": "T1", "decision": "a", "at": "2026-10-31T23:00:00Z"}])
        (TMP / "decisions-2026-10.jsonl").unlink(missing_ok=True)
        with mock.patch.object(store, "now", return_value="2026-10-31T23:59:59Z"):
            store.recent_decisions("T1")                         # index built in October: nothing to rotate yet
            self.assertTrue(store.DECISIONS_LOG.exists())
        with mock.patch.object(store, "now", return_value="2026-11-01T00:00:05Z"):
            store.log_decision({"thread": "T1", "decision": "b"})
        self.assertEqual(len((TMP / "decisions-2026-10.jsonl").read_text(encoding="utf-8").splitlines()), 1)
        self.assertEqual(len(store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines()), 1)
        self.assertEqual([d["decision"] for d in store.recent_decisions("T1")], ["a", "b"])

    def test_the_statistics_read_the_rotated_months_too(self):
        fresh([])
        (TMP / "decisions-2026-11.jsonl").write_text(json.dumps({"thread": "T1", "decision": "complete", "at": "2026-11-05T10:00:00Z"}) + "\n",
                                                     encoding="utf-8")
        store.DECISIONS_LOG.write_text(json.dumps({"thread": "T1", "decision": "complete", "at": "2026-12-05T10:00:00Z"}) + "\n", encoding="utf-8")
        self.assertEqual(sorted(d["at"][:7] for d in stats._decision_log()), ["2026-11", "2026-12"])


class Prompt(unittest.TestCase):
    def build(self, threads, decs):
        store.state["threads"].clear()
        store.state["threads"].update(threads)
        msg = {"id": "m1", "thread": "T1", "text": "go", "state": "answered", "answer": "DONE: x\nLEFT: y\nNEEDS YOU: nothing\nGOAL REACHED: no",
               "at": stamp(100), "startedAt": stamp(90), "answeredAt": stamp(10)}
        store.state["messages"][:] = [msg]
        return decisions.engine_prompt("T1", threads["T1"], msg, textrules.parse_summary(msg["answer"]), [msg], decs)

    def test_only_open_threads_and_the_last_days_decisions_reach_the_engine(self):
        threads = {"T1": {"id": "T1", "title": "this", "status": "working", "cwd": str(TMP)},
                   "T2": {"id": "T2", "title": "still open", "status": "need", "cwd": str(TMP)},
                   "T3": {"id": "T3", "title": "closed long ago", "status": "done", "cwd": str(TMP)}}
        decs = [{"thread": "T1", "decision": "continue", "message": "zz-old-step", "reason": "r", "at": stamp(3 * 86400)},
                {"thread": "T1", "decision": "renamed", "message": "zz-rename", "at": stamp(60)},
                {"thread": "T1", "decision": "step", "message": "zz-step-entry", "at": stamp(60)},
                {"thread": "T1", "decision": "continue", "message": "zz-recent-step", "reason": "r", "at": stamp(600)}]
        p = self.build(threads, decs)
        self.assertIn("T2: still open (need)", p)
        self.assertNotIn("T3", p)
        self.assertIn("zz-recent-step", p)
        for gone in ("zz-old-step", "zz-rename", "zz-step-entry"):
            self.assertNotIn(gone, p)


if __name__ == "__main__":
    unittest.main()
