"""The board's folder housekeeping (board/diskjobs.py, run through board/housekeeping.py): old work copies under
.worktrees, old .scratch entries and old data backups. Real git in a temporary repository with its own remote, real
folders and files; no mocks. Nothing outside the temporary folders is ever read or changed.
Run:  python -I -m pytest tests/test_diskjobs.py
"""
import itertools
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-diskjobs-test-"))
os.environ["BOARD_DATA"] = str(TMP / "data-default")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, diskjobs, housekeeping, memjobs
assert config.DATA == TMP / "data-default", "tests must never touch the real data folder"

DAY = 86400
GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_SYSTEM": os.devnull}


def git(folder, *args):
    r = subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True, env=GIT_ENV)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


def age(path, days):
    """Makes a folder (and, for a work copy, the files git touches on each use) look `days` days old."""
    t = time.time() - days * DAY
    targets = [pathlib.Path(path)]
    gitfile = pathlib.Path(path) / ".git"
    if gitfile.is_file():
        admin = pathlib.Path(gitfile.read_text().split(":", 1)[1].strip())
        targets += [admin / n for n in ("HEAD", "index", "logs/HEAD")]
    for p in targets:
        if p.exists():
            os.utime(p, (t, t))


def set_time(path, t):
    """Sets a file's or a link's own times; where the platform can't touch a link itself (Windows), a link is left."""
    if os.utime in os.supports_follow_symlinks:
        os.utime(path, (t, t), follow_symlinks=False)
    elif not pathlib.Path(path).is_symlink():
        os.utime(path, (t, t))


def age_tree(path, days):
    t = time.time() - days * DAY
    for p in [path, *pathlib.Path(path).rglob("*")]:
        set_time(p, t)


class LaterHost(memjobs.Host):
    """This PC with its clock `ahead` seconds on."""

    def __init__(self, ahead):
        self.ahead = ahead

    def now(self):
        return time.time() + self.ahead


class Repo:
    """A board folder (a clone) with a remote, one commit pushed, and its own data folder."""

    count = itertools.count()

    def __init__(self, name):
        # A short folder per repo: the test's own name (80+ characters) under the run's temp folder pushed git's object
        # paths past Windows' 260 characters. The name is kept in a file for whoever looks into a leftover folder.
        self.root = TMP / f"r{os.getpid()}-{next(Repo.count)}"
        self.root.mkdir(parents=True)
        (self.root / "test-name.txt").write_text(name)
        self.remote = self.root / "remote.git"
        self.here = self.root / "board"
        self.data = self.root / "data"
        self.data.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.remote)], check=True, env=GIT_ENV)
        subprocess.run(["git", "clone", "-q", str(self.remote), str(self.here)], check=True, capture_output=True, env=GIT_ENV)
        (self.here / "a.txt").write_text("a\n")
        (self.here / ".gitignore").write_text(".worktrees/\n.scratch/\nignored/\n")
        git(self.here, "add", ".")
        git(self.here, "commit", "-q", "-m", "first")
        git(self.here, "push", "-q", "origin", "HEAD:main")
        git(self.here, "fetch", "-q", "origin")

    def work_copy(self, tid, old_days=10):
        path = self.here / ".worktrees" / tid
        git(self.here, "worktree", "add", "-q", "-b", f"board/{tid}", str(path), "origin/main")
        age(path, old_days)
        return path

    def ctx(self, threads=None, **settings):
        return memjobs.Ctx(host=memjobs.Host(), threads={} if threads is None else threads, data=self.data,
                           here=self.here, settings=settings)

    def listed(self):
        return git(self.here, "worktree", "list", "--porcelain")

    def branches(self):
        return git(self.here, "branch", "--list", "--format=%(refname:short)").split()


def hk_ctx(repo, threads):
    ctx = housekeeping.context(threads=threads, data=repo.data)
    ctx.here = repo.here                       # never the real board's folder
    return ctx


def left_map(res):
    return {item["target"]: item["why"] for item in res["left"]}


class OldWorkCopies(unittest.TestCase):
    def setUp(self):
        self.r = Repo(self.id().rsplit(".", 1)[-1])

    def test_a_clean_old_work_copy_of_no_open_thread_is_removed_and_its_branch_kept(self):
        path = self.r.work_copy("T1")
        (path / "ignored").mkdir()
        (path / "ignored" / "cache.bin").write_bytes(b"x" * 4096)           # ignored files don't count as work
        age(path, 10)
        res = diskjobs.old_work_copies(self.r.ctx({"T1": {"status": "done", "run": "idle"}}), dry=False)
        self.assertEqual([(a["do"], a["target"], a["ok"]) for a in res["actions"]], [("remove work copy", "T1", True)])
        self.assertEqual(res["left"], [])
        self.assertGreaterEqual(res["freedBytes"], 4096)
        self.assertFalse(path.exists())
        self.assertNotIn("T1", self.r.listed())
        self.assertIn("board/T1", self.r.branches())                         # the branch is kept
        self.assertTrue((self.r.here / "a.txt").is_file())

    def test_a_work_copy_of_a_thread_the_board_no_longer_has_goes_too(self):
        self.r.work_copy("T9")
        res = diskjobs.old_work_copies(self.r.ctx({}), dry=False)
        self.assertEqual([a["target"] for a in res["actions"]], ["T9"])

    def test_unsaved_work_a_lock_and_an_open_thread_keep_their_work_copy_and_are_listed(self):
        dirty = self.r.work_copy("T2")
        (dirty / "notes.txt").write_text("not committed\n")
        age(dirty, 10)
        edited = self.r.work_copy("T3")
        (edited / "a.txt").write_text("changed\n")
        age(edited, 10)
        unpushed = self.r.work_copy("T4")
        (unpushed / "b.txt").write_text("b\n")
        git(unpushed, "add", "b.txt")
        git(unpushed, "commit", "-q", "-m", "not pushed")
        age(unpushed, 10)
        pushed = self.r.work_copy("T5")                                      # committed and pushed: safe to remove
        (pushed / "c.txt").write_text("c\n")
        git(pushed, "add", "c.txt")
        git(pushed, "commit", "-q", "-m", "pushed")
        git(pushed, "push", "-q", "origin", "HEAD:refs/heads/board/T5")
        git(self.r.here, "fetch", "-q", "origin")
        age(pushed, 10)
        open_thread = self.r.work_copy("T6")
        locked = self.r.work_copy("T7")
        git(self.r.here, "worktree", "lock", str(locked))
        threads = {"T2": {"status": "done"}, "T3": {"status": "done"}, "T4": {"status": "done"}, "T5": {"status": "done"},
                   "T6": {"status": "need", "run": "idle", "localWorktree": {"path": str(open_thread), "branch": "board/T6"}},
                   "T7": {"status": "done"}}
        res = diskjobs.old_work_copies(self.r.ctx(threads), dry=False)
        self.assertEqual([a["target"] for a in res["actions"]], ["T5"])
        left = left_map(res)
        self.assertEqual(left, {"T2": "uncommitted changes", "T3": "uncommitted changes",
                                "T4": "commits that are not on the remote", "T6": "thread T6 is not done", "T7": "locked"})
        for keep in (dirty, edited, unpushed, open_thread, locked):
            self.assertTrue(keep.is_dir(), keep)
        self.assertEqual((dirty / "notes.txt").read_text(), "not committed\n")
        self.assertEqual((edited / "a.txt").read_text(), "changed\n")
        self.assertIn("not pushed", git(unpushed, "log", "-1", "--format=%s"))
        self.assertFalse((self.r.here / ".worktrees" / "T5").exists())
        self.assertIn("board/T5", self.r.branches())

    def test_a_work_copy_a_thread_names_by_folder_or_id_stays_even_when_it_is_the_only_hint(self):
        by_cwd = self.r.work_copy("W1")
        by_id = self.r.work_copy("T8")
        threads = {"T20": {"status": "working", "run": "running", "cwd": str(by_cwd)},
                   "T8": {"status": "working", "run": "idle"}}
        res = diskjobs.old_work_copies(self.r.ctx(threads), dry=False)
        self.assertEqual(res["actions"], [])
        self.assertEqual(left_map(res), {"W1": "thread T20 is not done", "T8": "thread T8 is not done"})
        self.assertTrue(by_cwd.is_dir() and by_id.is_dir())

    def test_a_young_work_copy_is_neither_removed_nor_listed_and_the_age_limit_is_a_setting(self):
        self.r.work_copy("T1", old_days=2)
        res = diskjobs.old_work_copies(self.r.ctx({}), dry=False)
        self.assertEqual((res["actions"], res["left"]), ([], []))
        res = diskjobs.old_work_copies(self.r.ctx({}, worktreeDays=1), dry=False)
        self.assertEqual([a["target"] for a in res["actions"]], ["T1"])

    def test_a_dry_run_lists_what_it_would_remove_and_removes_and_logs_nothing(self):
        path = self.r.work_copy("T1")
        res = diskjobs.old_work_copies(self.r.ctx({}), dry=True)
        self.assertEqual([(a["target"], a["would"]) for a in res["actions"]], [("T1", True)])
        self.assertTrue(path.is_dir())
        self.assertIn("T1", self.r.listed())
        housekeeping.run("old-work-copies", dry=True, ctx=hk_ctx(self.r, {}))
        self.assertEqual(housekeeping.read_log(self.r.data), [])

    def test_unreadable_threads_or_a_link_or_a_folder_git_doesnt_know_remove_nothing(self):
        path = self.r.work_copy("T1")
        res = diskjobs.old_work_copies(memjobs.Ctx(
            host=memjobs.Host(), threads=None, data=self.r.data, here=self.r.here), dry=False)
        self.assertIn("can't be read", res["error"])
        self.assertTrue(path.is_dir())
        outside = TMP / "outside-folder"
        outside.mkdir(exist_ok=True)
        (outside / "keep.txt").write_text("k")
        (self.r.here / ".worktrees" / "link").symlink_to(outside, target_is_directory=True)
        stray = self.r.here / ".worktrees" / "stray"
        stray.mkdir()
        (stray / "x.txt").write_text("x")
        age(stray, 30)
        res = diskjobs.old_work_copies(self.r.ctx({}), dry=False)
        self.assertEqual([a["target"] for a in res["actions"]], ["T1"])
        self.assertEqual(left_map(res), {"link": "a link or outside the board's folder",
                                         "stray": "git doesn't list it as a work copy of the board"})
        self.assertTrue((outside / "keep.txt").is_file())
        self.assertTrue((stray / "x.txt").is_file())

    def test_a_protected_systems_work_copy_is_left(self):
        self.r.work_copy("lexware-sync")
        res = diskjobs.old_work_copies(self.r.ctx({}), dry=False)
        self.assertEqual(res["actions"], [])
        self.assertIn("protected", left_map(res)["lexware-sync"])

    def test_a_run_limited_to_one_owner_leaves_the_others(self):
        self.r.work_copy("T1")
        self.r.work_copy("T2")
        ctx = self.r.ctx({"T1": {"status": "done"}, "T2": {"status": "done"}})
        ctx.only_owner = "T1"
        res = diskjobs.old_work_copies(ctx, dry=False)
        self.assertEqual([a["target"] for a in res["actions"]], ["T1"])
        self.assertIn("T2", left_map(res))


class OldScratch(unittest.TestCase):
    def setUp(self):
        self.r = Repo(self.id().rsplit(".", 1)[-1])
        self.scratch = self.r.here / ".scratch"
        self.scratch.mkdir()

    def entry(self, name, days, files=("f.txt",)):
        d = self.scratch / name
        d.mkdir()
        for f in files:
            (d / f).write_text("data")
        age_tree(d, days)
        return d

    def test_an_old_entry_is_removed_a_young_one_and_its_neighbours_stay(self):
        old = self.entry("old-run", 30)
        young = self.entry("young-run", 1)
        loose = self.scratch / "loose.log"
        loose.write_text("log")
        os.utime(loose, (time.time() - 30 * DAY,) * 2)
        res = diskjobs.old_scratch(self.r.ctx({}), dry=False)
        self.assertEqual(sorted(a["target"] for a in res["actions"]), ["loose.log", "old-run"])
        self.assertFalse(old.exists() or loose.exists())
        self.assertTrue(young.is_dir())
        self.assertTrue((self.r.here / "a.txt").is_file())
        self.assertTrue(self.scratch.is_dir())

    def test_one_file_touched_lately_keeps_the_entry(self):
        d = self.entry("busy", 30, files=("old.txt", "new.txt"))
        os.utime(d / "new.txt", None)
        res = diskjobs.old_scratch(self.r.ctx({}), dry=False)
        self.assertEqual((res["actions"], res["left"]), ([], []))
        self.assertTrue(d.is_dir())

    def test_an_entry_holding_a_checkout_with_unsaved_work_or_an_open_threads_folder_is_left(self):
        clone = self.scratch / "recheck" / "clone"
        subprocess.run(["git", "clone", "-q", str(self.r.remote), str(clone)], check=True, capture_output=True, env=GIT_ENV)
        (clone / "wip.txt").write_text("unsaved")
        age_tree(self.scratch / "recheck", 30)
        mine = self.entry("mine", 30)
        res = diskjobs.old_scratch(self.r.ctx({"T3": {"status": "working", "cwd": str(mine)}}), dry=False)
        self.assertEqual(res["actions"], [])
        self.assertEqual(left_map(res), {"recheck": "git checkout inside (clone): uncommitted changes",
                                         "mine": "thread T3 is not done"})
        self.assertEqual((clone / "wip.txt").read_text(), "unsaved")
        self.assertTrue(mine.is_dir())

    def test_a_clean_pushed_checkout_inside_goes_with_its_entry(self):
        clone = self.scratch / "fresh" / "clone"
        subprocess.run(["git", "clone", "-q", str(self.r.remote), str(clone)], check=True, capture_output=True, env=GIT_ENV)
        age_tree(self.scratch / "fresh", 30)
        res = diskjobs.old_scratch(self.r.ctx({}), dry=False)
        self.assertEqual([a["target"] for a in res["actions"]], ["fresh"])
        self.assertFalse((self.scratch / "fresh").exists())

    def test_a_link_is_never_followed_and_a_dry_run_changes_nothing(self):
        outside = TMP / "outside-scratch-target"
        outside.mkdir(exist_ok=True)
        (outside / "keep.txt").write_text("k")
        age_tree(outside, 30)
        (self.scratch / "link").symlink_to(outside, target_is_directory=True)
        old = self.entry("old-run", 30)
        res = diskjobs.old_scratch(self.r.ctx({}), dry=True)
        self.assertEqual([a["target"] for a in res["actions"]], ["old-run"])
        self.assertEqual(left_map(res), {"link": "a link or outside the board's folder"})
        self.assertTrue(old.is_dir())
        diskjobs.old_scratch(self.r.ctx({}), dry=False)
        self.assertTrue((outside / "keep.txt").is_file())
        self.assertTrue((self.scratch / "link").is_symlink())


class OldBackups(unittest.TestCase):
    def setUp(self):
        self.r = Repo(self.id().rsplit(".", 1)[-1])
        self.folder = self.r.data / "backups"
        self.folder.mkdir()

    def backup(self, path, days):
        path.write_bytes(b"db" * 100)
        os.utime(path, (time.time() - days * DAY,) * 2)
        return path

    def test_the_newest_three_stay_older_ones_past_the_limit_go_and_young_ones_stay(self):
        files = [self.backup(self.folder / f"b{i}.db", 20 + i) for i in range(6)]          # b0 newest .. b5 oldest
        young = self.backup(self.folder / "young.db", 1)
        res = diskjobs.old_backups(self.r.ctx({}), dry=False)
        self.assertEqual(sorted(a["target"] for a in res["actions"]), ["backups/b2.db", "backups/b3.db", "backups/b4.db", "backups/b5.db"])
        self.assertEqual([p.exists() for p in files], [True, True, False, False, False, False])    # young, b0, b1 are the newest 3
        self.assertTrue(young.is_file())
        self.assertEqual(res["freedBytes"], 4 * 200)

    def test_when_every_backup_is_old_the_newest_three_still_stay(self):
        files = [self.backup(self.folder / f"b{i}.db", 40 + i) for i in range(5)]
        diskjobs.old_backups(self.r.ctx({}), dry=False)
        self.assertEqual([p.exists() for p in files], [True, True, True, False, False])

    def test_the_database_and_its_state_are_never_a_backup_and_the_upgrade_backup_counts(self):
        for name in ("board.db", "board.db-wal", "state.json", "state.pre-sqlite.json"):
            self.backup(self.r.data / name, 90)
        upgrade = [self.backup(self.r.data / f"board.db.pre-uuid-{i}.bak", 30 + i) for i in range(5)]
        res = diskjobs.old_backups(self.r.ctx({}), dry=False)
        self.assertEqual(sorted(a["target"] for a in res["actions"]), ["board.db.pre-uuid-3.bak", "board.db.pre-uuid-4.bak"])
        self.assertEqual([p.exists() for p in upgrade], [True, True, True, False, False])
        for name in ("board.db", "board.db-wal", "state.json", "state.pre-sqlite.json"):
            self.assertTrue((self.r.data / name).is_file(), name)

    def test_the_limits_are_settings_and_a_dry_run_removes_nothing(self):
        files = [self.backup(self.folder / f"b{i}.db", d) for i, d in enumerate((2, 3, 8, 9, 10, 11))]
        res = diskjobs.old_backups(self.r.ctx({}, backupDays=7, backupsKeep=3), dry=True)
        self.assertEqual(sorted(a["target"] for a in res["actions"]), ["backups/b3.db", "backups/b4.db", "backups/b5.db"])
        self.assertTrue(all(p.exists() for p in files))
        diskjobs.old_backups(self.r.ctx({}, backupDays=7, backupsKeep=3), dry=False)
        self.assertEqual([p.exists() for p in files], [True, True, True, False, False, False])

    def test_a_backup_folder_and_a_link_are_handled_as_one_entry_each(self):
        outside = TMP / "outside-backup-target"
        outside.mkdir(exist_ok=True)
        (outside / "keep.db").write_text("k")
        for i in range(3):
            self.backup(self.folder / f"new{i}.db", 20 + i)
        folder = self.folder / "snap-old"
        folder.mkdir()
        (folder / "x.db").write_text("x")
        age_tree(folder, 60)
        link = self.folder / "snap-link"
        link.symlink_to(outside, target_is_directory=True)
        set_time(link, time.time() - 90 * DAY)
        ctx = self.r.ctx({})
        if os.utime not in os.supports_follow_symlinks:
            # Windows can't age a link itself: it is as new as the files, and the newest few always stay. So the PC's
            # clock is a year ahead (the link is old too) and none is kept for the rank to decide.
            ctx = self.r.ctx({}, backupsKeep=0)
            ctx.host = LaterHost(365 * DAY)
        res = diskjobs.old_backups(ctx, dry=False)
        self.assertFalse(folder.exists())
        self.assertTrue(link.is_symlink() and (outside / "keep.db").is_file())
        self.assertEqual(left_map(res), {"backups/snap-link": "a link or outside the board's folder"})


class ThroughTheRegistry(unittest.TestCase):
    def setUp(self):
        self.r = Repo(self.id().rsplit(".", 1)[-1])

    def test_the_jobs_are_registered_off_until_switched_on_and_run_by_name(self):
        names = [j.name for j in housekeeping.JOBS]
        self.assertEqual(names[-4:], ["old-work-copies", "old-scratch", "old-backups", "scheduled-tasks"])
        self.assertEqual(housekeeping.due(time.time(), {}, {}), [])
        cfg = {"jobs": {"old-work-copies": True, "old-backups": True}}
        self.assertEqual(housekeeping.due(time.time(), cfg, {}), ["old-work-copies", "old-backups"])
        for name in ("old-work-copies", "old-scratch", "old-backups"):
            j = housekeeping.BY_NAME[name]
            self.assertTrue(j.touches and j.never and j.schedule)

    def test_a_real_run_logs_each_removal_and_lists_what_it_left_once(self):
        self.r.work_copy("T1")
        dirty = self.r.work_copy("T2")
        (dirty / "wip.txt").write_text("w")
        age(dirty, 10)
        threads = {"T1": {"status": "done"}, "T2": {"status": "done"}}
        for _ in range(2):                                           # the second run lists nothing new
            housekeeping.run("old-work-copies", dry=False,
                             ctx=hk_ctx(self.r, threads))
            self.assertTrue(dirty.is_dir())
        lines = housekeeping.read_log(self.r.data)
        self.assertEqual(len([e for e in lines if e.get("action")]), 1)
        self.assertEqual(len([e for e in lines if e.get("run")]), 2)
        left = [e["listed"] for e in lines if e.get("listed")]
        self.assertEqual(left, [{"do": "remove work copy", "target": "T2", "owner": "T2", "why": "uncommitted changes"}])

    def test_the_read_only_view_lists_what_was_left(self):
        self.r.work_copy("T2")
        dirty = self.r.here / ".worktrees" / "T2"
        (dirty / "wip.txt").write_text("w")
        age(dirty, 10)
        housekeeping.run("old-work-copies", dry=False,
                         ctx=hk_ctx(self.r, {"T2": {"status": "done"}}))
        v = housekeeping.view(self.r.data)
        self.assertEqual([(e["job"], e["target"], e["why"]) for e in v["left"]],
                         [("old-work-copies", "T2", "uncommitted changes")])
        self.assertEqual([j["on"] for j in v["jobs"] if j["name"].startswith("old-")], [False] * 3)


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
