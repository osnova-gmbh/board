"""A full local run always ends with pytest's summary line: no test can end the test process early.

On 13 Dec a full run stopped at 83%, inside test_self_update, with exit code 0 and no summary: the board's restart
(runs.restart_board, which ends with os._exit(0)) was reached for real because that file's tests ran against the board
modules of another test file. tests/conftest.py now puts each file's own board back in sys.modules for its tests and
turns os._exit, a signal or kill of the test process itself
and os.abort into failures of the run. These tests run small suites under that conftest in a child pytest.
Run:  python -m pytest tests/test_suite_runs_to_its_summary.py
"""
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SUMMARY = re.compile(r"^=* ?\d+ (passed|failed)\b.* in [\d.]+s\b", re.M)    # pytest's last line, with -q or without


def run_suite(files: dict) -> subprocess.CompletedProcess:
    root = pathlib.Path(tempfile.mkdtemp(prefix="board-summary-test-"))
    try:
        (root / "tests").mkdir()
        shutil.copy(HERE / "conftest.py", root / "tests" / "conftest.py")
        for name, src in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            parts = src if isinstance(src, tuple) else (src,)
            (root / name).write_text("".join(textwrap.dedent(x) for x in parts), encoding="utf-8")
        return subprocess.run([sys.executable, "-m", "pytest", "tests", "-p", "no:cacheprovider", "-q", "--color=no"],
                              cwd=root, capture_output=True, text=True, timeout=120,
                              env={k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")})
    finally:
        shutil.rmtree(root, ignore_errors=True)


# a tiny package standing in for the board: a restart that ends the process, reached by a call-time import
PKG = {
    "board/__init__.py": "",
    "board/runs.py": """
        import os
        def restart_board():
            os._exit(0)
    """,
    "board/selfupdate.py": """
        def restart_now():
            from . import runs
            runs.restart_board()
            return "restarting"
    """,
}
# like every test file of the board: a fresh board of its own at import time
FRESH = """
    import pathlib, sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
    for _n in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
        del sys.modules[_n]
    from board import runs, selfupdate
"""


class SuiteEndsWithItsSummary(unittest.TestCase):
    def test_a_file_runs_against_its_own_board_not_the_last_one_imported(self):
        r = run_suite({**PKG,
                       "tests/test_a_restart.py": (FRESH, """
                           def test_restart_is_stubbed():
                               runs.restart_board = lambda: None
                               assert selfupdate.restart_now() == "restarting"
                       """),
                       "tests/test_b_later.py": (FRESH, """
                           def test_other():
                               assert runs.restart_board
                       """)})
        self.assertRegex(r.stdout, SUMMARY, r.stdout + r.stderr)
        self.assertIn("2 passed", r.stdout, r.stdout + r.stderr)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_os_exit_in_a_test_fails_the_run_instead_of_ending_it(self):
        r = run_suite({**PKG,
                       "tests/test_a_exit.py": (FRESH, """
                           def test_ends_the_process():
                               runs.restart_board()
                       """),
                       "tests/test_b_after.py": """
                           def test_still_runs():
                               pass
                       """})
        self.assertRegex(r.stdout, SUMMARY, r.stdout + r.stderr)
        self.assertIn("1 failed, 1 passed", r.stdout, r.stdout + r.stderr)
        self.assertNotEqual(r.returncode, 0)

    def test_os_exit_from_a_timer_after_the_test_fails_the_run(self):
        r = run_suite({**PKG,
                       "tests/test_a_timer.py": (FRESH, """
                           import threading, time
                           def test_starts_a_timer():
                               threading.Timer(0.2, runs.restart_board).start()
                           def test_later():
                               time.sleep(1)
                       """)})
        self.assertRegex(r.stdout, SUMMARY, r.stdout + r.stderr)
        self.assertIn("tried to end the test process", r.stdout, r.stdout + r.stderr)
        self.assertNotEqual(r.returncode, 0)

    def test_a_signal_or_kill_of_its_own_process_fails_the_run_instead_of_ending_it(self):
        r = run_suite({"tests/test_a_kill.py": """
                           import os, signal, subprocess, sys
                           def test_kill_own_pid():
                               os.kill(os.getpid(), signal.SIGTERM)
                           def test_raise_signal():
                               signal.raise_signal(signal.SIGTERM)
                           def test_abort():
                               os.abort()
                           def test_kill_tree_of_own_pid():          # what stopping a run with this process's id does
                               if os.name == "nt":
                                   subprocess.run(["taskkill", "/PID", str(os.getpid()), "/T", "/F"], capture_output=True)
                               else:
                                   subprocess.run(["kill", "-9", str(os.getpid())])
                           def test_other_processes_still_run_and_can_be_killed():
                               p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
                               os.kill(p.pid, signal.SIGTERM)
                               p.wait(timeout=10)
                       """,
                       "tests/test_b_after.py": """
                           def test_still_runs():
                               pass
                       """})
        self.assertRegex(r.stdout, SUMMARY, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"4 failed, 2 passed", r.stdout + r.stderr)
        self.assertNotEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()
