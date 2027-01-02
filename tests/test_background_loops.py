"""One background loop per job, one registration per watch, and a cleanup that only its users load.
Real threads and a real interpreter; nothing is patched.
Run:  python -I -m pytest tests/test_background_loops.py
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-loops-test-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import app, fsguard, orch, permissions


class OneLoop(unittest.TestCase):
    def test_concurrent_starts_leave_one_running_loop(self):
        stop = threading.Event()
        runs: list[int] = []

        def loop():
            runs.append(1)
            stop.wait(10)

        self.addCleanup(stop.set)
        got: list[bool] = []
        gate = threading.Barrier(12)

        def start():
            gate.wait()
            got.append(app.start_loop("board-loops-test-one", loop))

        ts = [threading.Thread(target=start) for _ in range(12)]
        [t.start() for t in ts]
        [t.join(5) for t in ts]
        self.assertEqual(got.count(True), 1)
        self.assertEqual(len([t for t in threading.enumerate() if t.name == "board-loops-test-one"]), 1)
        stop.set()
        for t in threading.enumerate():
            if t.name == "board-loops-test-one":
                t.join(5)
        self.assertTrue(app.start_loop("board-loops-test-one", lambda: None))     # a finished loop may start again


class OnePermissionWatcher(unittest.TestCase):
    def test_repeated_startup_keeps_one_permission_poller(self):
        first = app.start_loop("permission-watch", permissions.watch_permissions)
        again = [app.start_loop("permission-watch", permissions.watch_permissions) for _ in range(5)]
        self.assertFalse(any(again))
        self.assertEqual(len([t for t in threading.enumerate() if t.name == "permission-watch"]), 1)
        self.assertIn("start_loop(\"permission-watch\", permissions.watch_permissions)",
                      (HERE / "board" / "core" / "app.py").read_text(encoding="utf-8"))
        self.assertTrue(first or any(t.name == "permission-watch" for t in threading.enumerate()))


class OneWatch(unittest.TestCase):
    def test_concurrent_registrations_add_a_watch_once(self):
        def watch():
            return None

        gate = threading.Barrier(12)
        got: list[bool] = []

        def add():
            gate.wait()
            got.append(orch.add_watch(watch))

        ts = [threading.Thread(target=add) for _ in range(12)]
        [t.start() for t in ts]
        [t.join(5) for t in ts]
        try:
            self.assertEqual(got.count(True), 1)
            self.assertEqual(orch.WATCHES.count(watch), 1)
        finally:
            orch.WATCHES.remove(watch)

    def test_the_handover_watch_is_in_the_list_once(self):
        orch.add_watch(orch.supervisor_handover_watch)
        self.assertEqual(orch.WATCHES.count(orch.supervisor_handover_watch), 1)


class CleanupStaysOut(unittest.TestCase):
    def test_modules_that_only_guard_paths_do_not_load_the_cleanup(self):
        code = (f"import sys; sys.path.insert(0, {str(HERE)!r})\n"
                "import board.fsguard, board.scratch, board.diskjobs, board.plugins, board.morning_report, "
                "board.engines.codex_cloud\n"
                "assert 'board.cleanup' not in sys.modules, 'cleanup loaded'\n")
        env = dict(os.environ, BOARD_DATA=str(TMP / "data2"))
        r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_read_only_file_is_removed_and_a_link_is_seen(self):
        d = TMP / "ro"
        (d / "sub").mkdir(parents=True)
        f = d / "sub" / "x.txt"
        f.write_text("x")
        f.chmod(0o400)
        try:
            (d / "link").symlink_to(d / "sub", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("this host may not create symlinks")
        self.assertTrue(fsguard.is_link(d / "link"))
        self.assertFalse(fsguard.is_link(d / "sub"))
        fsguard.rmtree(d)
        self.assertFalse(d.exists())


if __name__ == "__main__":
    unittest.main()
