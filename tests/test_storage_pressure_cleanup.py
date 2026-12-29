"""Real behavioral tests for disk-pressure thresholds across drive sizes and opt-in Antigravity CLI cleanup safety.

Pressure: the byte caps on the percentage thresholds keep a 2 TB+ drive with ~300 GB free quiet, while small VPS-class
disks and genuinely low free space on any drive still warn/critical. Antigravity CLI: ``conversations/`` and ``brain/``
are pruned only when opted in, only past the age cutoff, never when active or modified after the scan, and never
outside those two folders (sibling ``brain``/``scratch`` trees and symlinked paths stay untouched). Uses real files.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-storage-pressure-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import cleanup, config, storage, store

assert config.DATA == TMP, "tests must never touch the real data folder"

GIB = 1024 ** 3
DAY = 86400
NO_PATHS: dict[str, object] = {
    "repo_roots": [], "scratch_dirs": [], "cache_paths": {}, "include_global_caches": False,
    "categories": ("agy_cli_history",),
}


def _age(path: pathlib.Path, age_s: float) -> None:
    when = time.time() - age_s
    if path.is_dir() and not path.is_symlink():
        for dirpath, dirnames, filenames in os.walk(path, topdown=False, followlinks=False):
            for name in filenames + dirnames:
                child = pathlib.Path(dirpath) / name
                if not child.is_symlink():
                    os.utime(child, (when, when))
    if not path.is_symlink():
        os.utime(path, (when, when))


class PressureThresholdsByDriveSize(unittest.TestCase):
    def setUp(self) -> None:
        self.pol = storage.storage_policy({})

    def level(self, free_gb: float, total_gb: float, pol: dict | None = None) -> str:
        return storage._pressure_level(int(free_gb * GIB), int(total_gb * GIB), pol or self.pol)

    def test_small_vps_drive_uses_absolute_and_percent_thresholds(self) -> None:
        for free, want in ((30, "ok"), (16, "ok"), (15, "warn"), (8, "warn"), (5, "critical"), (1, "critical"), (0, "critical")):
            self.assertEqual(self.level(free, 40), want, f"{free} GB free of 40 GB")

    def test_medium_drive(self) -> None:
        for free, want in ((100, "ok"), (76, "ok"), (60, "ok"), (50, "warn"), (30, "warn"), (25, "critical"), (10, "critical")):
            self.assertEqual(self.level(free, 500), want, f"{free} GB free of 500 GB")
        # 15% of 500 GB is 75 GB, but the byte cap (50 GB) keeps 60-75 GB free quiet
        self.assertEqual(self.level(70, 500), "ok")

    def test_large_drive_300gb_free_is_not_a_false_warning(self) -> None:
        for total in (2048, 4096, 8192):
            for free in (300, 150, 100, 51):
                self.assertEqual(self.level(free, total), "ok", f"{free} GB free of {total} GB")

    def test_large_drive_genuine_low_space_still_triggers(self) -> None:
        self.assertEqual(self.level(50, 2048), "warn")
        self.assertEqual(self.level(40, 2048), "warn")
        self.assertEqual(self.level(26, 2048), "warn")
        self.assertEqual(self.level(25, 2048), "critical")
        self.assertEqual(self.level(4, 2048), "critical")
        self.assertEqual(self.level(0, 2048), "critical")
        self.assertEqual(self.level(0, 8192), "critical")

    def test_zero_total_reports_ok_unless_absolute_bytes_are_low(self) -> None:
        self.assertEqual(storage._pressure_level(300 * GIB, 0, self.pol), "ok")
        self.assertEqual(storage._pressure_level(2 * GIB, 0, self.pol), "critical")

    def test_caps_are_overridable_and_zero_means_uncapped_percent(self) -> None:
        uncapped = storage.storage_policy({"warn_pct_max_free_gb": 0, "critical_pct_max_free_gb": 0})
        self.assertEqual(self.level(300, 2048, uncapped), "warn")
        self.assertEqual(self.level(100, 2048, uncapped), "critical")
        tight = storage.storage_policy({"warn_pct_max_free_gb": 20, "critical_pct_max_free_gb": 10})
        self.assertEqual(self.level(40, 2048, tight), "ok")
        self.assertEqual(self.level(20, 2048, tight), "warn")
        self.assertEqual(self.level(10, 2048, tight), "critical")

    def test_disabling_warn_keeps_critical_thresholds(self) -> None:
        # warn_* = 0 disables the warn level only; a configured critical threshold must not be zeroed with it.
        pol = storage.storage_policy({"warn_free_gb": 0, "warn_free_pct": 0})
        self.assertEqual(pol["critical_free_gb"], storage.DEFAULT_CRITICAL_FREE_GB)
        self.assertEqual(pol["critical_free_pct"], storage.DEFAULT_CRITICAL_FREE_PCT)
        self.assertEqual(self.level(4, 40, pol), "critical")
        self.assertEqual(self.level(10, 40, pol), "ok")
        self.assertEqual(self.level(1, 2048, pol), "critical")

    def test_critical_never_exceeds_warn_when_both_are_set(self) -> None:
        pol = storage.storage_policy({"warn_free_gb": 10, "critical_free_gb": 40, "warn_free_pct": 8, "critical_free_pct": 20})
        self.assertEqual((pol["warn_free_gb"], pol["critical_free_gb"]), (10.0, 10.0))
        self.assertEqual((pol["warn_free_pct"], pol["critical_free_pct"]), (8.0, 8.0))

    def test_junk_policy_values_fall_back_to_defaults(self) -> None:
        pol = storage.storage_policy({"warn_free_gb": "lots", "critical_free_gb": float("nan"), "warn_free_pct": True})
        self.assertEqual(pol["warn_free_gb"], storage.DEFAULT_WARN_FREE_GB)
        self.assertEqual(pol["critical_free_gb"], storage.DEFAULT_CRITICAL_FREE_GB)
        self.assertEqual(pol["warn_free_pct"], storage.DEFAULT_WARN_FREE_PCT)

    def test_real_volume_snapshot_follows_policy(self) -> None:
        quiet = storage.storage_policy({
            "warn_free_gb": 0, "critical_free_gb": 0, "warn_free_pct": 0, "critical_free_pct": 0,
        })
        snap = storage.disk_pressure([TMP, TMP / "missing" / "deeper"], policy=quiet)
        self.assertEqual(snap["level"], "ok")
        self.assertEqual(len(snap["volumes"]), 1, "a path on the same volume is measured once")
        free_gb = shutil.disk_usage(TMP).free / GIB
        loud = storage.storage_policy({"warn_free_gb": free_gb + 20, "critical_free_gb": free_gb + 10})
        self.assertEqual(storage.disk_pressure([TMP], policy=loud)["level"], "critical")
        warn_only = storage.storage_policy({"warn_free_gb": free_gb + 20, "critical_free_gb": 0, "critical_free_pct": 0})
        self.assertEqual(storage.disk_pressure([TMP], policy=warn_only)["level"], "warn")

    def test_watch_tick_stays_silent_when_not_under_pressure(self) -> None:
        quiet = {"warn_free_gb": 0, "critical_free_gb": 0, "warn_free_pct": 0, "critical_free_pct": 0}
        before = len((store.state.get("orchEvents") or {}).get("pending") or [])
        out = storage.pressure_watch_tick(now=time.time(), force=True, paths=[TMP], policy_override=quiet)
        self.assertEqual(out["level"], "ok")
        self.assertFalse(out["cleaned"])
        self.assertFalse(out["notified"])
        self.assertEqual(len((store.state.get("orchEvents") or {}).get("pending") or []), before)


class AgyCliOptInCleanup(unittest.TestCase):
    OLD = 30 * DAY
    SID_OLD = "aaaaaaaa-1111-2222-3333-444444444444"
    SID_NEW = "bbbbbbbb-1111-2222-3333-444444444444"

    def setUp(self) -> None:
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="storage-agy-pressure-"))
        self.addCleanup(shutil.rmtree, self.work, True)
        self.saved_threads = json.loads(json.dumps(store.state.get("threads") or {}))
        self.saved_log = cleanup.LOG
        cleanup.LOG = TMP / f"cleanup-{self.id().rsplit('.', 1)[-1]}.jsonl"
        store.state["threads"] = {}
        store.procs.clear()
        self.addCleanup(self._restore)
        self.gemini = self.work / ".gemini"
        self.root = self.gemini / "antigravity-cli"
        self.conv = self.root / "conversations"
        self.brain = self.root / "brain"
        self.conv.mkdir(parents=True)
        self.brain.mkdir()

    def _restore(self) -> None:
        store.state["threads"] = self.saved_threads
        cleanup.LOG = self.saved_log
        store.procs.clear()

    def inv(self, **policy: object) -> dict:
        return storage.inventory(agy_cli_dir=self.root, pressure_override="critical", policy_override=policy or None, **NO_PATHS)["categories"]["agy_cli_history"]

    def prune(self, **policy: object) -> dict:
        return storage.prune(dry_run=False, agy_cli_dir=self.root, pressure_override="critical", policy_override=policy or None, **NO_PATHS)

    def test_disabled_by_default_and_by_empty_settings(self) -> None:
        self.assertFalse(storage.storage_policy({})["agy_cli_cleanup"])
        self.assertFalse(storage.storage_policy({"agy_cli_cleanup": "yes"})["agy_cli_cleanup"])
        old = self.conv / f"{self.SID_OLD}.pb"
        old.write_bytes(b"x" * 100)
        _age(old, self.OLD)
        cat = self.inv()
        self.assertFalse(cat["optInEnabled"])
        self.assertEqual(cat["eligibleCount"], 0)
        self.assertEqual(cat["items"][0]["reason"], "opt-in disabled")
        out = self.prune()
        self.assertEqual(out["removed"], [])
        self.assertEqual(out["freedBytes"], 0)
        self.assertTrue(old.exists())

    def test_age_cutoff_is_strict_and_pressure_does_not_shorten_it(self) -> None:
        cut = int(storage.DEFAULT_AGY_CLI_MIN_AGE_DAYS * DAY)
        names = {}
        for label, age in (("fresh", 60), ("hours", 2 * 3600), ("just_under", cut - 3600), ("just_over", cut + 3600), ("ancient", 365 * DAY)):
            f = self.conv / f"{label}.pb"
            f.write_bytes(b"y" * 10)
            _age(f, age)
            names[label] = f
        out = self.prune(agy_cli_cleanup=True)
        self.assertEqual({r["name"] for r in out["removed"]}, {"just_over.pb", "ancient.pb"})
        for label in ("fresh", "hours", "just_under"):
            self.assertTrue(names[label].exists(), label)
        # a longer configured cutoff protects what the default would remove
        g = self.conv / "old_but_in_window.pb"
        g.write_bytes(b"z")
        _age(g, 20 * DAY)
        self.assertEqual(self.prune(agy_cli_cleanup=True, agy_cli_min_age_days=60)["removed"], [])
        self.assertTrue(g.exists())
        # the minimum configurable cutoff is one day, never zero
        self.assertEqual(storage.storage_policy({"agy_cli_min_age_days": 0})["agy_cli_min_age_days"], 1.0)

    def test_recent_file_inside_old_conversation_dir_keeps_the_whole_entry(self) -> None:
        d = self.brain / self.SID_OLD
        (d / "logs").mkdir(parents=True)
        (d / "logs" / "old.txt").write_text("old", encoding="utf-8")
        (d / "logs" / "live.txt").write_text("live", encoding="utf-8")
        _age(d, self.OLD)
        os.utime(d / "logs" / "live.txt", None)
        out = self.prune(agy_cli_cleanup=True)
        self.assertEqual(out["removed"], [])
        self.assertTrue((d / "logs" / "old.txt").exists())
        item = self.inv(agy_cli_cleanup=True)["items"][0]
        self.assertEqual(item["reason"], "below min age")

    def test_active_threads_keep_their_conversations_even_when_old(self) -> None:
        for sid in (self.SID_OLD, self.SID_NEW):
            (self.conv / f"{sid}.pb").write_bytes(b"c")
            (self.brain / sid).mkdir()
            (self.brain / sid / "plan.md").write_text("p", encoding="utf-8")
            _age(self.conv / f"{sid}.pb", self.OLD)
            _age(self.brain / sid, self.OLD)
        store.state["threads"] = {
            "t-working": {"status": "work", "agy_sid": self.SID_OLD},
            "t-done": {"status": "done", "agy_sid": self.SID_NEW},
        }
        out = self.prune(agy_cli_cleanup=True)
        self.assertEqual({r["name"] for r in out["removed"]}, {f"{self.SID_NEW}.pb", self.SID_NEW})
        self.assertTrue((self.conv / f"{self.SID_OLD}.pb").exists())
        self.assertTrue((self.brain / self.SID_OLD / "plan.md").exists())

    def test_entry_touched_after_the_scan_is_not_deleted(self) -> None:
        f = self.conv / f"{self.SID_OLD}.pb"
        f.write_bytes(b"conversation")
        _age(f, self.OLD)
        d = self.brain / self.SID_OLD
        d.mkdir()
        (d / "a.txt").write_text("a", encoding="utf-8")
        _age(d, self.OLD)
        report = self.inv(agy_cli_cleanup=True)
        self.assertEqual(report["eligibleCount"], 2)
        pol = storage.storage_policy({"agy_cli_cleanup": True})
        os.utime(f, None)                                   # the CLI appends to the conversation after the scan
        (d / "b.txt").write_text("new", encoding="utf-8")   # and writes a new brain file
        for item in report["items"]:
            got, why = storage._remove_agy_cli_item(item, pol)
            self.assertEqual((got, why), (0, "modified since scan"), item["name"])
        self.assertTrue(f.exists())
        self.assertTrue((d / "b.txt").exists())

    def test_never_escapes_into_sibling_folders(self) -> None:
        sibling_brain = self.gemini / "antigravity" / "brain"
        sibling_scratch = self.gemini / "antigravity" / "scratch"
        cli_scratch = self.root / "scratch"
        cli_cache = self.root / "cache"
        keep = []
        for d in (sibling_brain, sibling_scratch, cli_scratch, cli_cache):
            d.mkdir(parents=True)
            f = d / f"{self.SID_OLD}.pb"
            f.write_bytes(b"keep")
            sub = d / self.SID_OLD
            sub.mkdir()
            (sub / "x.txt").write_text("keep", encoding="utf-8")
            _age(f, self.OLD)
            _age(sub, self.OLD)
            keep += [f, sub / "x.txt"]
        top = self.root / "settings.json"
        top.write_text("{}", encoding="utf-8")
        _age(top, self.OLD)
        keep.append(top)
        target = self.conv / f"{self.SID_OLD}.pb"
        target.write_bytes(b"remove")
        _age(target, self.OLD)
        out = self.prune(agy_cli_cleanup=True)
        self.assertEqual([r["name"] for r in out["removed"]], [target.name])
        for p in keep:
            self.assertTrue(p.exists(), p)
        sections = {i["section"] for i in self.inv(agy_cli_cleanup=True)["items"]}
        self.assertLessEqual(sections, {"conversations", "brain"})

    def test_forged_items_outside_the_sections_are_refused(self) -> None:
        pol = storage.storage_policy({"agy_cli_cleanup": True})
        outside = self.root / "cache" / "old.bin"
        outside.parent.mkdir()
        outside.write_bytes(b"data")
        _age(outside, self.OLD)
        sibling = self.gemini / "antigravity" / "brain"
        sibling.mkdir(parents=True)
        victim = sibling / "victim.pb"
        victim.write_bytes(b"data")
        _age(victim, self.OLD)
        for path, section in ((outside, "conversations"), (victim, "brain"), (self.conv / ".." / "cache" / "old.bin", "conversations")):
            item = {"path": str(path), "section": section, "root": str(self.root), "sectionRoot": str(self.root / section), "bytes": 4}
            got, why = storage._remove_agy_cli_item(item, pol)
            self.assertEqual(got, 0, str(path))
            self.assertEqual(why, "outside agy cli section", str(path))
        self.assertEqual(storage._remove_agy_cli_item({"path": str(outside), "section": "cache", "root": str(self.root), "sectionRoot": str(self.root / "cache")}, pol)[1], "invalid agy cli item")
        self.assertEqual(storage._remove_agy_cli_item({"path": str(outside), "section": "brain", "root": str(self.root), "sectionRoot": str(self.brain)}, storage.storage_policy({}))[1], "opt-in disabled")
        self.assertTrue(outside.exists() and victim.exists())

    def test_missing_root_and_sections_are_graceful(self) -> None:
        gone = self.work / "nowhere" / ".gemini" / "antigravity-cli"
        report = storage.inventory(agy_cli_dir=gone, policy_override={"agy_cli_cleanup": True}, **NO_PATHS)["categories"]["agy_cli_history"]
        self.assertEqual((report["items"], report["root"]), ([], ""))
        self.assertIsNone(storage.discover_agy_cli_root(explicit_dir=gone))
        self.assertIsNone(storage.discover_agy_cli_root(explicit_dir=""))
        file_root = self.work / "a-file"
        file_root.write_text("x", encoding="utf-8")
        self.assertIsNone(storage.discover_agy_cli_root(explicit_dir=file_root))
        out = storage.prune(dry_run=False, agy_cli_dir=gone, policy_override={"agy_cli_cleanup": True}, **NO_PATHS)
        self.assertEqual((out["removed"], out["failed"]), ([], []))
        # root exists but neither section does, or one section is a plain file
        shutil.rmtree(self.conv)
        shutil.rmtree(self.brain)
        self.brain.write_text("not a dir", encoding="utf-8")
        self.assertEqual(self.inv(agy_cli_cleanup=True)["items"], [])
        self.assertEqual(self.prune(agy_cli_cleanup=True)["removed"], [])

    def test_symlinks_are_never_followed_or_deleted(self) -> None:
        outside = self.work / "outside"
        outside.mkdir()
        precious = outside / "precious.txt"
        precious.write_text("keep", encoding="utf-8")
        _age(precious, self.OLD)
        _age(outside, self.OLD)
        try:
            (self.conv / "link-dir").symlink_to(outside, target_is_directory=True)
            (self.conv / "link-file.pb").symlink_to(precious)
            (self.brain / "dangling").symlink_to(self.work / "does-not-exist")
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        for link in (self.conv / "link-dir", self.conv / "link-file.pb", self.brain / "dangling"):
            if os.utime in os.supports_follow_symlinks:
                os.utime(link, (time.time() - self.OLD,) * 2, follow_symlinks=False)
        cat = self.inv(agy_cli_cleanup=True)
        self.assertEqual(cat["eligibleCount"], 0)
        self.assertTrue(all(i["reason"] == "symlink or junction" for i in cat["items"]), cat["items"])
        out = self.prune(agy_cli_cleanup=True)
        self.assertEqual(out["removed"], [])
        self.assertTrue(precious.exists() and outside.exists())
        self.assertTrue((self.conv / "link-dir").is_symlink() and (self.brain / "dangling").is_symlink())

    def test_symlinked_root_gemini_folder_and_sections_are_ignored(self) -> None:
        real = self.work / "real-state"
        (real / "conversations").mkdir(parents=True)
        victim = real / "conversations" / "old.pb"
        victim.write_bytes(b"keep")
        _age(victim, self.OLD)
        link_root = self.work / "linked-cli"
        try:
            link_root.symlink_to(real, target_is_directory=True)
            shutil.rmtree(self.conv)
            self.conv.symlink_to(real / "conversations", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        self.assertIsNone(storage.discover_agy_cli_root(explicit_dir=link_root))
        out = storage.prune(dry_run=False, agy_cli_dir=link_root, policy_override={"agy_cli_cleanup": True}, **NO_PATHS)
        self.assertEqual(out["removed"], [])
        self.assertEqual(self.inv(agy_cli_cleanup=True)["items"], [])
        self.assertEqual(self.prune(agy_cli_cleanup=True)["removed"], [])
        self.assertTrue(victim.exists())

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs POSIX permissions as non-root")
    def test_unreadable_entries_do_not_crash_or_delete_other_data(self) -> None:
        locked = self.brain / self.SID_OLD
        (locked / "inner").mkdir(parents=True)
        (locked / "inner" / "f.txt").write_text("f", encoding="utf-8")
        _age(locked, self.OLD)
        ok = self.conv / f"{self.SID_NEW}.pb"
        ok.write_bytes(b"ok")
        _age(ok, self.OLD)
        os.chmod(locked / "inner", 0)
        self.addCleanup(os.chmod, locked / "inner", 0o700)
        items = {i["name"]: i for i in self.inv(agy_cli_cleanup=True)["items"]}
        self.assertEqual(items[self.SID_OLD]["reason"], "scan truncated")
        out = self.prune(agy_cli_cleanup=True)
        self.assertEqual([r["name"] for r in out["removed"]], [ok.name])
        self.assertFalse(ok.exists())
        self.assertTrue(locked.exists())
        self.assertEqual(out["failed"], [])

    def test_default_root_comes_from_home_not_a_hardcoded_path(self) -> None:
        saved = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE", "BOARD_AGY_CLI_DIR")}
        def restore() -> None:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.addCleanup(restore)
        os.environ.pop("BOARD_AGY_CLI_DIR", None)
        os.environ["HOME"] = os.environ["USERPROFILE"] = str(self.work)
        self.assertEqual(storage.discover_agy_cli_root(policy=storage.storage_policy({})), self.root.resolve())
        os.environ["HOME"] = os.environ["USERPROFILE"] = str(self.work / "empty-home")
        self.assertIsNone(storage.discover_agy_cli_root(policy=storage.storage_policy({})))
        os.environ["BOARD_AGY_CLI_DIR"] = str(self.root)
        self.assertEqual(storage.discover_agy_cli_root(policy=storage.storage_policy({})), self.root.resolve())
        # a filesystem root or the board's own data folder is never accepted as the CLI folder
        self.assertIsNone(storage.discover_agy_cli_root(explicit_dir=pathlib.Path(self.work.anchor)))
        self.assertIsNone(storage.discover_agy_cli_root(explicit_dir=config.DATA))


if __name__ == "__main__":
    unittest.main()
