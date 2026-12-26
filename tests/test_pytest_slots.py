"""Exercise the same two OS locks from three independent processes."""
import subprocess
import sys
import time
from pathlib import Path


def test_busy_slots_time_out_and_killed_controller_frees_slot(tmp_path):
    script = """
import sys, pathlib
from run_tmp import acquire_slot
folder, name, timeout = pathlib.Path(sys.argv[1]), sys.argv[2], float(sys.argv[3])
(folder / ('ready' + name)).touch()
slot = acquire_slot(folder, timeout=timeout)
(folder / name).touch()
sys.stdin.readline()
"""
    children = []

    def start(name, timeout=15):
        child = subprocess.Popen([sys.executable, "-c", script, str(tmp_path), name, str(timeout)],
                                 stdin=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=Path(__file__).parent)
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
        blocked = start("blocked", timeout=0.5)
        try:
            _, error = blocked.communicate(timeout=10)
        finally:
            if blocked.poll() is None:
                blocked.kill()
        assert blocked.returncode == 1
        assert "TimeoutError: Timed out after 0.5 seconds waiting for a pytest slot" in error
        assert str(tmp_path) in error
        assert not (tmp_path / "blocked").exists()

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
            p.stderr.close()
