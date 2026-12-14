"""T465 part b: a restart waits only for the board's own short work (a save being written, a thread start, an answer
being made, and for a self-update a decision being made), a few seconds at most. Never for agent runs, never for a
card that waits for the user (T460). Fake runs only: no agent is ever started, and the board never really restarts.
Run:  python -I tests\\test_quiet.py
"""
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-quiet-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, permissions, quiet, runs, store
assert config.DATA == TMP, "tests must never touch the real data folder"

CARD = {"id": "c1", "thread": "T1", "run": "r1", "tool": "Bash", "input": {"command": "git push"}, "state": "waiting",
        "proof_sha256": "x", "policy": {"classes": ["push"], "why": "a push"}}


WORKERS: list[threading.Thread] = []      # the threads in_other_thread started: each test ends with them gone


def in_other_thread(kind, what, hold):
    """Marks work under way in another Python thread until hold is set; returns once the mark is in place."""
    marked = threading.Event()

    def work():
        with quiet.doing(kind, what):
            marked.set()
            hold.wait(10)
    th = threading.Thread(target=work, daemon=True)
    WORKERS.append(th)
    th.start()
    marked.wait(5)


def release(hold):
    """The marks of a test are let go, and gone before the next test looks (13 Dec CI: the next test still saw one)."""
    hold.set()
    while WORKERS:
        WORKERS.pop().join(5)


class Base(unittest.TestCase):
    def setUp(self):
        self._state = store.state
        self.addCleanup(setattr, store, "state", self._state)
        store.state = {"threads": {"T1": {"run": "running", "pid": 42}, "T2": {"run": "idle"}}, "messages": [],
                       "permissions": []}
        self.hold = threading.Event()
        self.addCleanup(release, self.hold)


class Doing(Base):
    def test_quiet_board_has_no_blockers(self):
        self.assertEqual(quiet.blockers(), [])
        self.assertEqual(quiet.blockers(auto=True), [])

    def test_each_kind_is_said(self):
        in_other_thread("save", "state.json", self.hold)
        in_other_thread("start", "T2", self.hold)
        in_other_thread("answer", "c1", self.hold)
        why = quiet.blockers()
        self.assertIn("a save is being written", why)
        self.assertIn("a run is starting in T2", why)
        self.assertIn("a permission question is being answered", why)
        self.hold.set()
        self.assertEqual(quiet.wait_quiet(2), [])

    def test_marks_overlap_and_count(self):
        in_other_thread("save", "", self.hold)
        in_other_thread("save", "", self.hold)
        self.assertIn("2 saves are being written", quiet.blockers())

    def test_nested_marks_end_with_their_block(self):
        hold2 = threading.Event()
        self.addCleanup(hold2.set)
        inner_done, outer_ready = threading.Event(), threading.Event()

        def work():
            with quiet.doing("answer", "a"):
                with quiet.doing("answer", "b"):
                    outer_ready.set()
                    hold2.wait(5)
                inner_done.set()
                self.hold.wait(5)
        threading.Thread(target=work, daemon=True).start()
        outer_ready.wait(5)
        self.assertIn("2 permission questions are being answered", quiet.blockers())
        hold2.set()
        inner_done.wait(5)
        self.assertIn("a permission question is being answered", quiet.blockers())
        self.hold.set()
        self.assertEqual(quiet.wait_quiet(2), [])

    def test_a_mark_ends_when_its_block_raises(self):
        with self.assertRaises(RuntimeError):
            with quiet.doing("save"):
                raise RuntimeError("the disk")
        self.assertEqual(quiet._under_way, {})

    def test_own_work_never_holds_itself_back(self):
        with quiet.doing("save", "state.json"):
            self.assertEqual(quiet.blockers(), [])

    def test_unknown_kind(self):
        with self.assertRaises(ValueError):
            with quiet.doing("nap"):
                pass


class FromTheState(Base):
    def test_a_waiting_card_is_never_a_blocker(self):
        store.state["permissions"] = [dict(CARD)]
        self.assertEqual(quiet.blockers(), [])
        self.assertEqual(quiet.blockers(auto=True), [])

    def test_a_run_going_is_never_a_blocker(self):
        self.assertEqual(quiet.blockers(auto=True), [])      # T1 runs with its process id: re-attached

    def test_deciding_counts_only_for_a_self_update(self):
        store.state["permissions"] = [dict(CARD, id="c2", state="deciding")]
        store.state["threads"]["T2"]["deciding"] = True
        self.assertEqual(quiet.blockers(), [])
        why = quiet.blockers(auto=True)
        self.assertIn("1 step is being decided", why)
        self.assertIn("the orchestrator is deciding T2", why)

    def test_a_decision_marked_counts_only_for_a_self_update(self):
        in_other_thread("decide", "T2", self.hold)
        self.assertEqual(quiet.blockers(), [])
        self.assertIn("the orchestrator is deciding T2", quiet.blockers(auto=True))

    def test_a_start_in_progress_blocks(self):
        with store.lock:
            runs._starting["T2"] = -1                        # another Python thread is starting T2's run
        self.addCleanup(runs._starting.pop, "T2", None)
        self.assertIn("a run is starting in T2", quiet.blockers())

    def test_a_start_in_progress_is_seen_at_the_packaged_path(self):
        with store.lock:
            runs._starting["T2"] = -1
        self.addCleanup(runs._starting.pop, "T2", None)
        with mock.patch.dict(sys.modules, {"board.runs": None, "board.orchestration.runs": runs}):
            self.assertIn("a run is starting in T2", quiet.blockers())

    def test_a_run_without_its_pid_blocks_a_self_update(self):
        # a restart the user asked for leaves it to runs._await_pids and settle_pidless (#400): no second wait
        store.state["threads"]["T2"] = {"run": "running"}
        self.assertIn("a run is starting in T2", quiet.blockers(auto=True))
        self.assertEqual(quiet.blockers(), [])

    def test_one_start_is_named_once(self):
        store.state["threads"]["T2"] = {"run": "running"}
        in_other_thread("start", "T2", self.hold)
        self.assertEqual(quiet.blockers(auto=True), ["a run is starting in T2"])


class WaitQuiet(Base):
    def test_waits_until_quiet(self):
        in_other_thread("save", "", self.hold)
        threading.Timer(0.3, self.hold.set).start()
        t0 = time.monotonic()
        self.assertEqual(quiet.wait_quiet(5), [])
        self.assertLess(time.monotonic() - t0, 2)

    def test_never_waits_past_its_limit(self):
        in_other_thread("answer", "", self.hold)
        t0 = time.monotonic()
        self.assertEqual(quiet.wait_quiet(0.4), ["a permission question is being answered"])
        self.assertLess(time.monotonic() - t0, 2)

    def test_does_not_wait_for_a_decision_unless_auto(self):
        in_other_thread("decide", "T2", self.hold)
        t0 = time.monotonic()
        self.assertEqual(quiet.wait_quiet(5), [])
        self.assertLess(time.monotonic() - t0, 1)


class Marks(Base):
    """The board's own work is marked where it happens."""
    def test_a_save_is_marked_while_it_writes(self):
        seen = []
        place = store._place
        self.addCleanup(setattr, store, "_place", place)
        store._place = lambda tmp: seen.append(quiet._marked(0)["save"]) or place(tmp)
        store.save_and_push()
        self.assertEqual(seen, [["state.json"]])
        self.assertEqual(quiet.blockers(), [])

    def test_a_start_is_marked_until_it_returns(self):
        seen = []
        orig = runs._start_run
        self.addCleanup(setattr, runs, "_start_run", orig)
        runs._start_run = lambda tid, msg: seen.append(quiet._marked(0)["start"])
        runs.start_run("T2", {"id": "m1", "thread": "T2", "text": "go", "state": "pending"})
        self.assertEqual(seen, [["T2"]])
        self.assertEqual(quiet._marked(0)["start"], [])

    def test_a_question_taken_is_marked(self):
        seen = []
        orig = permissions._take_request
        self.addCleanup(setattr, permissions, "_take_request", orig)
        permissions._take_request = lambda raw, f=None: seen.append(quiet._marked(0)["answer"]) or "card"
        self.assertEqual(permissions.take_request({"id": "abcdef"}), "card")
        self.assertEqual(seen, [["abcdef"]])


class RestartWaitsForQuiet(Base):
    def setUp(self):
        super().setUp()
        self.done = []
        for name, value in (("save_and_push", lambda: self.done.append("save")),
                            ("log_decision", lambda e: self.done.append(("log", e["reason"])))):
            self.addCleanup(setattr, store, name, getattr(store, name))
            setattr(store, name, value)
        self.addCleanup(setattr, runs.subprocess, "Popen", runs.subprocess.Popen)
        runs.subprocess.Popen = lambda *a, **k: self.done.append("spawn")
        self.addCleanup(setattr, runs.os, "_exit", runs.os._exit)
        runs.os._exit = lambda code: self.done.append("exit")
        self.addCleanup(quiet.RESTARTING.clear)

    def test_waits_for_a_save_being_written(self):
        in_other_thread("save", "state.json", self.hold)
        ended = []

        def finish():
            ended.append(time.monotonic())
            self.hold.set()
        threading.Timer(0.4, finish).start()
        runs.restart_board()
        self.assertTrue(quiet.RESTARTING.is_set())
        self.assertTrue(ended, "the restart went ahead while the save was still being written")
        self.assertEqual(self.done, ["save", "spawn", "exit"])

    def test_a_waiting_card_or_a_decision_never_holds_it(self):
        store.state["permissions"] = [dict(CARD), dict(CARD, id="c2", state="deciding")]
        store.state["threads"]["T2"]["deciding"] = True
        in_other_thread("decide", "T2", self.hold)
        t0 = time.monotonic()
        runs.restart_board()
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertEqual(self.done, ["save", "spawn", "exit"])

    def test_goes_ahead_after_its_limit_and_says_what_was_under_way(self):
        self.addCleanup(setattr, runs, "RESTART_QUIET_WAIT", runs.RESTART_QUIET_WAIT)
        runs.RESTART_QUIET_WAIT = 0.3
        in_other_thread("answer", "c1", self.hold)
        runs.restart_board()
        self.assertEqual(self.done[1:], ["save", "spawn", "exit"])
        self.assertIn("a permission question is being answered", self.done[0][1])


if __name__ == "__main__":
    unittest.main()
