"""The board cleans up after itself (board/cleanup.py): old board-* test folders in the temp folder go, unless a thread
that is not done names them; test boards of done or gone threads are stopped; the live data folder is never touched;
each round logs what it freed and the stats page shows the total. And the test run itself leaves nothing in the
temp folder (tests/conftest.py). Run:  python -I -m pytest tests/test_self_cleanup.py
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).parent))
import run_tmp

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-self-cleanup-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import cleanup, config, peers, store
assert config.DATA == TMP, "tests must never touch the real data folder"

DAY = 86400


def own(tag):
    """A name as tempfile.mkdtemp gives a board folder: one of the board's prefixes, then 8 characters."""
    return "board-testrun-" + (tag.lower() + "________")[:8]


STAND_IN = """import os, sys, time
f = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "board.lock"), "a+")
if sys.platform == "win32":
    import msvcrt
    f.seek(0)
    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
else:
    import fcntl
    fcntl.flock(f.fileno(), fcntl.LOCK_EX)
time.sleep(120)
"""

# A board whose data-folder lock outlives its process: a helper shares the lock and lets go of it a moment after the
# board is gone. Windows does that by itself: it releases a dead process's file locks some time after the process ends
# (LockFileEx), so the board's folder still reads as in use when the stop has already taken.
LINGERING = STAND_IN.replace("time.sleep(120)\n", """import subprocess
subprocess.Popen([sys.executable, "-I", "-c", "import os, sys, time\\nend = time.monotonic() + 120\\n"
                  "while os.getppid() == int(sys.argv[1]) and time.monotonic() < end: time.sleep(0.02)\\ntime.sleep(1.0)",
                  str(os.getpid())], pass_fds=(f.fileno(),))
time.sleep(120)
""")


def folder(root, name, age_s, size=1000):
    p = root / name
    (p / "sub").mkdir(parents=True)
    (p / "sub" / "f.bin").write_bytes(b"x" * size)
    old = time.time() - age_s
    for q in (p / "sub" / "f.bin", p / "sub", p):
        os.utime(q, (old, old))
    return p


class Folders(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="cleanup-root-"))     # stands in for the temp folder
        self.addCleanup(shutil.rmtree, self.root, True)
        self.saved = (json.loads(json.dumps(store.state.get("threads") or {})), cleanup.LOG)
        cleanup.LOG = TMP / f"cleanup-{self.id().rsplit('.', 1)[-1]}.jsonl"
        self.addCleanup(self.restore)

    def restore(self):
        store.state["threads"], cleanup.LOG = self.saved

    def threads(self, **ts):
        store.state["threads"] = {tid: {"status": st, "cwd": cwd} for tid, (st, cwd) in ts.items()}

    def test_old_test_folders_go_fresh_ones_and_others_stay(self):
        self.threads(T1=("working", "C:/x"))
        old = folder(self.root, own("old1"), 2 * DAY, 3000)
        fresh = folder(self.root, own("fresh"), 3600)
        other = folder(self.root, "not-board-old", 5 * DAY)
        partly = folder(self.root, own("recent"), 3 * DAY)
        (partly / "sub" / "new.txt").write_text("now", encoding="utf-8")   # written an hour ago counts as in use
        got = cleanup.run_once(root=self.root)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists() and other.exists() and partly.exists())
        self.assertEqual((got["folders"], got["bytes"], got["boards"]), (1, 3000, 0))
        line = json.loads(cleanup.LOG.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((line["folders"], line["bytes"], line["names"]), (1, 3000, [own("old1")]))

    def test_a_folder_a_working_paused_or_parked_thread_names_stays_a_done_ones_goes(self):
        kept = [folder(self.root, own(f"kept{s}"), 3 * DAY) for s in ("w", "p", "k")]
        gone = folder(self.root, own("done"), 3 * DAY)
        store.state["threads"] = {
            "T1": {"status": "working", "cwd": str(kept[0])},
            "T2": {"status": "need", "hold": {"why": "paused"}, "steerDir": str(kept[1] / "steer")},
            "T3": {"status": "need", "parked": {"note": f"waits on a run in {kept[2].name}"}},
            "T4": {"status": "done", "cwd": str(gone)},
        }
        cleanup.run_once(root=self.root)
        self.assertTrue(all(k.exists() for k in kept))
        self.assertFalse(gone.exists())

    def test_never_the_live_data_folder_nor_what_holds_it_nor_a_link(self):
        self.threads()
        saved = config.DATA
        live = folder(self.root, own("live"), 9 * DAY)
        try:
            config.DATA = live
            self.assertIsNone(cleanup.run_once(root=self.root))
            self.assertTrue(live.exists())
            holder = folder(self.root, own("holder"), 9 * DAY)
            (holder / "data").mkdir()
            os.utime(holder, (time.time() - 9 * DAY,) * 2)
            os.utime(holder / "data", (time.time() - 9 * DAY,) * 2)
            config.DATA = holder / "data"
            cleanup.run_once(root=self.root)
            self.assertTrue(holder.exists())
            self.assertFalse(live.exists())                   # no longer the live data: an old test folder like any
        finally:
            config.DATA = saved
        if os.name != "nt":
            target = folder(self.root, "keep-me", 9 * DAY)
            link = self.root / own("link")
            link.symlink_to(target, target_is_directory=True)
            old = time.time() - 9 * DAY
            os.utime(link, (old, old), follow_symlinks=False)
            cleanup.run_once(root=self.root)
            self.assertTrue(link.is_symlink() and (target / "sub" / "f.bin").exists())

    def test_a_read_only_file_goes_too(self):
        # git marks its object files read-only; Windows refuses to delete those unless they are made writable first
        self.threads()
        old = folder(self.root, own("repo"), 3 * DAY)
        ro = old / "sub" / "f.bin"
        os.chmod(ro, 0o444)
        when = time.time() - 3 * DAY
        for q in (ro, old / "sub", old):
            os.utime(q, (when, when))
        cleanup.run_once(root=self.root)
        self.assertFalse(old.exists())

    def test_a_board_named_folder_the_board_did_not_make_stays_however_old(self):
        # T534's review: only folders the board's own code made (its mkdtemp prefixes, then 8 characters) go
        self.threads()
        others = [folder(self.root, n, 30 * DAY) for n in ("board-myproject", "board-testrun-short", "board-testrun-TOOLONG123",
                                                            "board-testrun-ABCDEFGH", "board-unknownprefix-abcdefgh", "board-")]
        mine = folder(self.root, own("mine"), 30 * DAY)
        cleanup.run_once(root=self.root)
        self.assertEqual([p.name for p in others if not p.exists()], [])
        self.assertFalse(mine.exists())
        self.assertIn("board-self-cleanup-test-", cleanup.owned_prefixes())     # read from the tests' own mkdtemp calls

    def test_nothing_to_do_logs_nothing_and_totals_sum_the_rounds(self):
        self.threads()
        self.assertIsNone(cleanup.run_once(root=self.root))
        self.assertFalse(cleanup.LOG.exists())
        self.assertEqual(cleanup.totals()["rounds"], 0)
        cleanup.LOG.write_text("\n".join(json.dumps(e) for e in (
            {"at": "2026-12-13T10:00:00Z", "folders": 400, "bytes": 3 * 1024 ** 3, "boards": 2},
            {"at": "2026-12-13T11:00:00Z", "folders": 5, "bytes": 1024 ** 2, "boards": 0})) + "\nnot json\n", encoding="utf-8")
        t = cleanup.totals()
        self.assertEqual((t["rounds"], t["folders"], t["boards"], t["since"], t["last"]),
                         (2, 405, 2, "2026-12-13T10:00:00Z", "2026-12-13T11:00:00Z"))
        self.assertEqual(t["freed"], "3.0 GB")

    def test_acl_denied_temp_folder_is_skipped_while_sibling_is_removed_and_logged(self):
        self.threads()
        denied = folder(self.root, own("denied"), 3 * DAY, 2000)
        git_entry = denied / ".git"
        git_entry.mkdir()
        old = time.time() - 3 * DAY
        for q in (git_entry, denied):
            os.utime(q, (old, old))
        sibling = folder(self.root, own("sibling"), 3 * DAY, 3000)

        if os.name == "nt":
            subprocess.run(["icacls", str(git_entry), "/deny", "*S-1-1-0:(R)"], capture_output=True, check=False)
            self.addCleanup(subprocess.run, ["icacls", str(git_entry), "/remove:d", "*S-1-1-0"], capture_output=True, check=False)
        else:
            os.chmod(denied, 0o000)
            self.addCleanup(lambda: denied.exists() and os.chmod(denied, 0o700))

        os_denied = False
        try:
            git_entry.is_file()
        except PermissionError:
            os_denied = True

        if os_denied:
            # Real OS permission enforcement (non-root Linux or Windows NTFS ACL): zero mocks.
            self.assertTrue(cleanup._is_git_file(denied))
            self.assertEqual(cleanup._remove(denied, 2000), 0)
            got = cleanup.run_once(root=self.root)
        else:
            # Fallback for root containers where chmod 0o000 still permits stat().
            if os.name != "nt":
                os.chmod(denied, 0o700)
            orig_is_file = pathlib.Path.is_file

            def denied_git_is_file(path_self):
                if path_self == git_entry:
                    raise PermissionError(13, "Access is denied", str(path_self))
                return orig_is_file(path_self)

            pathlib.Path.is_file = denied_git_is_file
            try:
                self.assertTrue(cleanup._is_git_file(denied))
                got = cleanup.run_once(root=self.root)
            finally:
                pathlib.Path.is_file = orig_is_file

        self.assertIsNotNone(got)
        self.assertTrue(denied.exists())
        self.assertFalse(sibling.exists())
        self.assertEqual((got["folders"], got["bytes"], got["names"]), (1, 3000, [sibling.name]))
        self.assertTrue(cleanup.LOG.exists())
        line = json.loads(cleanup.LOG.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((line["folders"], line["bytes"], line["names"]), (1, 3000, [sibling.name]))

    def test_run_once_isolates_git_probe_and_remove_permission_errors_per_candidate(self):
        # Covers the Windows NTFS case where the temp folder is scannable by candidates()
        # while p/.git raises PermissionError inside _remove(), as well as unexpected OSError
        # raised by _remove() for a single candidate.
        self.threads()
        denied = folder(self.root, own("gitacl"), 3 * DAY, 2000)
        git_entry = denied / ".git"
        git_entry.mkdir()
        old = time.time() - 3 * DAY
        for q in (git_entry, denied):
            os.utime(q, (old, old))
        sibling = folder(self.root, own("sibok"), 3 * DAY, 3000)

        orig_is_file = pathlib.Path.is_file

        def denied_git_is_file(path_self):
            if path_self == git_entry:
                raise PermissionError(13, "Access is denied", str(path_self))
            return orig_is_file(path_self)

        pathlib.Path.is_file = denied_git_is_file
        try:
            got = cleanup.run_once(root=self.root)
        finally:
            pathlib.Path.is_file = orig_is_file

        self.assertIsNotNone(got)
        self.assertTrue(denied.exists())
        self.assertFalse(sibling.exists())
        self.assertEqual((got["folders"], got["bytes"], got["names"]), (1, 3000, [sibling.name]))
        line = json.loads(cleanup.LOG.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((line["folders"], line["bytes"], line["names"]), (1, 3000, [sibling.name]))

        broken = folder(self.root, own("broken"), 3 * DAY, 1500)
        survivor_gone = folder(self.root, own("clean2"), 3 * DAY, 2500)
        orig_remove = cleanup._remove

        def flaky_remove(p, size):
            if p == broken:
                raise PermissionError(13, "Access is denied", str(p))
            return orig_remove(p, size)

        cleanup._remove = flaky_remove
        try:
            got2 = cleanup.run_once(root=self.root)
        finally:
            cleanup._remove = orig_remove

        self.assertIsNotNone(got2)
        self.assertTrue(broken.exists())
        self.assertFalse(survivor_gone.exists())
        self.assertIn(survivor_gone.name, got2["names"])
        self.assertNotIn(broken.name, got2["names"])
        line2 = json.loads(cleanup.LOG.read_text(encoding="utf-8").splitlines()[-1])
        self.assertIn(survivor_gone.name, line2["names"])
        self.assertNotIn(broken.name, line2["names"])


class TestBoards(unittest.TestCase):
    """Stand-ins for test boards: a process running a file called server.py, with board-test.json in its data folder."""

    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="cleanup-root-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.saved = (json.loads(json.dumps(store.state.get("threads") or {})), cleanup.LOG)
        cleanup.LOG = TMP / f"cleanup-{self.id().rsplit('.', 1)[-1]}.jsonl"
        self.addCleanup(self.restore)

    def restore(self):
        store.state["threads"], cleanup.LOG = self.saved

    def board(self, name, thread, age_s=0, script=STAND_IN):
        data = self.root / name
        data.mkdir()
        (data / "server.py").write_text(script, encoding="utf-8")       # holds its data folder's lock, as a board
        p = subprocess.Popen([sys.executable, "-I", str(data / "server.py")])
        self.addCleanup(self.end, p)
        (data / cleanup.MARKER).write_text(json.dumps({"pid": p.pid, "started": peers.started(p.pid), "port": 1,
                                                       "thread": thread, "data": str(data)}), encoding="utf-8")
        for _ in range(100):
            if cleanup._lock_held(data):
                break
            time.sleep(0.05)
        # the round sees the board only once the system lists it with its command line (T503's review: on Windows a
        # done thread's board was sometimes missed); a system that lists no command lines goes by the marker alone
        for _ in range(100):
            listed = cleanup._cmdlines()
            if not listed or p.pid in listed:
                break
            time.sleep(0.1)
        if age_s:
            old = time.time() - age_s
            for q in (data / "server.py", data / cleanup.MARKER, data / "board.lock", data):
                os.utime(q, (old, old))
        return p, data

    def end(self, p):
        """The stand-in and whatever it started (a python launcher on Windows starts the real python as its child)."""
        if p.poll() is None:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
            else:
                p.kill()
        p.wait(10)

    def gone(self, p):
        try:
            p.wait(10)
            return True
        except subprocess.TimeoutExpired:
            return False

    def test_boards_of_done_or_gone_threads_stop_others_run_on(self):
        store.state["threads"] = {"T1": {"status": "done"}, "T2": {"status": "working"}}
        done, _ = self.board(own("bdone"), "T1")
        gone, _ = self.board(own("bgone"), "T9")
        working, wdata = self.board(own("bwork"), "T2", age_s=3 * DAY)
        nobody, _ = self.board(own("bnobody"), "")
        got = cleanup.run_once(root=self.root)
        self.assertTrue(self.gone(done) and self.gone(gone))
        self.assertIsNone(working.poll())
        self.assertIsNone(nobody.poll())                     # nothing says whose it is: left alone
        self.assertTrue(wdata.exists())                      # an old folder a running board of a working thread uses
        self.assertEqual(sorted((s["thread"], s["stop"]) for s in got["stopped"]),
                         [("T1", "its thread is done"), ("T9", "its thread is no longer on the board")])

    def forged(self, name, pid, started, thread="T1", lock=True):
        data = self.root / name
        data.mkdir()
        if lock:
            (data / "board.lock").write_text("", encoding="utf-8")
        (data / cleanup.MARKER).write_text(json.dumps({"pid": pid, "started": started, "port": 1, "thread": thread,
                                                       "data": str(data)}), encoding="utf-8")
        return data

    def server_like(self, where):
        """A process running a file called server.py that holds no board lock (the user's own program, say)."""
        where.mkdir(exist_ok=True)
        (where / "server.py").write_text("import time\ntime.sleep(120)\n", encoding="utf-8")
        p = subprocess.Popen([sys.executable, "-I", str(where / "server.py")])
        self.addCleanup(self.end, p)
        for _ in range(100):
            listed = cleanup._cmdlines()
            if not listed or p.pid in listed:
                break
            time.sleep(0.1)
        return p

    @unittest.skipIf(os.name == "nt", "Windows lets go of a dead board's lock late by itself: the launcher test shows it there")
    def test_a_stopped_boards_folder_goes_in_the_same_round_once_its_lock_is_let_go(self):
        store.state["threads"] = {"T1": {"status": "done"}}
        p, data = self.board(own("linger"), "T1", age_s=3 * DAY, script=LINGERING)
        got = cleanup.run_once(root=self.root)
        self.assertTrue(self.gone(p))
        self.assertEqual([(s["thread"], s["stop"]) for s in got["stopped"]], [("T1", "its thread is done")])
        self.assertFalse(data.exists())
        self.assertEqual(got["names"], [own("linger")])

    def test_a_forged_marker_stops_nothing(self):
        # T534's review: a board-test.json anyone wrote, naming another process's number, is not believed
        store.state["threads"] = {"T1": {"status": "done"}}
        other = self.server_like(self.root / "elsewhere")
        started = peers.started(other.pid)
        self.forged(own("f1"), other.pid, started, lock=False)              # nobody holds that folder's lock
        self.forged(own("f2"), other.pid, (started or 0) + 1)                # another start time: a reused number
        self.forged(own("f3"), os.getpid(), peers.started(os.getpid()))     # this process: runs no server.py
        got = cleanup.run_once(root=self.root)
        self.assertIsNone(other.poll())
        self.assertEqual((got or {}).get("boards", 0), 0)

    def test_a_marker_outside_the_boards_own_folders_is_not_read(self):
        store.state["threads"] = {"T1": {"status": "done"}}
        p, _ = self.board("board-not-made-by-the-board", "T1")             # a real board, in a folder not the board's
        got = cleanup.run_once(root=self.root)
        self.assertIsNone(p.poll())
        self.assertEqual((got or {}).get("boards", 0), 0)

    def launcher_board(self, name, thread, age_s=0):
        """A board started through a launcher that ends while its server.py child runs on (a venv python, uv or the py
        launcher can do so): the marker names the launcher's number, the server lives under another."""
        data = self.root / name
        data.mkdir()
        (data / "server.py").write_text(STAND_IN, encoding="utf-8")       # holds its data folder's lock, as a board
        (data / "launch.py").write_text(
            "import subprocess, sys\n"
            "kw = {'creationflags': 0x00000200 | 0x00000008} if sys.platform == 'win32' else {'start_new_session': True}\n"
            "c = subprocess.Popen([sys.executable, '-I', sys.argv[1]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)\n"
            "print(c.pid, flush=True)\n", encoding="utf-8")
        r = subprocess.run([sys.executable, "-I", str(data / "launch.py"), str(data / "server.py")], capture_output=True,
                           text=True, timeout=60)
        child = int(r.stdout.split()[0])
        self.addCleanup(self.kill_pid, child)
        shim = child + 100000                                  # (a number no process holds: the launcher is gone)
        (data / cleanup.MARKER).write_text(json.dumps({"pid": shim, "started": None, "port": 1, "thread": thread,
                                                       "data": str(data)}), encoding="utf-8")
        for _ in range(100):
            listed = cleanup._cmdlines()
            if (not listed or child in listed) and cleanup._lock_held(data):
                break
            time.sleep(0.1)
        if age_s:
            old = time.time() - age_s
            for q in (data / "server.py", data / "launch.py", data / cleanup.MARKER, data / "board.lock", data):
                os.utime(q, (old, old))
        return child, data

    def kill_pid(self, pid):
        if cleanup._alive(pid):
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
            else:
                os.kill(pid, 9)

    def test_a_server_whose_launcher_has_ended_is_still_stopped_and_its_folder_kept_while_it_runs(self):
        store.state["threads"] = {"T1": {"status": "done"}, "T2": {"status": "working"}}
        done, ddata = self.launcher_board(own("ldone"), "T1", age_s=3 * DAY)
        working, wdata = self.launcher_board(own("lwork"), "T2", age_s=3 * DAY)
        if not cleanup._cmdlines().get(done):
            self.skipTest("this system doesn't tell command lines")
        saved = cleanup._stop
        try:
            cleanup._stop = lambda pid, started=None: False                  # a stop that does not take: nothing counts as stopped
            got = cleanup.run_once(root=self.root)
        finally:
            cleanup._stop = saved
        self.assertTrue(cleanup._alive(done))
        self.assertTrue(ddata.exists())                        # its server still runs: the old folder stays
        self.assertIsNone(got)
        got = cleanup.run_once(root=self.root)
        self.assertFalse(cleanup._alive(done))
        self.assertTrue(cleanup._alive(working))               # a working thread's board is left alone
        self.assertTrue(wdata.exists())
        self.assertEqual([(s["thread"], s["stop"]) for s in got["stopped"]], [("T1", "its thread is done")])
        self.assertFalse(ddata.exists())

    def test_an_old_board_without_marker_goes_by_the_thread_folder_its_server_runs_from(self):
        work = self.root / "clone"
        # (listed once the process has started its script: asked at once after the start, a busy system listed it
        # without its command line yet, and the test was skipped as if the system told none)
        p = self.server_like(work)
        if not cleanup._cmdlines().get(p.pid):
            self.skipTest("this system doesn't tell command lines")
        store.state["threads"] = {"T5": {"status": "working", "cwd": str(work)}}
        cleanup.run_once(root=self.root)
        self.assertIsNone(p.poll())
        store.state["threads"]["T5"]["status"] = "done"
        cleanup.run_once(root=self.root)
        self.assertTrue(self.gone(p))

    def test_ancestor_cwd_does_not_stop_sibling_standalone_board_while_exact_cwd_still_stops(self):
        workspace = pathlib.Path(tempfile.mkdtemp(prefix="cleanup-workspace-"))
        self.addCleanup(shutil.rmtree, workspace, True)
        clean_env = {k: v for k, v in os.environ.items() if k != "BOARD_RUN_THREAD"}

        def spawn_plain(where):
            where.mkdir(parents=True, exist_ok=True)
            (where / "server.py").write_text("import time\ntime.sleep(120)\n", encoding="utf-8")
            proc = subprocess.Popen([sys.executable, "-I", str(where / "server.py")], env=clean_env)
            self.addCleanup(self.end, proc)
            for _ in range(100):
                listed = cleanup._cmdlines()
                if not listed or proc.pid in listed:
                    break
                time.sleep(0.1)
            return proc

        staging = workspace / "board-staging"
        (staging / ".git").mkdir(parents=True)
        (staging / ".env").write_text("BOARD_PORT=8899\n", encoding="utf-8")
        staging_proc = spawn_plain(staging)

        lock_only = workspace / "board-lockonly"
        (lock_only / "data").mkdir(parents=True)
        (lock_only / "data" / "board.lock").write_text("", encoding="utf-8")
        lock_only_proc = spawn_plain(lock_only)

        exact = workspace / "exact-clone"
        exact_proc = spawn_plain(exact)

        listed = cleanup._cmdlines()
        if not listed.get(staging_proc.pid) or not listed.get(exact_proc.pid):
            self.skipTest("this system doesn't tell command lines")

        store.state["threads"] = {
            "T_ANC": {"status": "done", "cwd": str(workspace)},
            "T_EXACT": {"status": "done", "cwd": str(exact)},
        }
        got = cleanup.run_once(root=self.root)
        self.assertIsNone(staging_proc.poll())
        self.assertIsNone(lock_only_proc.poll())
        self.assertTrue(self.gone(exact_proc))
        self.assertIsNotNone(got)
        stopped = [(s["pid"], s["thread"]) for s in got["stopped"]]
        self.assertIn((exact_proc.pid, "T_EXACT"), stopped)
        self.assertEqual({thread for _, thread in stopped}, {"T_EXACT"})
        self.assertTrue(all(pid not in (staging_proc.pid, lock_only_proc.pid) for pid, _ in stopped))
        self.assertIsNone(
            cleanup.owner(staging_proc.pid, f"{sys.executable} {staging / 'nested' / 'server.py'}", None, store.state, root=self.root)
        )

    def test_a_board_installation_or_a_cloud_threads_folder_is_never_a_done_threads_test_board(self):
        # 22 Dec: Staging's own board (board-staging/server.py, its .env beside it) was stopped as a done thread's test
        # board: that thread, a cloud one, had board-staging as its folder
        workspace = pathlib.Path(tempfile.mkdtemp(prefix="cleanup-install-"))
        self.addCleanup(shutil.rmtree, workspace, True)
        clean_env = {k: v for k, v in os.environ.items() if k != "BOARD_RUN_THREAD"}

        def spawn(where):
            where.mkdir(parents=True, exist_ok=True)
            (where / "server.py").write_text("import time\ntime.sleep(120)\n", encoding="utf-8")
            proc = subprocess.Popen([sys.executable, "-I", str(where / "server.py")], env=clean_env)
            self.addCleanup(self.end, proc)
            for _ in range(100):
                listed = cleanup._cmdlines()
                if not listed or proc.pid in listed:
                    break
                time.sleep(0.1)
            return proc

        install = workspace / "board-staging"
        (install / ".git").mkdir(parents=True)
        (install / ".env").write_text("BOARD_PORT=8898\n", encoding="utf-8")
        install_proc = spawn(install)
        cloud_clone = workspace / "cloud-clone"
        cloud_proc = spawn(cloud_clone)
        local_clone = workspace / "local-clone"
        local_proc = spawn(local_clone)
        listed = cleanup._cmdlines()
        if not all(listed.get(proc.pid) for proc in (install_proc, cloud_proc, local_proc)):
            self.skipTest("this system doesn't tell command lines")

        store.state["threads"] = {
            "T_INSTALL": {"status": "done", "cwd": str(install)},
            "T_CLOUD": {"status": "done", "cloud": True, "cwd": str(cloud_clone)},
            "T_LOCAL": {"status": "done", "cwd": str(local_clone)},
        }
        got = cleanup.run_once(root=self.root)
        self.assertIsNone(install_proc.poll())
        self.assertIsNone(cloud_proc.poll())
        self.assertTrue(self.gone(local_proc))                 # a local thread's own test board still goes
        self.assertEqual({s["thread"] for s in got["stopped"]}, {"T_LOCAL"})


class Stop(unittest.TestCase):
    """What counts is whether the board is gone, not what the stop command said (T432's review: on Windows with a
    launcher, taskkill /T says "no running instance" with 255 for a board it did stop)."""

    def test_a_stop_command_that_fails_for_a_board_that_is_gone_is_a_stop(self):
        alive = iter([False])
        saved = (cleanup.subprocess.run, cleanup.os.kill, cleanup._alive, cleanup._WIN)
        try:
            cleanup._alive = lambda pid: next(alive, False)
            cleanup.subprocess.run = lambda *a, **kw: subprocess.CompletedProcess(a, 255, b"", b"no running instance")
            cleanup._WIN = True
            self.assertTrue(cleanup._stop(424242))
            cleanup._WIN = False
            def gone(pid, sig):
                raise ProcessLookupError(pid)
            cleanup.os.kill = gone
            self.assertTrue(cleanup._stop(424242))
        finally:
            cleanup.subprocess.run, cleanup.os.kill, cleanup._alive, cleanup._WIN = saved

    def test_a_number_that_went_to_another_process_is_not_stopped(self):
        killed = []
        saved = (cleanup.subprocess.run, cleanup.os.kill, cleanup.peers.started)
        saved_alive = cleanup._alive
        try:
            cleanup._alive = lambda pid: True
            cleanup.peers.started = lambda pid: 222
            cleanup.subprocess.run = lambda *a, **kw: killed.append(a)
            cleanup.os.kill = lambda pid, sig: killed.append((pid, sig))
            self.assertFalse(cleanup._stop(424242, started=111))
        finally:
            cleanup.subprocess.run, cleanup.os.kill, cleanup.peers.started = saved
            cleanup._alive = saved_alive
        self.assertEqual(killed, [])

    def test_a_child_that_went_with_its_launcher_counts_as_stopped(self):
        saved = cleanup._alive
        try:
            cleanup._alive = lambda pid: False
            self.assertTrue(cleanup._stop(424242, started=111))
        finally:
            cleanup._alive = saved

    def test_a_board_that_stays_is_no_stop(self):
        saved = (cleanup.os.kill, cleanup._alive, cleanup._gone_within, cleanup._WIN)
        try:
            cleanup._alive = lambda pid: True
            cleanup.os.kill = lambda pid, sig: None
            cleanup._WIN = False
            cleanup._gone_within = lambda pid, secs: False
            self.assertFalse(cleanup._stop(424242))
        finally:
            cleanup.os.kill, cleanup._alive, cleanup._gone_within, cleanup._WIN = saved


class TheLoopStarts(unittest.TestCase):
    """board/app.py start_cleanup: the live board starts the hourly round, a test board and BOARD_CLEANUP=0 don't."""

    def setUp(self):
        from board import app
        self.app = app
        self.started = []
        saved = (app.threading.Thread, cleanup.is_test_data, cleanup.mark_test_board, os.environ.get("BOARD_CLEANUP"))
        self.addCleanup(self.restore, saved)
        test = self

        class Thread:
            def __init__(self, target=None, daemon=None, name=None, **kw):
                self.target = target

            def start(self):
                test.started.append(self.target)

        app.threading.Thread = Thread
        cleanup.mark_test_board = lambda: None
        os.environ.pop("BOARD_CLEANUP", None)

    def restore(self, saved):
        self.app.threading.Thread, cleanup.is_test_data, cleanup.mark_test_board, flag = saved
        if flag is None:
            os.environ.pop("BOARD_CLEANUP", None)
        else:
            os.environ["BOARD_CLEANUP"] = flag

    def test_the_live_board_starts_the_hourly_round(self):
        cleanup.is_test_data = lambda data=None: False
        self.assertTrue(self.app.start_cleanup())
        self.assertEqual(self.started, [cleanup.loop])

    def test_a_test_board_and_a_board_with_cleanup_off_do_not(self):
        cleanup.is_test_data = lambda data=None: True
        self.assertFalse(self.app.start_cleanup())
        cleanup.is_test_data = lambda data=None: False
        os.environ["BOARD_CLEANUP"] = "0"
        self.assertFalse(self.app.start_cleanup())
        self.assertEqual(self.started, [])


class Marks(unittest.TestCase):
    def test_a_test_board_marks_itself_the_live_board_never(self):
        self.assertTrue(cleanup.is_test_data())               # this file's data folder is in the temp folder
        os.environ["BOARD_RUN_THREAD"] = "T7"
        try:
            cleanup.mark_test_board()
        finally:
            del os.environ["BOARD_RUN_THREAD"]
        m = json.loads((TMP / cleanup.MARKER).read_text(encoding="utf-8"))
        self.assertEqual((m["pid"], m["thread"]), (os.getpid(), "T7"))
        self.assertFalse(cleanup.is_test_data(HERE / "data"))

    def test_an_agent_run_carries_its_thread_for_the_boards_its_tests_start(self):
        self.assertEqual(peers.mark_env({}, "T3")["BOARD_RUN_THREAD"], "T3")


class TheTestRunItself(unittest.TestCase):
    def test_this_run_puts_its_temp_files_in_one_folder_removed_at_the_end(self):
        self.assertEqual(pathlib.Path(tempfile.gettempdir()), run_tmp.RUN_TMP)
        self.assertTrue(run_tmp.RUN_TMP.name.startswith("board-testrun-"))
        self.assertTrue(TMP.is_relative_to(run_tmp.RUN_TMP))
        self.assertEqual(os.environ["TMPDIR"], str(run_tmp.RUN_TMP))   # what a test starts puts its files there too


if __name__ == "__main__":
    unittest.main()
