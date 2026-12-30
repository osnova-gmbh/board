"""The test worker count follows the host's memory, and no further local run starts while free memory is short.
26 Dec 2026: a 16 GB VPS board without swap ran out of memory twice in an hour; local_runs_max counted runs, not the
six pytest workers (about 2 GB each) every run could start."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-hostmem-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board on this file's own BOARD_DATA
from board import config, hostmem, runs, store

GB = 1024 ** 3


class DefaultWorkers(unittest.TestCase):
    def test_one_worker_per_four_gb_at_least_one_at_most_six(self):
        for total, want in ((2 * GB, 1), (4 * GB, 1), (8 * GB, 2), (16 * GB, 4), (24 * GB, 6), (64 * GB, 6)):
            with self.subTest(gb=total // GB):
                self.assertEqual(hostmem.default_workers(total), want)

    def test_an_unreadable_memory_keeps_the_old_default(self):
        with mock.patch.object(hostmem, "memory", return_value=None):
            self.assertEqual(hostmem.default_workers(), 6)
            self.assertIsNone(hostmem.available_mb())

    def test_this_host_reads_its_own_memory(self):
        mem = hostmem.memory()
        if sys.platform.startswith("linux") or sys.platform == "win32":
            self.assertIsNotNone(mem)
            total, free = mem
            self.assertGreater(total, 0)
            self.assertTrue(0 <= free <= total)


class Setting(unittest.TestCase):
    def setUp(self):
        self.settings = TMP / "settings.json"
        self.settings.write_text("{}", encoding="utf-8")
        patcher = mock.patch.object(config, "SETTINGS_FILE", self.settings)
        patcher.start()
        self.addCleanup(patcher.stop)
        saved = os.environ.pop("BOARD_TEST_WORKERS", None)
        if saved is not None:
            self.addCleanup(os.environ.__setitem__, "BOARD_TEST_WORKERS", saved)

    def test_without_a_setting_the_host_decides(self):
        with mock.patch.object(hostmem, "memory", return_value=(16 * GB, 8 * GB)):
            self.assertEqual(config.test_workers(), 4)
            self.assertEqual(runs.agent_env()["PYTEST_XDIST_AUTO_NUM_WORKERS"], "4")   # an agent's -n auto follows it

    def test_the_setting_and_the_environment_still_win(self):
        with mock.patch.object(hostmem, "memory", return_value=(16 * GB, 8 * GB)):
            self.settings.write_text(json.dumps({"test_workers": 3}), encoding="utf-8")
            self.assertEqual(config.test_workers(), 3)
            with mock.patch.dict(os.environ, {"BOARD_TEST_WORKERS": "2"}):
                self.assertEqual(config.test_workers(), 2)

    def test_pre_pr_check_takes_the_hosts_default_from_the_same_module(self):
        code = ("import sys; sys.path.insert(0, 'scripts'); import pre_pr_check, pathlib; "
                "print(pre_pr_check._host_default_workers(pathlib.Path(sys.argv[1])))")
        clean = {k: v for k, v in os.environ.items() if k not in ("BOARD_TEST_WORKERS", "PYTEST_XDIST_AUTO_NUM_WORKERS")}
        out = subprocess.run([sys.executable, "-c", code, str(HERE)], cwd=HERE, capture_output=True, text=True,
                             env=clean, timeout=60).stdout.strip()
        self.assertEqual(int(out), hostmem.default_workers())
        out = subprocess.run([sys.executable, "-c", code, str(TMP)], cwd=HERE, capture_output=True, text=True,
                             env=clean, timeout=60).stdout.strip()
        self.assertEqual(int(out), 6, "a folder without board/hostmem.py keeps the old default")


class MemoryFloor(unittest.TestCase):
    def setUp(self):
        self.settings = TMP / "floor.json"
        self.settings.write_text(json.dumps({"local_runs_max": 4}), encoding="utf-8")
        patcher = mock.patch.object(config, "SETTINGS_FILE", self.settings)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.thread = {"cloud": False}

    def capacity_with(self, running, free_mb):
        with mock.patch.object(runs, "local_running", return_value=running), \
                mock.patch.object(hostmem, "available_mb", return_value=free_mb):
            return runs.capacity("T1", self.thread)

    def test_short_memory_fills_the_local_pool_once_a_run_is_going(self):
        self.assertEqual(self.capacity_with(1, 1500), ("local", 1, 1))       # 1 of 1: the next run waits
        self.assertEqual(self.capacity_with(3, 100), ("local", 3, 3))

    def test_the_first_local_run_always_may_start(self):
        self.assertEqual(self.capacity_with(0, 100), ("local", 4, 0))

    def test_enough_memory_or_an_unreadable_one_leaves_the_cap(self):
        self.assertEqual(self.capacity_with(1, 4000), ("local", 4, 1))
        self.assertEqual(self.capacity_with(1, None), ("local", 4, 1))

    def test_the_floor_is_a_setting_and_zero_switches_it_off(self):
        self.settings.write_text(json.dumps({"local_runs_max": 4, "local_free_mb_min": 0}), encoding="utf-8")
        self.assertEqual(self.capacity_with(1, 10), ("local", 4, 1))
        self.settings.write_text(json.dumps({"local_runs_max": 4, "local_free_mb_min": 8000}), encoding="utf-8")
        self.assertEqual(self.capacity_with(1, 4000), ("local", 1, 1))

    def test_a_waiting_thread_says_why(self):
        with mock.patch.object(hostmem, "available_mb", return_value=500):
            self.assertIn("free memory under 2048 MB", runs.slot_text(2))
        with mock.patch.object(hostmem, "available_mb", return_value=9000):
            self.assertEqual(runs.slot_text(2), "waits for a free local slot (2 running)")

    def test_a_cloud_run_is_not_held_by_this_hosts_memory(self):
        with mock.patch.object(hostmem, "available_mb", return_value=10), store.lock:
            pool, _cap, _n = runs.capacity("T2", {"cloud": True, "engine": "claude"})
        self.assertNotEqual(pool, "local")


if __name__ == "__main__":
    unittest.main()
