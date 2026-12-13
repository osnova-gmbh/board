"""One run per thread, always (13 Dec: three callers started the orchestrator three times within one second, each
resuming the same conversation, and a work thread three times; when one of them ended it took the others' process out of
procs and marked the thread idle, so the next message started yet another run beside them). No agent is started.
Run:  python -I tests\\test_one_run_per_thread.py
"""
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-one-run-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, runs, store
assert config.DATA == TMP, "tests must never touch the real data folder"


class P:
    def __init__(self, pid):
        self.pid = pid


def thread(tid, **kw):
    t = {"id": tid, "title": tid, "engine": "claude", "run": "idle", "status": "need", "cwd": str(TMP)}
    t.update(kw)
    store.state["threads"][tid] = t
    return t


def queued(tid, mid, **kw):
    m = {"id": mid, "thread": tid, "text": "go " + mid, "state": "queued", "at": store.now(), **kw}
    store.state["messages"].append(m)
    return m


class OneRun(unittest.TestCase):
    def setUp(self):
        store.state["threads"], store.state["messages"] = {}, []
        store.procs.clear()
        runs._starting.clear()
        self.addCleanup(store.procs.clear)
        self.logged = []
        for patch in (mock.patch.object(store, "save_and_push"),
                      mock.patch.object(store, "log_decision", side_effect=self.logged.append)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_a_second_start_while_the_first_is_under_way_is_skipped_and_its_message_waits(self):
        thread("ORCH")
        a, b = queued("ORCH", "a"), queued("ORCH", "b")
        inside, go_on, started = threading.Event(), threading.Event(), []

        def slow_start(tid, msg):            # the first start: building its prompt, the lock let go meanwhile
            started.append(msg["id"])
            inside.set()
            go_on.wait(5)
            store.procs[tid] = P(4242)

        with mock.patch.object(runs, "_start_run", side_effect=slow_start):
            first = threading.Thread(target=runs.start_run, args=("ORCH", a))
            first.start()
            self.assertTrue(inside.wait(5))
            runs.start_run("ORCH", b)        # e.g. the queue sweep or a new event, a moment later
            go_on.set()
            first.join(5)
        self.assertEqual(started, ["a"])
        self.assertEqual(b["state"], "queued")
        self.assertEqual([d["decision"] for d in self.logged], ["start-skipped"])
        self.assertNotIn("ORCH", runs._starting)

    def test_a_start_while_its_run_goes_is_skipped(self):
        thread("T1", run="running")
        store.procs["T1"] = P(1)
        with mock.patch.object(runs, "_start_run", side_effect=AssertionError("must not start")):
            runs.start_run("T1", queued("T1", "m"))

    def test_a_run_the_state_names_whose_process_still_runs_counts_as_going(self):
        with mock.patch.object(runs, "pid_alive", lambda pid: pid == 4321), \
                mock.patch.object(runs.peers, "started", lambda pid: 77):
            thread("T2", run="running", pid=4321, pidStarted=77)      # an earlier board's run, not re-attached
            with store.lock:
                self.assertTrue(runs.live_run("T2"))
            thread("T3", run="running", pid=4321, pidStarted=-1)      # the number belongs to another process now
            with store.lock:
                self.assertFalse(runs.live_run("T3"))
            thread("T7", run="running", pid=999)                      # its process is gone
            with store.lock:
                self.assertFalse(runs.live_run("T7"))

    def test_the_starting_call_may_start_its_own_next_step(self):
        thread("T4")
        a, b = queued("T4", "a"), queued("T4", "b")
        seen = []

        def start(tid, msg):
            seen.append(msg["id"])
            if msg is a:
                runs.start_run(tid, b)       # e.g. a review spawned, then the thread's next message
        with mock.patch.object(runs, "_start_run", side_effect=start):
            runs.start_run("T4", a)
        self.assertEqual(seen, ["a", "b"])

    def test_a_review_starts_beside_a_going_run(self):
        thread("T5", run="running")
        store.procs["T5"] = P(5)
        seen = []
        with mock.patch.object(runs, "_start_run", side_effect=lambda tid, m: seen.append(m["id"])):
            runs.start_run("T5", queued("T5", "r", review="code"))
        self.assertEqual(seen, ["r"])
        self.assertNotIn("T5", runs._starting)

    def test_the_end_of_a_second_run_is_not_the_threads_end(self):
        thread("T6", run="running", runId="new")
        store.procs["T6"] = P(600)
        with store.lock:
            self.assertTrue(runs.is_current("T6", 600, "new"))
            self.assertFalse(runs.is_current("T6", 599, "old"))       # the stray one ends: the thread still runs
            self.assertTrue(runs.is_current("T6", 0, "x"))            # no process named: as before
        store.procs.clear()                                         # held by none (a restart): the state decides
        with store.lock:
            self.assertTrue(runs.is_current("T6", 1, "new"))
            self.assertFalse(runs.is_current("T6", 1, "old"))


if __name__ == "__main__":
    unittest.main()
