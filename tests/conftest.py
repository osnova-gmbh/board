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


# Nothing a test does may end the test process: a real os._exit would end the run early with whatever exit code it
# was given, before the summary, and a local run would look green. During the run os._exit fails instead, and the
# test it happened in (or, from a timer that fired later, the run as a whole) fails with it.
_REAL_EXIT = os._exit
EXITS: list[str] = []


def _no_exit(code=0):
    EXITS.append(f"os._exit({code}) in thread {threading.current_thread().name}")
    raise RuntimeError(f"a test tried to end the test process: os._exit({code})")


def pytest_sessionstart(session):
    os._exit = _no_exit


@pytest.fixture(autouse=True)
def _never_ends_the_run():
    before = len(EXITS)
    yield
    if len(EXITS) > before:
        pytest.fail("tried to end the test process: " + "; ".join(EXITS[before:]), pytrace=False)


def pytest_sessionfinish(session, exitstatus):
    os._exit = _REAL_EXIT
    if EXITS and session.exitstatus == 0:
        session.exitstatus = 1


def pytest_terminal_summary(terminalreporter):
    if EXITS:
        terminalreporter.write_line("tried to end the test process: " + "; ".join(EXITS), red=True)
