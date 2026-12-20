"""Exercise the same two OS locks from three independent processes."""
import subprocess
import sys
import time
from pathlib import Path


def test_third_suite_waits_and_killed_controller_frees_slot(tmp_path):
    script = """
import sys, pathlib
from run_tmp import acquire_slot
folder, name = pathlib.Path(sys.argv[1]), sys.argv[2]
(folder / ('ready' + name)).touch()
slot = acquire_slot(folder)
(folder / name).touch()
sys.stdin.readline()
"""
    children = []

    def start(name):
        child = subprocess.Popen([sys.executable, "-c", script, str(tmp_path), name],
                                 stdin=subprocess.PIPE, cwd=Path(__file__).parent)
        children.append(child)
        return child

    def wait_for(name):
        deadline = time.monotonic() + 15
        while not (tmp_path / name).exists():
            assert time.monotonic() < deadline and all(p.poll() is None for p in children if p.stdin and not p.stdin.closed)
            time.sleep(0.03)

    try:
        first = start("first")
        start("second")
        wait_for("first")
        wait_for("second")
        start("third")
        wait_for("readythird")
        time.sleep(0.5)
        assert not (tmp_path / "third").exists()
        first.kill()
        first.wait(timeout=5)
        first.stdin.close()
        wait_for("third")
    finally:
        for p in children:
            p.stdin.close()
            p.wait(timeout=10)
