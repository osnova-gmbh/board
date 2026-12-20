"""Run only on an isolated Windows Actions runner. Exercise production startup, HTTP and pytest."""
import os
import shutil
import socket
import subprocess
import sys
import sysconfig
import time
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import sync_playwright

ROOT = Path.cwd()
WORKTREE = ROOT / ".worktrees" / "live trial"


def wait_until(predicate, label):
    deadline = time.monotonic() + 60
    while not predicate():
        if time.monotonic() > deadline:
            raise TimeoutError(label)
        time.sleep(0.2)


def listening(port):
    with socket.socket() as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def finish(proc):
    if proc.poll() is None:
        proc.terminate()
    proc.wait(timeout=10)


def servers(folder, stack):
    def start(name, orphan=False):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        home = ROOT if name == "owner" else WORKTREE
        data = folder / name
        data.mkdir()
        (data / "settings.json").write_text('{"ci_watch":false,"settle_routine":false}')
        # Direct interpreter so the reported PID owns the listening socket,
        # without an intervening venv redirector process.
        env = dict(os.environ, BOARD_PORT=str(port), BOARD_DATA=str(data), BOARD_SELF_UPDATE="0",
                   BOARD_NO_BROWSER="1", BOARD_SETTINGS=str(data / "settings.json"),
                   BOARD_CLEANUP="1" if name == "owner" else "0", PYTHONPATH=sysconfig.get_path("purelib"))
        cmd = [sys._base_executable, str(home / "server.py")]
        if orphan:
            launcher = ("import subprocess,sys; p=subprocess.Popen(sys.argv[1:], stdout=sys.stderr); "
                        "print(p.pid, flush=True)")
            # Keep the exited launcher's process handle open throughout the trial.
            # Otherwise Windows can reuse its PID before the owner's startup scan.
            parent = stack.enter_context(subprocess.Popen(
                [sys._base_executable, "-c", launcher, *cmd], cwd=home, env=env, stdout=subprocess.PIPE))
            stdout, _ = parent.communicate(timeout=15)
            if parent.returncode:
                raise RuntimeError(f"launcher exited with {parent.returncode}")
            pid = int(stdout)
            # Only for failure cleanup on the disposable runner. Pin the handle
            # while the original PID is known, never look it up again by number.
            import _winapi
            handle = _winapi.OpenProcess(0x00100001, False, pid)
            stack.callback(_winapi.CloseHandle, handle)

            def cleanup():
                if _winapi.WaitForSingleObject(handle, 0) == 258:
                    _winapi.TerminateProcess(handle, 1)
                    _winapi.WaitForSingleObject(handle, 5000)

            stack.callback(cleanup)
        else:
            proc = subprocess.Popen(cmd, cwd=home, env=env)
            stack.callback(finish, proc)
            pid = proc.pid
        wait_until(lambda: listening(port), f"{name} did not bind")
        print(f"{name} PID {pid} listening on {port}", flush=True)
        return pid, port

    orphan, stray_port = start("orphan", orphan=True)
    _, kept_port = start("supervised")
    _, owner_port = start("owner")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page(base_url=f"http://127.0.0.1:{owner_port}")
        page.goto("/login", wait_until="domcontentloaded")

        def listed():
            response = page.request.get("/api/update")
            if not response.ok:
                raise RuntimeError(response.status)
            return response.json()["strayServers"]

        try:
            wait_until(lambda: listed() == [orphan], "startup did not isolate the orphan")
        except TimeoutError:
            print(f"Expected {orphan}, listed {listed()}", flush=True)
            subprocess.run(["powershell", "-NoProfile", "-Command",
                            f"Get-CimInstance Win32_Process -Filter 'ProcessId={orphan}' | "
                            "Format-List Name,ProcessId,ParentProcessId,CreationDate,CommandLine"])
            raise
        print("Startup listed only the orphan", flush=True)
        result = page.evaluate("""async () => {
            const r = await fetch('/api/stray-servers/stop', {method:'POST',
                headers:{'Content-Type':'application/json'}, body:'{}'});
            return [r.status, await r.json()];
        }""")
        if result != [200, {"strayServers": []}] or listed():
            raise RuntimeError(result)
        wait_until(lambda: not listening(stray_port), "orphan still listening")
        if not listening(kept_port) or not listening(owner_port):
            raise RuntimeError("a supervised server was stopped")
        print("Orphan port closed and both other servers stayed live", flush=True)
        browser.close()


def suites(folder, stack):
    jobs = []
    for i in range(3):
        suite = folder / f"suite{i}"
        suite.mkdir()
        for filename in ("conftest.py", "run_tmp.py"):
            shutil.copyfile(ROOT / "tests" / filename, suite / filename)
        (suite / "test_hold.py").write_text("""
from pathlib import Path
import time

def test_hold():
    Path("entered").touch()
    deadline = time.monotonic() + 90
    while not Path("release").exists():
        assert time.monotonic() < deadline
        time.sleep(0.1)
""")
        # Mark arrival immediately before the real conftest imports run_tmp.
        (suite / "probe.py").write_text("""
import pathlib
def pytest_load_initial_conftests():
    pathlib.Path("ready").touch()
""")
        job = subprocess.Popen([sys.executable, "-m", "pytest", "-p", "probe", "-q"], cwd=suite)
        jobs.append(job)
        stack.callback(finish, job)
        wait_until((suite / ("entered" if i < 2 else "ready")).exists, f"suite {i} failed to start")
    time.sleep(3)
    third = folder / "suite2" / "entered"
    if third.exists() or any(job.poll() is not None for job in jobs):
        raise RuntimeError("expected two active controllers and one waiting")
    print("Two pytest suites entered and the third waited", flush=True)
    (folder / "suite0" / "release").touch()
    wait_until(third.exists, "third suite did not acquire the released slot")
    for i in (1, 2):
        (folder / f"suite{i}" / "release").touch()
    if any(job.wait(timeout=30) != 0 for job in jobs):
        raise RuntimeError("pytest suite failed")
    print("Third suite entered after release and all three passed", flush=True)


if __name__ == "__main__":
    if sys.platform != "win32" or os.getenv("GITHUB_ACTIONS") != "true":
        raise SystemExit("Requires a Windows GitHub Actions runner")
    for trial in (servers, suites):
        with TemporaryDirectory(dir=ROOT) as temp, ExitStack() as stack:
            trial(Path(temp), stack)
