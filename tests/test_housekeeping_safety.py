"""Safety invariants of the board's housekeeping jobs (board/diskjobs.py, board/memjobs.py, board/housekeeping.py),
checked against real temporary repositories, work copies, scratch folders, backups and a real decision log. No mocks:
the only fixture is the PC's clock and its PowerShell answer for the kernel-memory watch. Nothing outside the temporary
folders is read or changed.
Run:  python -I -m pytest tests/test_housekeeping_safety.py
"""
import hashlib
import itertools
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-hk-safety-"))
os.environ["BOARD_DATA"] = str(TMP / "data-default")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, diskjobs, housekeeping, memjobs
assert config.DATA == TMP / "data-default", "tests must never touch the real data folder"

DAY = 86400
GB = memjobs.GB
GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_SYSTEM": os.devnull,
           "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "gc.auto", "GIT_CONFIG_VALUE_0": "0"}  # no background gc
CAN_LINK = hasattr(os, "symlink")
LINKS_AGE = os.utime in os.supports_follow_symlinks


def git(folder, *args):
    r = subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True, env=GIT_ENV)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


def age(path, days):
    """Makes a work copy (its folder and the files git touches on each use) look `days` days old."""
    t = time.time() - days * DAY
    targets = [pathlib.Path(path)]
    gitfile = pathlib.Path(path) / ".git"
    if gitfile.is_file():
        admin = pathlib.Path(gitfile.read_text().split(":", 1)[1].strip())
        targets += [admin / n for n in ("HEAD", "index", "logs/HEAD")]
    for p in targets:
        if p.exists():
            os.utime(p, (t, t))


def age_tree(path, days):
    """Ages `path` and everything under it. A child that vanishes mid-walk (a transient git lock or temp file) is
    skipped; `path` itself must exist, so a wrong root still fails loudly."""
    t = time.time() - days * DAY
    root = pathlib.Path(path)
    os.lstat(root)                       # raises FileNotFoundError when the root itself is missing
    children = []
    try:
        for p in root.rglob("*"):
            children.append(p)
    except FileNotFoundError:
        pass                             # the tree changed under the walk: age what was listed
    for p in [root, *children]:
        try:
            if LINKS_AGE:
                os.utime(p, (t, t), follow_symlinks=False)
            elif not pathlib.Path(p).is_symlink():
                os.utime(p, (t, t))
        except FileNotFoundError:
            if p == root:
                raise


def snapshot(*roots):
    """Every path under the roots with its kind, size and content hash: what 'changed nothing' is measured against."""
    got = {}
    for root in roots:
        for p in [pathlib.Path(root), *pathlib.Path(root).rglob("*")]:
            if p.is_symlink():
                got[str(p)] = ("link", os.readlink(p))
            elif p.is_file():
                got[str(p)] = ("file", hashlib.sha256(p.read_bytes()).hexdigest())
            else:
                got[str(p)] = ("dir", "")
    return got


def left_map(res):
    return {item["target"]: item["why"] for item in res["left"]}


class Repo:
    """A board folder (a clone) with a remote, one commit pushed, and its own data folder."""

    count = itertools.count()

    def __init__(self, name):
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
        (self.here / ".gitignore").write_text(".worktrees/\n.scratch/\n")
        git(self.here, "add", ".")
        git(self.here, "commit", "-q", "-m", "first")
        git(self.here, "push", "-q", "origin", "HEAD:main")
        git(self.here, "fetch", "-q", "origin")
        self.scratch = self.here / ".scratch"
        self.scratch.mkdir()

    def work_copy(self, tid, old_days=10):
        path = self.here / ".worktrees" / tid
        git(self.here, "worktree", "add", "-q", "-b", f"board/{tid}", str(path), "origin/main")
        age(path, old_days)
        return path

    def commit_in(self, path, name, push=False, old_days=10):
        (path / name).write_text(name)
        git(path, "add", name)
        git(path, "commit", "-q", "-m", name)
        if push:
            git(path, "push", "-q", "origin", f"HEAD:refs/heads/{git(path, 'branch', '--show-current') or 'detached'}")
            git(self.here, "fetch", "-q", "origin")
        age(path, old_days)

    def ctx(self, threads=None, **settings):
        return memjobs.Ctx(host=memjobs.Host(), threads={} if threads is None else threads, data=self.data,
                           here=self.here, settings=settings)

    def hk_ctx(self, threads, log=True):
        ctx = housekeeping.context(threads=threads, data=self.data, log=log)
        ctx.here = self.here                       # never the real board's folder
        return ctx

    def scratch_entry(self, name, days=30, files=("f.txt",)):
        d = self.scratch / name
        d.mkdir()
        for f in files:
            (d / f).write_text("data")
        age_tree(d, days)
        return d

    def backup(self, path, days, size=200):
        path.write_bytes(b"x" * size)
        os.utime(path, (time.time() - days * DAY,) * 2)
        return path


# ---- old-work-copies ----------------------------------------------------------------------------------------------------

class WorkCopySafety(unittest.TestCase):
    def setUp(self):
        self.r = Repo(self.id().rsplit(".", 1)[-1])

    def test_nothing_unsaved_is_ever_removed_and_the_clean_merged_copy_is(self):
        """Every kind of unsaved work, in one run: each copy and its content stays; the clean merged one goes."""
        staged = self.r.work_copy("S1")
        (staged / "staged.txt").write_text("staged")
        git(staged, "add", "staged.txt")
        age(staged, 10)
        untracked = self.r.work_copy("S2")
        (untracked / "deep").mkdir()
        (untracked / "deep" / "new.txt").write_text("untracked")
        age(untracked, 10)
        unpushed = self.r.work_copy("S3")
        self.r.commit_in(unpushed, "local.txt")
        detached = self.r.work_copy("S4")
        git(detached, "checkout", "-q", "--detach")
        self.r.commit_in(detached, "detached.txt")
        branch_only_local = self.r.work_copy("S5")
        self.r.commit_in(branch_only_local, "kept.txt")
        git(branch_only_local, "push", "-q", "origin", "HEAD:refs/heads/elsewhere")        # pushed under another name
        git(self.r.here, "fetch", "-q", "origin")
        merged = self.r.work_copy("S6")
        self.r.commit_in(merged, "merged.txt", push=True)
        git(self.r.here, "push", "-q", "origin", f"{git(merged, 'rev-parse', 'HEAD')}:refs/heads/main")
        git(self.r.here, "fetch", "-q", "origin")
        age(merged, 10)
        clean = self.r.work_copy("S7")
        threads = {t: {"status": "done"} for t in ("S1", "S2", "S3", "S4", "S5", "S6", "S7")}
        before = {p: snapshot(p) for p in (staged, untracked, unpushed, detached)}
        res = diskjobs.old_work_copies(self.r.ctx(threads), dry=False)
        self.assertEqual(sorted(a["target"] for a in res["actions"]), ["S5", "S6", "S7"])
        self.assertEqual(left_map(res), {"S1": "uncommitted changes", "S2": "uncommitted changes",
                                         "S3": "commits that are not on the remote",
                                         "S4": "commits that are not on the remote"})
        for p, snap in before.items():
            self.assertEqual(snapshot(p), snap)
        for tid in ("S5", "S6", "S7"):
            self.assertFalse((self.r.here / ".worktrees" / tid).exists())
            self.assertIn(f"board/{tid}", git(self.r.here, "branch", "--list", "--format=%(refname:short)").split())
        self.assertTrue(clean.parent.is_dir())
        self.assertIn("local.txt", git(unpushed, "show", "--stat", "--format=", "HEAD"))

    def test_an_open_thread_keeps_its_work_copy_however_the_thread_names_it(self):
        by_path = self.r.work_copy("O1")
        self.r.work_copy("O2")
        by_cwd_inside = self.r.work_copy("O3")
        self.r.work_copy("O4")
        by_busy = self.r.work_copy("O5")
        by_running_flag = self.r.work_copy("O6")
        (by_cwd_inside / "src").mkdir()
        age(by_cwd_inside, 10)
        threads = {
            "A1": {"status": "need", "run": "idle", "localWorktree": {"path": str(by_path), "branch": "x"}},
            "A2": {"status": "working", "run": "idle", "localWorktree": {"path": "", "branch": "board/O2"}},
            "A3": {"status": "need", "run": "idle", "cwd": str(by_cwd_inside / "src")},
            "O4": {"status": "working", "run": "idle"},
            "A5": {"status": "done", "run": "idle", "cwd": str(by_busy)},
            "A6": {"status": "done", "run": "running", "cwd": str(by_running_flag)},
        }
        ctx = self.r.ctx(threads)
        ctx.busy = {"A5"}                                        # its run is going although the thread says done
        before = snapshot(self.r.here / ".worktrees")
        res = diskjobs.old_work_copies(ctx, dry=False)
        self.assertEqual(res["actions"], [])
        self.assertEqual(sorted(left_map(res)), ["O1", "O2", "O3", "O4", "O5", "O6"])
        self.assertTrue(all("is not done" in why for why in left_map(res).values()), left_map(res))
        self.assertEqual(snapshot(self.r.here / ".worktrees"), before)

    def test_a_finished_thread_does_not_keep_its_work_copy_but_a_second_open_owner_does(self):
        copy = self.r.work_copy("F1")
        threads = {"F1": {"status": "done", "run": "idle"},
                   "G2": {"status": "need", "run": "idle", "localWorktree": {"path": str(copy)}}}
        res = diskjobs.old_work_copies(self.r.ctx(threads), dry=False)
        self.assertEqual(left_map(res), {"F1": "thread G2 is not done"})
        self.assertTrue(copy.is_dir())

    def test_a_locked_copy_and_one_git_cant_read_are_kept(self):
        locked = self.r.work_copy("L1")
        git(self.r.here, "worktree", "lock", str(locked))
        broken = self.r.work_copy("L2")
        admin = pathlib.Path(broken.joinpath(".git").read_text().split(":", 1)[1].strip())
        (admin / "HEAD").write_text("garbage not a ref\n")
        age(broken, 10)
        res = diskjobs.old_work_copies(self.r.ctx({}), dry=False)
        self.assertEqual(res["actions"], [])
        self.assertEqual(left_map(res)["L1"], "locked")
        self.assertIn("L2", left_map(res))
        self.assertTrue(locked.is_dir() and broken.is_dir())

    @unittest.skipUnless(CAN_LINK, "needs links")
    def test_a_link_in_the_worktrees_folder_is_never_followed_or_removed(self):
        outside = self.r.root / "outside-copy"
        git(self.r.here, "worktree", "add", "-q", "-b", "board/out", str(outside), "origin/main")
        age(outside, 10)
        (self.r.here / ".worktrees").mkdir(exist_ok=True)
        (self.r.here / ".worktrees" / "link").symlink_to(outside, target_is_directory=True)
        (self.r.here / ".worktrees" / "dangling").symlink_to(self.r.root / "nowhere", target_is_directory=True)
        res = diskjobs.old_work_copies(self.r.ctx({}), dry=False)
        self.assertEqual(res["actions"], [])
        self.assertEqual(left_map(res), {"dangling": "a link or outside the board's folder",
                                         "link": "a link or outside the board's folder"})
        self.assertTrue(outside.is_dir() and (outside / "a.txt").is_file())

    def test_the_main_checkout_and_the_threads_unreadable_never_lose_a_copy(self):
        copy = self.r.work_copy("M1")
        ctx = self.r.ctx({})
        ctx.threads = None
        res = diskjobs.old_work_copies(ctx, dry=False)
        self.assertTrue(res["error"] and res["actions"] == [])
        self.assertTrue(copy.is_dir() and (self.r.here / "a.txt").is_file())

    def test_git_is_never_forced_a_copy_that_gains_work_between_check_and_removal_stays(self):
        copy = self.r.work_copy("R1")
        do = diskjobs._worktree_remove(self.r.ctx({}), copy, 0)
        (copy / "late.txt").write_text("written after the check")
        ok, freed, detail = do()
        self.assertFalse(ok)
        self.assertEqual(freed, 0)
        self.assertTrue(detail)
        self.assertEqual((copy / "late.txt").read_text(), "written after the check")


# ---- old-scratch ------------------------------------------------------------------------------------------------------

class ScratchSafety(unittest.TestCase):
    def setUp(self):
        self.r = Repo(self.id().rsplit(".", 1)[-1])

    def test_an_open_threads_scratch_stays_by_folder_inside_it_and_by_its_id(self):
        by_cwd = self.r.scratch_entry("work")
        by_deep_cwd = self.r.scratch_entry("deep")
        (by_deep_cwd / "a" / "b").mkdir(parents=True)
        by_id = self.r.scratch_entry("T77")
        by_worktree_path = self.r.scratch_entry("wt")
        done = self.r.scratch_entry("T78")
        age_tree(by_deep_cwd, 30)
        threads = {"T1": {"status": "working", "run": "running", "cwd": str(by_cwd)},
                   "T2": {"status": "need", "run": "idle", "cwd": str(by_deep_cwd / "a" / "b")},
                   "T77": {"status": "working", "run": "idle"},
                   "T3": {"status": "need", "run": "idle", "localWorktree": {"path": str(by_worktree_path)}},
                   "T78": {"status": "done", "run": "idle"}}
        res = diskjobs.old_scratch(self.r.ctx(threads), dry=False)
        self.assertEqual([a["target"] for a in res["actions"]], ["T78"])
        for keep in (by_cwd, by_deep_cwd, by_id, by_worktree_path):
            self.assertTrue(keep.is_dir(), keep)
        self.assertFalse(done.exists())
        self.assertEqual(sorted(left_map(res)), ["T77", "deep", "work", "wt"])

    @unittest.skipUnless(CAN_LINK, "needs links")
    def test_links_are_left_and_a_link_inside_an_entry_is_removed_without_following_it(self):
        outside = self.r.root / "outside-scratch"
        outside.mkdir()
        (outside / "precious.txt").write_text("precious")
        age_tree(outside, 60)
        (self.r.scratch / "dirlink").symlink_to(outside, target_is_directory=True)
        (self.r.scratch / "filelink").symlink_to(outside / "precious.txt")
        (self.r.scratch / "dangling").symlink_to(self.r.root / "nowhere")
        entry = self.r.scratch_entry("old")
        if LINKS_AGE:       # a link made now can't be aged where utime can't touch links (Windows): it would keep its entry young
            (entry / "inner-link").symlink_to(outside, target_is_directory=True)
        age_tree(entry, 30)
        before = snapshot(outside)
        res = diskjobs.old_scratch(self.r.ctx({}), dry=False)
        self.assertEqual([a["target"] for a in res["actions"]], ["old"])
        self.assertEqual(sorted(left_map(res)), ["dangling", "dirlink", "filelink"])
        for name in ("dirlink", "filelink", "dangling"):
            self.assertTrue((self.r.scratch / name).is_symlink(), name)
        self.assertFalse(entry.exists())
        self.assertEqual(snapshot(outside), before)

    @unittest.skipUnless(CAN_LINK, "needs links")
    def test_a_scratch_folder_that_is_itself_a_link_is_not_entered(self):
        real = self.r.root / "real-scratch"
        real.mkdir()
        (real / "old").mkdir()
        (real / "old" / "f.txt").write_text("f")
        age_tree(real, 60)
        self.r.scratch.rmdir()
        self.r.scratch.symlink_to(real, target_is_directory=True)
        res = diskjobs.old_scratch(self.r.ctx({}), dry=False)
        self.assertEqual(res["actions"], [])
        self.assertTrue((real / "old" / "f.txt").is_file())

    def test_unsaved_checkouts_inside_stay_in_the_whole_entry(self):
        clone = self.r.scratch / "multi" / "x" / "clone"
        subprocess.run(["git", "clone", "-q", str(self.r.remote), str(clone)], check=True, capture_output=True, env=GIT_ENV)
        self.r.commit_in(clone, "mine.txt", old_days=0)
        age_tree(self.r.scratch / "multi", 30)
        res = diskjobs.old_scratch(self.r.ctx({}), dry=False)
        self.assertEqual(res["actions"], [])
        self.assertIn("commits that are not on the remote", left_map(res)["multi"])
        self.assertTrue((clone / "mine.txt").is_file())

    def test_a_protected_system_and_a_young_file_inside_keep_their_entry(self):
        protected = self.r.scratch_entry("lexware-export")
        young = self.r.scratch_entry("job", files=("old.txt", "new.txt"))
        os.utime(young / "new.txt", None)
        res = diskjobs.old_scratch(self.r.ctx({}), dry=False)
        self.assertEqual(res["actions"], [])
        self.assertIn("protected system", left_map(res)["lexware-export"])
        self.assertTrue(protected.is_dir() and young.is_dir())


# ---- old-backups ------------------------------------------------------------------------------------------------------

class BackupSafety(unittest.TestCase):
    def setUp(self):
        self.r = Repo(self.id().rsplit(".", 1)[-1])
        self.folder = self.r.data / "backups"
        self.folder.mkdir()

    def test_the_newest_backups_keep_survive_whatever_their_age_and_every_setting(self):
        for keep in (1, 3, 5):
            for p in self.folder.iterdir():
                p.unlink()
            files = [self.r.backup(self.folder / f"b{i:02d}.db", 100 + i) for i in range(8)]       # b00 is the newest
            res = diskjobs.old_backups(self.r.ctx({}, backupDays=1, backupsKeep=keep), dry=False)
            self.assertEqual([p.exists() for p in files], [True] * keep + [False] * (8 - keep))
            self.assertEqual(len(res["actions"]), 8 - keep)

    def test_keep_counts_folders_and_upgrade_backups_together_by_their_newest_file(self):
        snap = self.folder / "snap"
        snap.mkdir()
        (snap / "old.db").write_text("old")
        (snap / "new.db").write_text("new")
        os.utime(snap / "old.db", (time.time() - 90 * DAY,) * 2)
        os.utime(snap / "new.db", (time.time() - 20 * DAY,) * 2)
        os.utime(snap, (time.time() - 90 * DAY,) * 2)
        files = [self.r.backup(self.folder / "b1.db", 19), self.r.backup(self.r.data / "board.db.x.bak", 21),
                 self.r.backup(self.folder / "b2.db", 22)]
        diskjobs.old_backups(self.r.ctx({}, backupDays=7, backupsKeep=3), dry=False)
        self.assertEqual([p.exists() for p in files], [True, True, False])
        self.assertTrue(snap.is_dir())
        self.assertFalse((self.folder / "b2.db").exists())

    @unittest.skipUnless(CAN_LINK and LINKS_AGE, "needs links that can be aged")
    def test_a_link_never_takes_the_place_of_a_real_backup_among_the_newest(self):
        outside = self.r.root / "outside-backup"
        outside.mkdir()
        (outside / "keep.db").write_text("k")
        files = [self.r.backup(self.folder / f"b{i}.db", 20 + i) for i in range(4)]
        for i in range(3):                                      # three fresh-looking links
            link = self.folder / f"link{i}"
            link.symlink_to(outside, target_is_directory=True)
            os.utime(link, (time.time() - 1 * DAY,) * 2, follow_symlinks=False)
        diskjobs.old_backups(self.r.ctx({}, backupDays=7, backupsKeep=3), dry=False)
        self.assertEqual([p.exists() for p in files], [True, True, True, False])
        self.assertTrue((outside / "keep.db").is_file())

    def test_the_database_itself_and_unrelated_files_are_never_touched(self):
        names = ("board.db", "board.db-wal", "board.db-shm", "state.json", "settings.json", "housekeeping.jsonl")
        for n in names:
            self.r.backup(self.r.data / n, 400)
        for i in range(5):
            self.r.backup(self.folder / f"b{i}.db", 50 + i)
        diskjobs.old_backups(self.r.ctx({}, backupsKeep=0), dry=False)
        for n in names:
            self.assertTrue((self.r.data / n).is_file(), n)

    def test_a_missing_backups_folder_and_a_protected_name_are_safe(self):
        keepme = self.r.backup(self.folder / "lexware-b.db", 90)
        self.r.backup(self.folder / "b.db", 91)
        res = diskjobs.old_backups(self.r.ctx({}, backupsKeep=0), dry=False)
        self.assertTrue(keepme.is_file())
        self.assertIn("protected system", left_map(res)["backups/lexware-b.db"])
        empty = Repo("nodir")
        self.assertEqual(diskjobs.old_backups(empty.ctx({}), dry=False)["actions"], [])


# ---- dry runs and the kernel-memory watch --------------------------------------------------------------------------------

class PoolHost(memjobs.Host):
    """A Windows PC whose non-paged pool is `pool_gb` and whose clock is the real one."""

    windows = True

    def __init__(self, pool_gb):
        self.pool = int(pool_gb * GB)
        self.stopped = []

    def powershell(self, script, timeout=120):
        return 0, json.dumps({"pool": self.pool, "boot": time.time() - 3600, "drivers": ["wintun|Wintun"]})

    def stop(self, pid):
        self.stopped.append(pid)
        return True


class DryRunsAndPool(unittest.TestCase):
    def setUp(self):
        self.r = Repo(self.id().rsplit(".", 1)[-1])
        self.log = self.r.data / housekeeping.LOG_NAME

    def everything_to_remove(self):
        self.r.work_copy("D1")
        dirty = self.r.work_copy("D2")
        (dirty / "w.txt").write_text("w")
        age(dirty, 10)
        self.r.scratch_entry("old")
        self.r.scratch_entry("T9")
        folder = self.r.data / "backups"
        folder.mkdir()
        for i in range(6):
            self.r.backup(folder / f"b{i}.db", 30 + i)
        self.r.backup(self.r.data / "board.db.up.bak", 60)
        return {"D1": {"status": "done"}, "D2": {"status": "done"}, "T9": {"status": "need", "run": "idle"}}

    def test_a_dry_run_of_every_folder_job_changes_no_file_and_logs_no_line(self):
        threads = self.everything_to_remove()
        before = snapshot(self.r.root)
        for name in ("old-work-copies", "old-scratch", "old-backups"):
            for ctx in (self.r.hk_ctx(threads, log=True), self.r.hk_ctx(threads, log=False)):
                res = housekeeping.run(name, dry=True, ctx=ctx)
                self.assertTrue(res["dry"] and res["actions"], name)
                self.assertTrue(all(a.get("would") for a in res["actions"]), name)
        self.assertFalse(self.log.exists())
        self.assertEqual(snapshot(self.r.root), before)

    def test_the_same_jobs_for_real_log_every_action_and_a_dry_run_after_adds_nothing(self):
        threads = self.everything_to_remove()
        for name in ("old-work-copies", "old-scratch", "old-backups"):
            housekeeping.run(name, dry=False, ctx=self.r.hk_ctx(threads))
        lines = [json.loads(x) for x in self.log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len([e for e in lines if e.get("action")]), 1 + 1 + 4)
        size = self.log.stat().st_size
        for name in ("old-work-copies", "old-scratch", "old-backups", "kernel-memory"):
            housekeeping.run(name, dry=True, ctx=self.r.hk_ctx(threads))
        self.assertEqual(self.log.stat().st_size, size)

    def test_a_dry_run_through_the_command_line_writes_nothing_either(self):
        self.everything_to_remove()
        before = snapshot(self.r.root)
        env = {**GIT_ENV, "BOARD_DATA": str(self.r.data), "PYTHONPATH": str(HERE)}
        for name in ("old-work-copies", "old-scratch", "old-backups", "kernel-memory", "docker-leftovers"):
            subprocess.run([sys.executable, "-I", "-m", "board.housekeeping", "dry-run", name],
                           cwd=str(HERE), env=env, capture_output=True, text=True, timeout=120)
        self.assertFalse(self.log.exists())
        self.assertEqual(snapshot(self.r.root), before)

    def test_kernel_memory_notes_once_a_day_above_4_gb_and_never_stops_anything(self):
        host = PoolHost(6.0)
        results = [housekeeping.run("kernel-memory", dry=False, ctx=housekeeping.context(host=host, threads={}, data=self.r.data))
                   for _ in range(4)]
        self.assertEqual([len(r["actions"]) for r in results], [1, 0, 0, 0])
        self.assertTrue(all(r["left"][0]["why"] == "noted already today" for r in results[1:]))
        lines = [json.loads(x) for x in self.log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len([e for e in lines if e.get("note")]), 1)
        self.assertEqual(len([e for e in lines if e.get("action")]), 1)
        self.assertEqual(host.stopped, [])

    def test_kernel_memory_a_dry_run_notes_nothing_and_does_not_use_up_the_day(self):
        host = PoolHost(6.0)
        dry = housekeeping.run("kernel-memory", dry=True, ctx=housekeeping.context(host=host, threads={}, data=self.r.data))
        self.assertTrue(dry["actions"][0]["would"])
        self.assertFalse(self.log.exists())
        real = housekeeping.run("kernel-memory", dry=False, ctx=housekeeping.context(host=host, threads={}, data=self.r.data))
        self.assertEqual(len(real["actions"]), 1)

    def test_kernel_memory_at_or_below_the_limit_is_silent_and_the_limit_is_a_setting(self):
        for gb in (4.0, 3.99, 0.1):
            res = memjobs.kernel_memory(memjobs.Ctx(host=PoolHost(gb), threads={}, data=self.r.data, here=self.r.here), dry=False)
            self.assertEqual((res["actions"], res["notes"], res["left"]), ([], [], []), gb)
        ctx = memjobs.Ctx(host=PoolHost(4.5), threads={}, data=self.r.data, here=self.r.here, settings={"poolLimitGb": 8})
        self.assertEqual(memjobs.kernel_memory(ctx, dry=False)["actions"], [])
        ctx = memjobs.Ctx(host=PoolHost(4.5), threads={}, data=self.r.data, here=self.r.here)
        self.assertEqual(len(memjobs.kernel_memory(ctx, dry=False)["actions"]), 1)

    def test_a_yesterdays_note_does_not_silence_today(self):
        self.log.write_text(json.dumps({"at": "2000-01-01T00:00:00+0000", "job": "kernel-memory",
                                        "action": {"do": "note", "ok": True}}) + "\n", encoding="utf-8")
        res = housekeeping.run("kernel-memory", dry=False,
                               ctx=housekeeping.context(host=PoolHost(6.0), threads={}, data=self.r.data))
        self.assertEqual(len(res["actions"]), 1)


if __name__ == "__main__":
    unittest.main()
