"""Real detached checkouts and restart boundaries. No installed board or live data is used."""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-wave4a-")).resolve()
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]
from board import adopt, config, events, intake, pagefiles, peers, quiet, runs, selfupdate as su, store

assert config.DATA.resolve() == TMP


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


class Repo(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), "-c", "user.name=test", "-c",
                                        "user.email=test@example.invalid", "-c", "core.autocrlf=false", *args],
                                       text=True).strip()

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "test")
        return self.git("rev-parse", "HEAD")

    def setUp(self):
        self.repo = pathlib.Path(tempfile.mkdtemp(dir=TMP)).resolve()
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        self.git("init", "-q", "-b", "main")
        self.enterContext(mock.patch.multiple(su, REPO=self.repo, LOG=TMP / self._testMethodName, START="", _blacklist=set()))
        self.enterContext(mock.patch.object(pagefiles, "REPO", self.repo))
        self.enterContext(mock.patch.dict(os.environ, BOARD_PAGE_FROM_DISK="0"))
        pagefiles.reset()
        self.addCleanup(pagefiles.reset)
        self.server = self.repo / "server.py"
        self.server.write_bytes(b"pass\n")
        self.first = self.commit()

    def clean(self, head):
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("status", "--porcelain"), "")
        paths = [pathlib.Path(x[9:]).resolve() for x in self.git("worktree", "list", "--porcelain").splitlines()
                 if x.startswith("worktree ")]
        self.assertEqual(paths, [self.repo])

    def test_real_board(self):
        for folder in ("board", "static"):
            shutil.copytree(HERE / folder, self.repo / folder, ignore=shutil.ignore_patterns("__pycache__"))
        for path in HERE.glob("*.py"):
            shutil.copyfile(path, self.repo / path.name)
        for path in HERE.glob("*.example.*"):
            shutil.copyfile(path, self.repo / path.name)
        (self.repo / "deploy" / "vps").mkdir(parents=True)
        for path in (HERE / "deploy" / "vps").glob("*.py"):     # policy.py reads the provider CLI's name from its adapter
            shutil.copyfile(path, self.repo / "deploy" / "vps" / path.name)
        target = self.commit()
        self.git("reset", "--hard", self.first)
        original = '{"threads":{"T1":{"run":"running","status":"working"}},"messages":[],"permissions":[]}'
        config.STATE_FILE.write_text(original, encoding="utf-8")
        ok, why = su.canary_check(target)
        self.clean(self.first)
        self.assertTrue(ok, why)
        self.assertEqual(config.STATE_FILE.read_text(encoding="utf-8"), original)

    def test_syntax_error(self):
        self.server.write_text("def oops(:\n", encoding="utf-8")
        target = self.commit()
        self.git("reset", "--hard", self.first)
        ok, why = su.canary_check(target)
        self.clean(self.first)
        self.assertFalse(ok)
        self.assertIn("SyntaxError", why)

    def test_timeout_and_exception(self):
        self.server.write_text("import time; time.sleep(60)\n", encoding="utf-8")
        target = self.commit()
        self.assertFalse(su.canary_check(target, .5)[0])
        self.clean(target)
        with mock.patch.object(su, "_probe", side_effect=RuntimeError("test")):
            self.assertFalse(su.canary_check(target)[0])
        self.clean(target)

    def test_failed_static_release_is_held_once(self):
        with mock.patch.object(su, "canary_check", return_value=(False, "bad")) as check, \
                mock.patch.object(events, "record_event") as record:
            for _ in range(2):
                self.assertEqual(su.apply(self.first, "bad", False, 0, False), "held")
            check.assert_called_once_with("bad")
            self.assertEqual(record.call_args.kwargs["level"], "now")
            self.assertEqual(json.loads(su.LOG.read_text())["event"], "canary-failed")
        self.clean(self.first)

    def test_failure_after_restart_restores_lkg(self):
        shutil.copytree(HERE / "board", self.repo / "board", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copyfile(HERE / "skills.py", self.repo / "skills.py")
        self.server.write_text(
            "import os, pathlib\n"
            "path = pathlib.Path(os.environ['BOARD_SESSION_FILE'])\n"
            "path.replace(path.parent / 'recovered')\n", encoding="utf-8")
        good = self.commit()
        su.mark_start()
        self.assertTrue(su.mark_lkg())
        self.server.write_text("raise SystemExit(1)\n", encoding="utf-8")
        bad = self.commit()
        data = TMP / "monitor"
        runtime = data / "runtime"
        runtime.mkdir(parents=True)
        env = dict(os.environ, BOARD_ROLLBACK_SHA=good, BOARD_DATA=str(data), BOARD_SESSION="test-cookie")
        env.pop("BOARD_SESSION_FILE", None)
        subprocess.run(su.supervisor_command(), env=env, cwd=self.repo, check=True, timeout=15)
        for _ in range(50):
            if (runtime / "recovered").exists():
                break
            time.sleep(.05)
        self.assertEqual((runtime / "recovered").read_text(), "test-cookie")
        self.assertEqual(self.git("rev-parse", "HEAD"), good)
        self.assertFalse(list(runtime.glob("session-*")))
        su.LOG = data / "updates.jsonl"
        self.assertEqual(json.loads(su.LOG.read_text())["event"], "auto-rollback")
        self.assertTrue(su.rejected(bad))

    def test_dirty_folder_blocks_rollback(self):
        self.server.write_text("changed\n", encoding="utf-8")
        self.commit()
        su.mark_start()
        self.server.write_text("local edits\n", encoding="utf-8")
        self.assertFalse(su.rollback_to(self.first))
        self.assertEqual(self.server.read_text(), "local edits\n")

    def test_pin_and_singleflight(self):
        self.server.write_bytes(b"new\n")
        self.commit()
        self.server.write_bytes(b"dirty\n")
        su.START = self.first
        with mock.patch.object(pagefiles, "_git", wraps=pagefiles._git) as git, ThreadPoolExecutor(12) as pool:
            self.assertEqual(list(pool.map(pagefiles.read, ["server.py"] * 30)), [b"pass\n"] * 30)
            self.assertEqual(git.call_count, 1)
        su.START = ""
        self.assertEqual(pagefiles.read("server.py"), b"new\n")
        with mock.patch.object(pagefiles, "HEAD_TTL", 0), mock.patch.object(pagefiles, "_git", return_value=None):
            self.assertEqual(pagefiles.read("server.py"), b"new\n")
            with self.assertRaises(OSError):
                pagefiles.read("uncached")
        pagefiles.reset()
        with mock.patch.object(pagefiles, "_git", return_value=None), self.assertRaises(OSError):
            pagefiles.read("server.py")
        with mock.patch.dict(os.environ, BOARD_PAGE_FROM_DISK="1"):
            self.assertEqual(pagefiles.read("server.py"), b"dirty\n")


class Survival(unittest.TestCase):
    def test_unknown_process_is_never_declared_dead(self):
        t = {"pid": 42, "pidStarted": 123}
        with mock.patch.object(peers, "started", return_value=None), mock.patch.object(store, "_alive", return_value=None) as alive:
            self.assertFalse(store.gone(t))
            alive.return_value = False
            self.assertTrue(store.gone(t))

    def test_barrier_drains_and_releases_on_exception(self):
        ready, done = threading.Event(), threading.Event()

        def work():
            with quiet.doing("answer", "T1"):
                ready.set()
                done.wait(3)
                raise ValueError

        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(work)
            self.assertTrue(ready.wait(2))
            self.assertTrue(quiet.wait_quiet(0))
            done.set()
            self.assertRaises(ValueError, result.result)
            self.assertFalse(quiet.wait_quiet(.5))

    def test_log_offset_is_bytes_and_bound_to_run(self):
        path = TMP / "T1-aaaa00.jsonl"
        path.write_bytes("é\nnext\n".encode())
        state = {"threads": {"T1": {"runId": "aaaa00"}}}
        with mock.patch.object(store, "state", state):
            runs._keep_place("T1", "aaaa00", {"run": "aaaa00", "offset": 3})
            self.assertEqual(state["threads"]["T1"]["logOffset"], 3)
            off, _ = runs.resume_point("T1", "aaaa00", path)
            self.assertEqual(next(runs.tail(path, 123, off)), "next\n")
            self.assertEqual(runs.resume_point("T1", "bbbb00", path), (0, None))

    def test_adopt_marked_idle_run_only_once(self):
        log = config.LOGS / "T2-123abc.jsonl"
        log.touch()
        state = {"threads": {"T2": {"run": "idle"}}, "messages": []}
        with mock.patch.multiple(store, state=state, procs={}, save_and_push=mock.Mock(), log_decision=mock.Mock()), \
                mock.patch.object(adopt, "root_of", return_value=os.getpid()), mock.patch.object(runs, "pid_alive", return_value=True), \
                mock.patch.object(threading, "Thread") as reader:
            self.assertEqual(adopt.take("T2", "123abc", os.getpid()), "adopted")
            self.assertEqual(adopt.take("T2", "123abc", os.getpid()), "current")
            self.assertEqual(adopt.take("T2", "456abc", os.getpid()), "stray")
            reader.assert_called_once()
            self.assertEqual(state["threads"]["T2"]["pid"], os.getpid())

    def test_health_window_and_deadline(self):
        now = [0.0]

        def advance(seconds):
            now[0] += seconds

        with mock.patch.object(su.time, "monotonic", side_effect=lambda: now[0]), \
                mock.patch.object(su.time, "sleep", side_effect=advance), mock.patch.object(su, "_probe") as probe, \
                mock.patch.object(su, "_get", return_value=(b'{"threads":{}}', "")):
            self.assertTrue(su._healthy())
            self.assertEqual(now[0], 60)
            probe.side_effect = TimeoutError
            self.assertFalse(su._healthy())
            self.assertEqual(now[0], 70)

    def test_checks_and_intake(self):
        with mock.patch.object(su, "on_github", return_value=True), mock.patch.object(shutil, "which", return_value=None):
            self.assertEqual(su.main_checks("abc"), "unknown")
        with mock.patch.object(intake, "running", return_value={}):
            self.assertIn("intake", " ".join(su.busy()))


class Pieces(unittest.TestCase):
    def test_the_root_is_the_topmost_marked_process_without_a_gap(self):
        marks = {1: "T1", 2: "T1", 3: "T1", 4: "", 5: "T1"}
        with mock.patch.object(peers, "ancestry", return_value=[1, 2, 3, 4, 5]), \
                mock.patch.object(peers, "marked", side_effect=marks.get):
            self.assertEqual(adopt.root_of(1, "T1"), 3)
        marks = {1: "", 2: "T1", 3: ""}                      # a bridge started with an environment of its own
        with mock.patch.object(peers, "ancestry", return_value=[1, 2, 3]), \
                mock.patch.object(peers, "marked", side_effect=marks.get):
            self.assertEqual(adopt.root_of(1, "T1"), 2)
        marks = {1: "", 2: "T2", 3: "T1"}                    # another thread's agent: nothing
        with mock.patch.object(peers, "ancestry", return_value=[1, 2, 3]), \
                mock.patch.object(peers, "marked", side_effect=marks.get):
            self.assertIsNone(adopt.root_of(1, "T1"))

    def test_a_log_is_named_by_its_run_and_nothing_else(self):
        (config.LOGS / "T9-feed0001.jsonl").write_text("", encoding="utf-8")
        self.assertEqual(adopt.log_of("T9", "feed0001"), config.LOGS / "T9-feed0001.jsonl")
        self.assertIsNone(adopt.log_of("T9", "../feed0001"))
        self.assertIsNone(adopt.log_of("T9", "feed0002"))


class AtStart(unittest.TestCase):
    """store.py at start: a run whose process may still be there is re-attached, never continued beside it."""

    def test_only_a_process_surely_gone_counts_as_gone(self):
        other = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(30)"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        me = other.pid
        self.assertFalse(store.gone({"pid": me, "pidStarted": peers.started(me)}))
        self.assertTrue(store.gone({"pid": me, "pidStarted": 12345}), "its number belongs to another process now")
        with mock.patch.object(peers, "started", return_value=None):
            self.assertFalse(store.gone({"pid": me, "pidStarted": 12345}), "can't say: it may be there")
            self.assertTrue(store.gone({"pid": 2 ** 22 + 9, "pidStarted": 12345}), "no process has its number")
        self.assertFalse(store.gone({"pid": 2 ** 22 + 9}), "no start time saved: re-attached, its log read to its end")

    @unittest.skipUnless(sys.platform.startswith("linux"), "found by /proc")
    def test_a_run_whose_id_was_never_saved_is_found_by_its_mark(self):
        log = config.LOGS / "T5-aaaa0001.jsonl"
        p = runs.spawn([sys.executable, "-I", "-c", "import time; time.sleep(30)"], str(TMP), log, dict(os.environ))
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.assertEqual(adopt.find_run("T5"), (p.pid, str(log.resolve()), "aaaa0001"))
        self.assertIsNone(adopt.find_run("T5", skip={p.pid}))
        self.assertIsNone(adopt.find_run("T6"))


if __name__ == "__main__":
    unittest.main()
