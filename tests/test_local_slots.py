"""At most local_runs_max agent runs at once on this PC (default 16): a run beyond the cap waits in its thread's queue,
its row says "waits for a free local slot (16 running)", and it starts when a local run ends. The orchestrator's runs
and cloud threads don't count. No agent is started. Run:  python -I tests\\test_local_slots.py
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import time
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
# No floor of free memory for local runs here (0: off): what these tests check must not depend on how much memory the
# machine running them has free (CI runners were under the 2048 MB default). tests/test_host_memory.py tests the floor.
config.LOCAL_FREE_MB_MIN = 0


# This host's free memory is not under test here: a busy runner under the local_free_mb_min floor would cap local runs
# (runs.memory_short) and make these checks depend on the machine. The memory floor itself is not what these tests check.
_MEMORY = mock.patch.object(runs, "memory_short", return_value=False)


def setUpModule():
    _MEMORY.start()


def tearDownModule():
    _MEMORY.stop()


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
        runs._dead_seen.clear()
        runs._reserved.clear()
        self.addCleanup(runs._reserved.clear)
        self.decisions = []
        for patch in (mock.patch.object(store, "save_and_push"),
                      mock.patch.object(store, "log_decision", side_effect=self.decisions.append),
                      mock.patch.object(runs, "start_compact", side_effect=AssertionError("no run starts here"))):
            patch.start()
            self.addCleanup(patch.stop)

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

    def test_cloud_provider_capacity_and_fair_release(self):
        self.busy(1, cloud=True, cloudProvider="codex")
        with mock.patch.object(config, "setting", side_effect=lambda k, d: {"codex": 1} if k == "cloud_runs_max" else d), \
                mock.patch.object(runs, "start_run", self.fake_start):
            thread("T1", cloud=True, cloudProvider="codex")
            self.assertTrue(runs.waits_for_slot("T1", queued("T1", "m1")))
            thread("T2", cloud=True, cloudProvider="antigravity", slotWait={"msg": "m2", "since": "z"})
            queued("T2", "m2")
            self.assertEqual(runs.free_slots(), ["T2"])
            del store.procs["B0"]
            self.assertEqual(runs.free_slots(), ["T1"])

    def test_a_pool_that_fills_on_the_way_does_not_hold_back_the_other_pools(self):
        self.busy(15)                                    # one local slot free ...
        thread("T1", slotWait={"msg": "m1", "since": "a"})
        queued("T1", "m1")
        thread("T2", cloud=True, cloudProvider="codex", slotWait={"msg": "m2", "since": "b"})
        queued("T2", "m2")

        def start(tid, msg):
            if tid == "T1" and "B15" not in store.procs:   # ... which another run takes while T1 starts
                thread("B15", run="running")
                store.procs["B15"] = P()
            self.fake_start(tid, msg)
        with mock.patch.object(config, "setting", side_effect=lambda k, d: {"codex": 2} if k == "cloud_runs_max" else d), \
                mock.patch.object(runs, "start_run", start):
            self.assertEqual(runs.free_slots(), ["T2"])  # the cloud thread still starts
        self.assertIn("slotWait", store.state["threads"]["T1"])   # T1 waits again for its local slot
        self.assertEqual(self.started, ["T2"])

    def test_the_default_cap_is_sixteen_and_the_seventeenth_waits_with_a_note(self):
        self.assertEqual(runs.local_cap(), 16)
        self.busy(16)
        t = thread("T7")
        m = queued("T7", "m7")
        self.assertTrue(runs.waits_for_slot("T7", m))
        self.assertEqual(t["slotWait"]["text"], "waits for a free local slot (16 running)")
        self.assertEqual((m["state"], t["status"]), ("queued", "working"))

    def test_start_run_itself_holds_it_back(self):
        self.busy(16)
        thread("T7")
        m = queued("T7", "m7")
        with mock.patch.object(runs, "spawn", side_effect=AssertionError("must not start")):
            runs.start_run("T7", m)
        self.assertEqual(m["state"], "queued")
        self.assertIn("slotWait", store.state["threads"]["T7"])

    def test_under_the_cap_it_runs_and_an_old_wait_ends(self):
        self.busy(15)
        t = thread("T7", slotWait={"since": store.now(), "msg": "m7", "text": "x"})
        self.assertFalse(runs.waits_for_slot("T7", queued("T7", "m7")))
        self.assertNotIn("slotWait", t)

    def test_the_orchestrator_and_cloud_threads_are_exempt(self):
        self.busy(16)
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
        self.busy(16)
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
        self.busy(16)
        t = thread("T7")
        m = queued("T7", "m7")
        runs.waits_for_slot("T7", m)
        m["state"] = "deleted"
        store.procs.pop("B0")
        with mock.patch.object(runs, "start_run", self.fake_start):
            self.assertEqual(runs.free_slots(), [])
        self.assertNotIn("slotWait", t)

    def test_the_sweep_starts_waiting_threads_and_never_takes_them_for_stranded(self):
        self.busy(16)
        thread("T7", updated="2026-01-01T00:00:00")
        m = queued("T7", "m7")
        m["at"] = "2026-01-01T00:00:00"
        runs.waits_for_slot("T7", m)
        with store.lock:
            self.assertEqual(runs.stranded(), [])
        store.procs.pop("B0")
        with mock.patch.object(runs, "start_run", self.fake_start):
            self.assertEqual(runs.sweep_queue(), ["T7"])

    def test_the_setting_changes_the_cap_and_zero_restores_the_default(self):
        self.busy(3)
        thread("T7")
        for value, waits in ((3, True), (4, False), (0, False), ("junk", False)):
            with mock.patch.object(config, "setting",
                                   lambda name, default=None, v=value: v if name == "local_runs_max" else default):
                if value == 0:
                    self.assertEqual(runs.local_cap(), 16)
                self.assertEqual(runs.waits_for_slot("T7", queued("T7", f"m{value}")), waits, value)

    # a slot whose holder died: the wait has a deadline (the run's own silence bound), then the holders are checked

    def real_holder(self, tid, ends):
        """A real process held in procs: one that has ended (never released by its reader) or one that still runs."""
        code = "pass" if ends else "import time; time.sleep(120)"
        p = subprocess.Popen([sys.executable, "-c", code])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        if ends:
            p.wait()
        thread(tid, run="running", pid=p.pid)
        store.procs[tid] = p
        return p

    def waiter(self, ago_s):
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))
        t = thread("T7")
        with mock.patch.object(store, "now", return_value=since):
            self.assertTrue(runs.waits_for_slot("T7", queued("T7", "m7")))
        return t

    def full_with(self, dead_ids, live=0):
        self.busy(16 - len(dead_ids) - live)
        for tid in dead_ids:
            self.real_holder(tid, ends=True)
        for i in range(live):
            self.real_holder(f"L{i}", ends=False)

    def test_a_dead_holder_is_let_go_after_the_deadline_and_the_waiter_starts(self):
        self.full_with(["D1"])
        t = self.waiter(runs.slot_wait_deadline() + 60)
        self.decisions.clear()
        runs._dead_seen["D1"] = time.time() - runs.GIVE_UP - 1     # found gone on an earlier pass
        with mock.patch.object(runs, "start_run", self.fake_start):
            self.assertEqual(runs.free_slots(), ["T7"])
        self.assertNotIn("D1", store.procs)
        self.assertNotIn("slotWait", t)
        line = next(d for d in self.decisions if d["decision"] == "slot-wait-checked")
        self.assertEqual(line["thread"], "T7")
        self.assertIn("D1", line["reason"])

    def test_a_holder_just_found_gone_is_given_a_pass_before_its_slot_is_taken(self):
        self.full_with(["D1"])
        self.waiter(runs.slot_wait_deadline() + 60)
        with mock.patch.object(runs, "start_run", self.fake_start):
            self.assertEqual(runs.free_slots(), [])                # first sight: its reader may still be closing it
            self.assertIn("D1", store.procs)
            self.assertIn("D1", runs._dead_seen)
            runs._dead_seen["D1"] -= runs.GIVE_UP + 1
            self.assertEqual(runs.free_slots(), ["T7"])
        self.assertNotIn("D1", store.procs)

    def test_a_wait_inside_its_deadline_checks_no_holder(self):
        self.full_with(["D1"])
        t = self.waiter(runs.slot_wait_deadline() - 600)
        with mock.patch.object(runs, "start_run", self.fake_start):
            self.assertEqual(runs.free_slots(), [])
        self.assertIn("D1", store.procs)
        self.assertEqual(runs._dead_seen, {})
        self.assertNotIn("checked", t["slotWait"])
        self.assertEqual(self.decisions[-1]["decision"], "slot-wait")

    def test_live_holders_keep_their_slots_and_the_wait_says_it_was_checked_once_per_deadline(self):
        self.full_with([], live=2)
        t = self.waiter(runs.slot_wait_deadline() + 60)
        self.decisions.clear()
        with mock.patch.object(runs, "start_run", self.fake_start):
            self.assertEqual(runs.free_slots(), [])
            self.assertEqual(runs.free_slots(), [])
        self.assertTrue({"L0", "L1"} <= set(store.procs))
        self.assertIn("every holder still runs", t["slotWait"]["text"])
        checks = [d for d in self.decisions if d["decision"] == "slot-wait-checked"]
        self.assertEqual(len(checks), 1, "one line per deadline, not one per pass")
        self.assertIn("waiting goes on", checks[0]["reason"])

    def test_a_reservation_nobody_is_starting_is_dropped(self):
        self.busy(15)
        runs._reserved.add("GHOST")                              # admitted once, its start never ended
        thread("GHOST")
        self.waiter(runs.slot_wait_deadline() + 60)
        self.assertEqual(runs.local_running(), 16)
        with mock.patch.object(runs, "start_run", self.fake_start):
            self.assertEqual(runs.free_slots(), ["T7"])
        self.assertNotIn("GHOST", runs._reserved)


if __name__ == "__main__":
    unittest.main()
