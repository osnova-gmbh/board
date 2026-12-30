"""Folder housekeeping that fails closed (board/diskjobs.py), the measured readings in the housekeeping log
(board/housekeeping.py), the low-disk threshold check (board/runsettings.py) and the health report's footprint
(scripts/health_report.py). Real folders, links, files and settings; the only patched call is the OS' own scandir/lstat,
to make a folder unreadable or a path a Windows reparse point, which this PC may not be able to produce for real.
Run:  python -I -m pytest tests/test_housekeeping_fail_closed.py
"""
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-hk-closed-test-"))
os.environ["BOARD_DATA"] = str(TMP / "data-default")
os.environ["BOARD_SETTINGS"] = str(TMP / "board-settings.json")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, diskjobs, housekeeping, memjobs, runsettings
assert config.DATA == TMP / "data-default", "tests must never touch the real data folder"

DAY = 86400
_spec = importlib.util.spec_from_file_location("health_report_under_test", HERE / "scripts" / "health_report.py")
health_report = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(health_report)


def old(path, days=30):
    t = time.time() - days * DAY
    for p in [path, *pathlib.Path(path).rglob("*")]:
        if not pathlib.Path(p).is_symlink():
            os.utime(p, (t, t))


def can_link():
    probe = TMP / "probe-link"
    try:
        probe.symlink_to(TMP, target_is_directory=True)
    except (OSError, NotImplementedError):
        return False
    probe.unlink()
    return True


class Folders(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        self.here = self.root / "board"
        self.data = self.root / "data"
        (self.here / ".scratch").mkdir(parents=True)
        self.data.mkdir()
        self.scratch = self.here / ".scratch"

    def ctx(self):
        return memjobs.Ctx(host=memjobs.Host(), threads={}, data=self.data, here=self.here, settings={})

    def entry(self, name="run", files=("a.txt",)):
        d = self.scratch / name
        d.mkdir()
        for f in files:
            (d / f).write_text("x")
        old(d)
        return d

    def test_an_unreadable_subfolder_is_never_judged_stale_or_removed(self):
        d = self.entry()
        (d / "sub").mkdir()
        (d / "sub" / "keep.txt").write_text("k")
        old(d)
        real_scandir = os.scandir

        def scandir(p):
            if pathlib.Path(p).name == "sub":
                raise PermissionError(13, "denied", str(p))
            return real_scandir(p)
        with mock.patch.object(diskjobs.os, "scandir", scandir):
            self.assertIsNone(diskjobs._walk(d))
            res = diskjobs.old_scratch(self.ctx(), dry=False)
        self.assertEqual(res["actions"], [])
        self.assertEqual([x["target"] for x in res["left"]], ["run"])
        self.assertTrue((d / "sub" / "keep.txt").is_file())

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs a user the OS can refuse")
    def test_a_folder_the_os_refuses_to_list_stays(self):
        d = self.entry()
        (d / "sub").mkdir()
        (d / "sub" / "keep.txt").write_text("k")
        old(d)
        (d / "sub").chmod(0)
        try:
            res = diskjobs.old_scratch(self.ctx(), dry=False)
        finally:
            (d / "sub").chmod(0o700)
        self.assertEqual(res["actions"], [])
        self.assertTrue((d / "sub" / "keep.txt").is_file())

    @unittest.skipUnless(can_link(), "needs symlinks")
    def test_a_path_that_does_not_resolve_is_never_a_child(self):
        loop = self.scratch / "loop"
        loop.symlink_to(loop)
        self.assertIsNone(diskjobs._real(loop))
        self.assertFalse(diskjobs._child_of(loop, self.scratch))
        plain = self.entry("plain")
        self.assertTrue(diskjobs._child_of(plain, self.scratch))
        self.assertFalse(diskjobs._child_of(plain, self.root / "elsewhere"))

    def test_a_reparse_point_is_no_child_and_is_not_walked(self):
        d = self.entry()
        (d / "inner").mkdir()
        (d / "inner" / "f.txt").write_text("1234")
        junction = d / "inner"
        real_is_link = diskjobs.cleanup._is_link
        marked = lambda p: pathlib.Path(p) in (junction, d) or real_is_link(p)
        with mock.patch.object(diskjobs.cleanup, "_is_link", marked):
            self.assertFalse(diskjobs._child_of(d, self.scratch))
            res = diskjobs.old_scratch(self.ctx(), dry=False)
        self.assertEqual(res["actions"], [])
        self.assertTrue((d / "inner" / "f.txt").is_file())
        with mock.patch.object(diskjobs.cleanup, "_is_link", lambda p: pathlib.Path(p) == junction or real_is_link(p)):
            walked = diskjobs._walk(d)
        self.assertEqual(walked[1], 1)                      # only a.txt: the folder behind the junction is not counted

    @unittest.skipUnless(can_link(), "needs symlinks")
    def test_a_folder_swapped_for_a_link_after_it_was_judged_is_not_removed(self):
        d = self.entry()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "precious.txt").write_text("p")
        remove = diskjobs._remover(d, self.scratch, 1)
        import shutil
        shutil.rmtree(d)
        d.symlink_to(outside, target_is_directory=True)
        ok, freed, _why = remove()
        self.assertFalse(ok)
        self.assertEqual(freed, 0)
        self.assertTrue((outside / "precious.txt").is_file())

    def test_a_plain_old_entry_with_a_read_only_file_is_removed(self):
        d = self.entry(files=("ro.txt",))
        (d / "ro.txt").chmod(0o444)
        res = diskjobs.old_scratch(self.ctx(), dry=False)
        self.assertEqual([a["target"] for a in res["actions"]], ["run"])
        self.assertFalse(d.exists())

    def test_an_unreadable_backup_folder_is_left_not_ranked(self):
        folder = self.data / "backups"
        folder.mkdir()
        b = folder / "b1"
        (b / "sub").mkdir(parents=True)
        (b / "sub" / "f").write_text("f")
        old(b)
        real_scandir = os.scandir

        def scandir(p):
            if pathlib.Path(p).name == "sub":
                raise PermissionError(13, "denied", str(p))
            return real_scandir(p)
        with mock.patch.object(diskjobs.os, "scandir", scandir):
            res = diskjobs.old_backups(self.ctx(), dry=False)
        self.assertEqual(res["actions"], [])
        self.assertTrue((b / "sub" / "f").is_file())


class HousekeepingLog(unittest.TestCase):
    def test_a_real_run_logs_what_the_job_measured(self):
        class Win(memjobs.Host):
            windows = True

            def powershell(self, script, timeout=120):
                return 0, json.dumps({"pool": 123456789, "boot": time.time() - 3600, "drivers": []})
        data = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        ctx = memjobs.Ctx(host=Win(), threads={}, data=data, here=HERE, settings={})
        housekeeping.run("kernel-memory", dry=False, ctx=ctx)
        runs = [e for e in housekeeping.read_log(data) if e.get("run") and e.get("job") == "kernel-memory"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["measured"]["nonPagedPoolBytes"], 123456789)
        self.assertGreaterEqual(runs[0]["measured"]["uptimeS"], 3599)

    def test_a_run_that_measured_nothing_logs_no_reading(self):
        data = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        ctx = memjobs.Ctx(host=memjobs.Host(), threads={}, data=data, here=HERE, settings={})
        housekeeping.run("old-scratch", dry=False, ctx=ctx)
        runs = [e for e in housekeeping.read_log(data) if e.get("run")]
        self.assertTrue(runs)
        self.assertTrue(all("measured" not in e for e in runs))


class StorageThresholds(unittest.TestCase):
    def test_the_warning_can_be_zero_while_the_critical_threshold_stays_above_zero(self):
        self.assertEqual(runsettings.save("storage.warn_free_gb", 20), "")
        self.assertEqual(runsettings.save("storage.critical_free_gb", 5), "")
        self.assertEqual(runsettings.save("storage.warn_free_gb", 0), "")
        raw, _ = runsettings._read()
        self.assertEqual(runsettings.current(raw, runsettings.by_key("storage.warn_free_gb"))[0], 0)
        self.assertEqual(runsettings.current(raw, runsettings.by_key("storage.critical_free_gb"))[0], 5)

    def test_a_critical_threshold_above_a_set_warning_is_still_refused(self):
        self.assertEqual(runsettings.save("storage.warn_free_gb", 10), "")
        self.assertIn("less than or equal", runsettings.save("storage.critical_free_gb", 30))


class Footprint(unittest.TestCase):
    def test_links_and_reparse_points_are_not_counted(self):
        root = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        (root / "real").mkdir()
        (root / "real" / "a.bin").write_bytes(b"x" * 10)
        (root / "junction").mkdir()
        (root / "junction" / "b.bin").write_bytes(b"x" * 100)
        (root / "mark.bin").write_bytes(b"x" * 1000)
        plain = health_report.folder_footprint(root)
        self.assertEqual((plain["bytes"], plain["files"]), (1110, 3))
        real_lstat = os.lstat

        class Reparse:
            def __init__(self, st):
                self._st = st
                self.st_file_attributes = 0x400

            def __getattr__(self, k):
                return getattr(self._st, k)

        def lstat(p, *a, **k):
            st = real_lstat(p, *a, **k)
            return Reparse(st) if pathlib.Path(p) in (root / "junction", root / "mark.bin") else st
        with mock.patch.object(health_report.os, "lstat", lstat):
            got = health_report.folder_footprint(root)
        self.assertEqual((got["bytes"], got["files"]), (10, 1))

    def test_symlinks_are_still_skipped(self):
        if not can_link():
            self.skipTest("needs symlinks")
        root = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        other = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        (other / "big.bin").write_bytes(b"x" * 500)
        (root / "l").symlink_to(other, target_is_directory=True)
        (root / "f.bin").write_bytes(b"x" * 5)
        got = health_report.folder_footprint(root)
        self.assertEqual((got["bytes"], got["files"]), (5, 1))


if __name__ == "__main__":
    unittest.main()
