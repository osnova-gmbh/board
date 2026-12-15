"""Every test runs under a fixed policy, never the user's own policy.json: the strict preset, which is what the
board did before policies existed. A test that needs another policy sets board.policy.FORCED itself.

The same for the user's board-settings.json and authority.md: the suite reads the shipped *.example versions, so a
local setting (continuity on, another engine order) never changes a result, and the suite passes the same here as in CI.
A test that needs a setting sets config.SETTINGS_FILE or config.setting itself."""
import os
import pathlib
import tempfile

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


@pytest.fixture(autouse=True, scope="module")
def _own_board(request):
    mods = _BOARDS.get(str(request.path))
    if mods:
        for k in list(_board_modules()):
            if k not in mods:
                del sys.modules[k]
        sys.modules.update(mods)
    yield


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


@pytest.fixture(autouse=True)
def _never_ends_the_run():
    before = len(EXITS)
    yield
    if len(EXITS) > before:
        pytest.fail("tried to end the test process: " + "; ".join(EXITS[before:]), pytrace=False)


def pytest_sessionfinish(session, exitstatus):
    os._exit, os.kill, os.abort, signal.raise_signal = (_REAL[k] for k in ("os._exit", "os.kill", "os.abort",
                                                                           "signal.raise_signal"))
    subprocess.Popen.__init__ = _REAL["Popen.__init__"]
    if EXITS and session.exitstatus == 0:
        session.exitstatus = 1


def pytest_terminal_summary(terminalreporter):
    if EXITS:
        terminalreporter.write_line("tried to end the test process: " + "; ".join(EXITS), red=True)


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
