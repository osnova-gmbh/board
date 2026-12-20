"""A test run that dies (killed, or its shell gone) takes every process it started with it: nothing outlives it on
the owner's PC (19 Dec: Board servers and a 6-worker suite outlived their launchers by hours)."""
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent

INNER = '''
import pathlib, subprocess, sys, time
def test_starts_a_long_child():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    pathlib.Path(r"{pidfile}").write_text(str(child.pid))
    time.sleep(600)
'''


def alive(pid):
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
    return str(pid) in out


@unittest.skipUnless(os.name == "nt", "windows only")
class TestRunLeavesNothing(unittest.TestCase):
    def test_a_killed_test_run_takes_its_children_with_it(self):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-killjob-"))
        pidfile = tmp / "child.pid"
        test = HERE / "tests" / f"_killjob_probe_{os.getpid()}.py"      # under tests/, so conftest.py applies
        test.write_text(INNER.format(pidfile=pidfile), encoding="utf-8")
        self.addCleanup(test.unlink, missing_ok=True)
        env = {k: v for k, v in os.environ.items() if k != "BOARD_TEST_JOB"}   # as a run started from a shell
        run = subprocess.Popen([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(test)],
                               cwd=HERE, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: run.poll() is None and run.kill())
        deadline = time.time() + 60
        while not pidfile.exists() and time.time() < deadline:
            time.sleep(0.2)
        child = int(pidfile.read_text())
        self.assertTrue(alive(child))
        run.kill()                                    # TerminateProcess: no finally block, no cleanup runs
        run.wait(timeout=30)
        deadline = time.time() + 15
        while alive(child) and time.time() < deadline:
            time.sleep(0.2)
        self.assertFalse(alive(child), "the test run's child outlived it")


if __name__ == "__main__":
    unittest.main()
