"""At most local_runs_max agent runs at once on this PC (default 6): a run beyond the cap waits in its thread's queue,
its row says "waits for a free local slot (6 running)", and it starts when a local run ends. The orchestrator's runs
and cloud threads don't count. No agent is started. Run:  python -I tests\\test_local_slots.py
"""
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-slots-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, runs, store
assert config.DATA == TMP, "tests must never touch the real data folder"


class P:
    pid = 0


def thread(tid, **kw):
    t = {"id": tid, "title": tid, "engine": "claude", "run": "idle", "status": "working", "cwd": str(TMP)}
    t.update(kw)
    store.state["threads"][tid] = t
    return t


def queued(tid, mid):
    m = {"id": mid, "thread": tid, "text": "go", "state": "queued", "at": store.now()}
    store.state["messages"].append(m)
    return m


class Slots(unittest.TestCase):
    def setUp(self):
        store.state["threads"], store.state["messages"] = {}, []
        store.procs.clear()
        self.addCleanup(store.procs.clear)
        self.started = []
        for patch in (mock.patch.object(store, "save_and_push"), mock.patch.object(store, "log_decision"),
                      mock.patch.object(runs, "start_compact", side_effect=AssertionError("no run starts here"))):
            patch.start()
            self.addCleanup(patch.stop)
        real = config.setting                     # the cap is off by default: these tests switch it on (6)
        cap = mock.patch.object(config, "setting", lambda name, default=None: 6 if name == "local_runs_max" else real(name, default))
        cap.start()
        self.addCleanup(cap.stop)

    def busy(self, n, **kw):
        for i in range(n):
            thread(f"B{i}", run="running", **kw)
            store.procs[f"B{i}"] = P()

    def fake_start(self, tid, msg):
        """start_run as far as the cap goes: what passes it 'runs' (a process, its message running)."""
        if runs.waits_for_slot(tid, msg):
            return
        store.procs[tid] = P()
        store.state["threads"][tid]["run"] = "running"
        msg["state"] = "running"
        self.started.append(tid)

    def test_there_is_no_cap_by_default(self):
        mock.patch.stopall()
        self.assertEqual(config.LOCAL_RUNS_MAX, 0)
        with mock.patch.object(store, "save_and_push"), mock.patch.object(store, "log_decision"):
            self.assertEqual(runs.local_cap(), 0)
            self.busy(20)
            thread("T21")
            self.assertFalse(runs.waits_for_slot("T21", queued("T21", "m21")))

    def test_a_cap_of_six_lets_the_seventh_wait_with_a_note(self):
        self.assertEqual(runs.local_cap(), 6)
        self.busy(6)
        t = thread("T7")
        m = queued("T7", "m7")
        self.assertTrue(runs.waits_for_slot("T7", m))
        self.assertEqual(t["slotWait"]["text"], "waits for a free local slot (6 running)")
        self.assertEqual((m["state"], t["status"]), ("queued", "working"))

    def test_start_run_itself_holds_it_back(self):
        self.busy(6)
        thread("T7")
        m = queued("T7", "m7")
        with mock.patch.object(runs, "spawn", side_effect=AssertionError("must not start")):
            runs.start_run("T7", m)
        self.assertEqual(m["state"], "queued")
        self.assertIn("slotWait", store.state["threads"]["T7"])

    def test_under_the_cap_it_runs_and_an_old_wait_ends(self):
        self.busy(5)
        t = thread("T7", slotWait={"since": store.now(), "msg": "m7", "text": "x"})
        self.assertFalse(runs.waits_for_slot("T7", queued("T7", "m7")))
        self.assertNotIn("slotWait", t)

    def test_the_orchestrator_and_cloud_threads_are_exempt(self):
        self.busy(6)
        thread("ORCH")
        self.assertFalse(runs.waits_for_slot("ORCH", queued("ORCH", "o1")))
        thread("T8", cloud=True)
        self.assertFalse(runs.waits_for_slot("T8", queued("T8", "m8")))

    def test_cloud_runs_and_the_orchestrators_run_take_no_slot(self):
        self.busy(4)
        for tid in ("C1", "C2"):
            thread(tid, cloud=True, run="running")
            store.procs[tid] = P()
        thread("ORCH", run="running")
        store.procs["ORCH"] = P()
        thread("T7")
        self.assertEqual(runs.local_running(), 4)
        self.assertFalse(runs.waits_for_slot("T7", queued("T7", "m7")))

    def test_a_free_slot_starts_the_longest_waiting_thread_first(self):
        self.busy(6)
        thread("T8")
        thread("T7")
        m8, m7 = queued("T8", "m8"), queued("T7", "m7")
        with mock.patch.object(store, "now", return_value="2026-12-13T10:00:00"):
            self.assertTrue(runs.waits_for_slot("T8", m8))
        with mock.patch.object(store, "now", return_value="2026-12-13T10:05:00"):
            self.assertTrue(runs.waits_for_slot("T7", m7))
        with mock.patch.object(runs, "start_run", self.fake_start):
            self.assertEqual(runs.free_slots(), [])            # still full: nobody starts
            store.procs.pop("B0")
            self.assertEqual(runs.free_slots(), ["T8"])
            self.assertEqual(m8["state"], "running")
            self.assertNotIn("slotWait", store.state["threads"]["T8"])
            self.assertIn("slotWait", store.state["threads"]["T7"])   # the slot is taken again
            store.procs.pop("B1")
            store.procs.pop("B2")
            self.assertEqual(runs.free_slots(), ["T7"])

    def test_a_wait_whose_message_was_taken_back_just_ends(self):
        self.busy(6)
        t = thread("T7")
        m = queued("T7", "m7")
        runs.waits_for_slot("T7", m)
        m["state"] = "deleted"
        store.procs.pop("B0")
        with mock.patch.object(runs, "start_run", self.fake_start):
            self.assertEqual(runs.free_slots(), [])
        self.assertNotIn("slotWait", t)

    def test_the_sweep_starts_waiting_threads_and_never_takes_them_for_stranded(self):
        self.busy(6)
        thread("T7", updated="2026-01-01T00:00:00")
        m = queued("T7", "m7")
        m["at"] = "2026-01-01T00:00:00"
        runs.waits_for_slot("T7", m)
        with store.lock:
            self.assertEqual(runs.stranded(), [])
        store.procs.pop("B0")
        with mock.patch.object(runs, "start_run", self.fake_start):
            self.assertEqual(runs.sweep_queue(), ["T7"])

    def test_the_setting_changes_the_cap_and_zero_means_none(self):
        self.busy(3)
        thread("T7")
        for value, waits in ((3, True), (4, False), (0, False), ("junk", False)):
            with mock.patch.object(config, "setting",
                                   lambda name, default=None, v=value: v if name == "local_runs_max" else default):
                self.assertEqual(runs.waits_for_slot("T7", queued("T7", f"m{value}")), waits, value)


if __name__ == "__main__":
    unittest.main()
