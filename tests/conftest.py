"""Every test runs under a fixed policy, never the user's own policy.json: the strict preset, which is what the
board did before policies existed. A test that needs another policy sets board.policy.FORCED itself.

The same for the user's board-settings.json and authority.md: the suite reads the shipped *.example versions, so a
local setting (continuity on, another engine order) never changes a result, and the suite passes the same here as in CI.
A test that needs a setting sets config.SETTINGS_FILE or config.setting itself."""
import atexit
import os
import pathlib
import shutil
import tempfile

# Everything a test run puts in the temp folder goes into one folder of its own, removed when the run ends (passed,
# failed or interrupted): the module-level folders of the test files, every mkdtemp/TemporaryDirectory, and what a
# board or agent a test starts puts there (they inherit TMP/TEMP/TMPDIR). A run used to leave a board-* folder behind
# per test file, tens of thousands a day on a busy PC. pytest_sessionfinish checks that no test board still runs.
RUN_TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-testrun-"))
_OUTER_TMP = tempfile.gettempdir()
tempfile.tempdir = str(RUN_TMP)
for _k in ("TMPDIR", "TEMP", "TMP"):
    os.environ[_k] = str(RUN_TMP)


def _writable_again(func, path, _exc):
    """git marks its object files read-only, and Windows refuses to delete a read-only file: made writable, then removed."""
    try:
        os.chmod(path, 0o700)
        func(path)
    except OSError:
        pass


def what_is_left(limit: int = 15) -> list[str]:
    """What the run's temp folder still holds after removal failed: the first few files, to say who keeps them."""
    out = []
    for p in RUN_TMP.rglob("*"):
        out.append(str(p.relative_to(RUN_TMP)))
        if len(out) >= limit:
            break
    return out


def remove_run_tmp() -> bool:
    """The run's temp folder goes (a file a process still holds open on Windows may keep it): True when it's gone."""
    import gc
    gc.collect()                                # files a test left open (and nobody holds any more) close now
    for _try in range(5):
        shutil.rmtree(RUN_TMP, onerror=_writable_again)
        if not RUN_TMP.exists():
            return True
        import time
        time.sleep(0.5)
    return False


atexit.register(remove_run_tmp)                 # also when the run ends some other way than its summary

os.environ.setdefault("BOARD_POLICY", "strict")
_NONE = pathlib.Path(tempfile.mkdtemp(prefix="board-test-settings-"))   # empty: the files there don't exist
os.environ["BOARD_SETTINGS"] = str(_NONE / "board-settings.json")
os.environ["BOARD_AUTHORITY"] = str(_NONE / "authority.md")

import sys
import threading

import pytest

# Each test file loads a fresh board of its own at import time (it drops board.* from sys.modules first), and pytest
# imports every file before it runs any. So without this, a file's tests would run while sys.modules holds the board
# of the last file imported, and a call-time `from . import runs` inside the board finds that other board, not the
# one the file stubbed: test_self_update's restart then reached the real runs.restart_board, which ended the whole
# run with exit code 0 and no summary. The board each file imported is put back in sys.modules for its own tests.
_BOARDS: dict[str, dict] = {}


def _board_modules() -> dict:
    return {k: m for k, m in sys.modules.items() if k == "board" or k.startswith("board.")}


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(collector):
    report = yield
    if isinstance(collector, pytest.Module):
        _BOARDS[str(collector.path)] = _board_modules()
    return report


def _no_model(prompt, cwd):
    raise RuntimeError("the test run calls no model: the test stubs decider.ENGINE itself")


def _no_real_engine():
    """A finished run in a test starts the decision engine in a thread, and the real engine is a real Codex or Claude
    call: it costs money, and where the program exists it's still running when the test run ends, with the run's temp
    folder as its folder (on Windows that folder can't be removed). Where the program isn't there (CI) the call fails
    at once, and so does this stand-in. A test that needs an answer replaces ENGINE (or the others) itself. (So no
    test reaches the real engine choice through decider.ENGINE; run_engine and the run_engine_* functions are still
    called directly, with subprocess stubbed, as before.)"""
    dec = sys.modules.get("board.decider")
    if dec is None:
        return
    if dec.ENGINE is dec.run_engine:
        dec.ENGINE = _no_model
    if dec.ENGINE_FALLBACK is dec.run_engine_claude:
        dec.ENGINE_FALLBACK = _no_model
    for name, fn in list(dec.FALLBACKS.items()):
        if fn is getattr(dec, f"run_engine_{name}", None):
            dec.FALLBACKS[name] = _no_model


@pytest.fixture(autouse=True, scope="module")
def _own_board(request):
    mods = _BOARDS.get(str(request.path))
    if mods:
        for k in list(_board_modules()):
            if k not in mods:
                del sys.modules[k]
        sys.modules.update(mods)
    _no_real_engine()
    yield


# What one test file sets in the environment stays in that file. pi_gate.py (and policy_hook.read_args) put the board's
# thread, run and port into os.environ of the process they run in, and a later file's hook process inherited them:
# every full run sent a few hundred "T1, run r1" questions to the board on this PC (port 7820), which logged each one
# as a refusal of an agent's call.
@pytest.fixture(autouse=True, scope="module")
def _environment_stays_in_its_file():
    before = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(before)


# No test talks to the board that runs on this PC. A test that needs a board starts one of its own on a port of its own;
# one that reaches 7820 (the board's default port) would write into the live board's log and may change its state.
LIVE_PORT = 7820
LIVE_REFUSAL = "a test must never talk to the live board (port 7820): start a board of its own on a free port"


def _is_live(address) -> bool:
    return isinstance(address, tuple) and len(address) >= 2 and address[1] == LIVE_PORT         and str(address[0]) in ("127.0.0.1", "localhost", "::1")


def _guard_socket():
    import socket
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def connect(self, address):
        if _is_live(address):
            raise ConnectionRefusedError(LIVE_REFUSAL)
        return real_connect(self, address)

    def connect_ex(self, address):
        if _is_live(address):
            raise ConnectionRefusedError(LIVE_REFUSAL)
        return real_connect_ex(self, address)
    socket.socket.connect, socket.socket.connect_ex = connect, connect_ex
    _REAL["socket.connect"], _REAL["socket.connect_ex"] = real_connect, real_connect_ex


# Nothing a test does may end the test process: an os._exit, a signal to itself or a kill of its own process id would
# end the run early with whatever exit code it gets, before the summary, and a local run would look green. During the
# run each of these fails instead, and the test it happened in (or, from a timer that fired later, the run) fails.
# (Tests give threads this process's id as their run's pid: a real stop of that run would kill the test process.)
import signal
import subprocess

_REAL = {"os._exit": os._exit, "os.kill": os.kill, "os.abort": os.abort,
         "signal.raise_signal": signal.raise_signal, "Popen.__init__": subprocess.Popen.__init__}
EXITS: list[str] = []


def _refuse(what):
    EXITS.append(f"{what} in thread {threading.current_thread().name}")
    raise RuntimeError(f"a test tried to end the test process: {what}")


def _no_exit(code=0):
    _refuse(f"os._exit({code})")


def _kill(pid, sig):
    if pid == os.getpid() or (os.name != "nt" and pid <= 0):        # <= 0: this process's group, or every process
        _refuse(f"os.kill({pid}, {sig})")
    return _REAL["os.kill"](pid, sig)


def _no_abort():
    _refuse("os.abort()")


def _no_raise_signal(sig):
    _refuse(f"signal.raise_signal({sig})")


def _popen(self, args, *a, **kw):
    words = [str(x).lower() for x in ([args] if isinstance(args, (str, bytes)) else args)]
    words = [w for x in words for w in x.replace('"', " ").split()]
    if words and pathlib.Path(words[0]).stem in ("taskkill", "kill", "pkill") and str(os.getpid()) in words:
        _refuse("killing this process: " + " ".join(words))
    return _REAL["Popen.__init__"](self, args, *a, **kw)


def pytest_sessionstart(session):
    os._exit, os.kill, os.abort, signal.raise_signal = _no_exit, _kill, _no_abort, _no_raise_signal
    subprocess.Popen.__init__ = _popen
    _guard_socket()


@pytest.fixture(autouse=True)
def _never_ends_the_run():
    before = len(EXITS)
    yield
    if len(EXITS) > before:
        pytest.fail("tried to end the test process: " + "; ".join(EXITS[before:]), pytrace=False)


LEFT: list[str] = []


def _still_running_boards() -> list[str]:
    """Test boards of this run (board-test.json in their data folder, board/cleanup.py) whose process still runs."""
    import json
    out = []
    for f in RUN_TMP.rglob("board-test.json"):
        try:
            pid = int(json.loads(f.read_text(encoding="utf-8")).get("pid"))
        except (OSError, ValueError, TypeError):
            continue
        if pid != os.getpid() and _pid_alive(pid):
            out.append(f"pid {pid} ({f.parent.name})")
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
                else:
                    _REAL["os.kill"](pid, signal.SIGKILL)
            except OSError:
                pass
    return out


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True)
        return str(pid) in (r.stdout or "")
    try:
        if os.waitpid(pid, os.WNOHANG)[0] == pid:
            return False
    except ChildProcessError:
        pass
    try:
        _REAL["os.kill"](pid, 0)
        return True
    except OSError:
        return False


def pytest_sessionfinish(session, exitstatus):
    os._exit, os.kill, os.abort, signal.raise_signal = (_REAL[k] for k in ("os._exit", "os.kill", "os.abort",
                                                                           "signal.raise_signal"))
    subprocess.Popen.__init__ = _REAL["Popen.__init__"]
    import socket
    socket.socket.connect, socket.socket.connect_ex = _REAL["socket.connect"], _REAL["socket.connect_ex"]
    LEFT.extend(f"test board left running: {b}" for b in _still_running_boards())
    tempfile.tempdir = _OUTER_TMP
    if not remove_run_tmp():
        LEFT.append(f"the run's temp folder could not be removed: {RUN_TMP}; it still holds: " + ", ".join(what_is_left()))
    if (EXITS or LEFT) and session.exitstatus == 0:
        session.exitstatus = 1


def pytest_terminal_summary(terminalreporter):
    if EXITS:
        terminalreporter.write_line("tried to end the test process: " + "; ".join(EXITS), red=True)
    for line in LEFT:
        terminalreporter.write_line(line, red=True)


@pytest.fixture(autouse=True)
def _not_restarting():
    """A test that calls runs.restart_board (with its exit faked) leaves quiet.RESTARTING set: the next test's board
    would answer every permission question 503 "restarting". Each test starts with a board that isn't restarting."""
    def clear():
        # every test module has its own copy of the board modules (_own_board): each copy's flag is cleared
        for q in [sys.modules.get("board.quiet")] + [m.get("board.quiet") for m in _BOARDS.values()]:
            flag = getattr(q, "RESTARTING", None)      # a copy still being imported (by a test's thread) has none yet
            if flag is not None:
                flag.clear()
    clear()
    yield
    clear()
