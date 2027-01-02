"""Every test runs under a fixed policy, never the user's own policy.json: the strict preset, which is what the
board did before policies existed. A test that needs another policy sets board.policy.FORCED itself.

The same for the user's board-settings.json and authority.md: the suite reads the shipped *.example versions, so a
local setting (continuity on, another engine order) never changes a result, and the suite passes the same here as in CI.
A test that needs a setting sets config.SETTINGS_FILE or config.setting itself."""
import os
import pathlib
import subprocess
import tempfile

# The checkout's .env belongs to the board that runs from that folder (its port, data, page-from-disk): the suite never
# reads it, as with policy.json and board-settings.json above. Set before anything imports board.config.
os.environ["BOARD_DOTENV"] = "0"

# Windows: a process without a console (started detached, from an agent's shell, from a test) gives every console
# program it starts a window of its own (19 Dec: dozens popped up on the owner's desktop during test runs). A hidden
# console (CREATE_NO_WINDOW) is shared by the child's own children, so nothing shows. A call that chose flags keeps them.
if os.name == "nt" and not getattr(subprocess.Popen, "_board_no_window", False):
    _popen_init = subprocess.Popen.__init__

    def _quiet_init(self, *args, **kw):
        if len(args) < 13 and not kw.get("creationflags"):   # creationflags is Popen's 13th positional argument
            kw["creationflags"] = 0x08000000                # CREATE_NO_WINDOW
        _popen_init(self, *args, **kw)
    subprocess.Popen.__init__ = _quiet_init  # type: ignore[method-assign]
    subprocess.Popen._board_no_window = True  # type: ignore[attr-defined]

# Windows: the test run and everything it starts (xdist workers, test boards, runners, helpers) sit in one job that
# Windows closes when the run's process ends, however it ends: a run that is killed or whose shell went away leaves
# nothing behind (19 Dec: Board servers and a 6-worker suite outlived their launchers by hours). Made once, by the
# outermost pytest; its children inherit the job (BOARD_TEST_JOB tells nested runs it exists).
_TEST_JOB = None
if os.name == "nt" and not os.environ.get("BOARD_TEST_JOB"):
    import ctypes
    from ctypes import wintypes

    class _Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _Extended(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _Basic), ("IoInfo", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.GetCurrentProcess.restype = wintypes.HANDLE
    _k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _job = _k32.CreateJobObjectW(None, None)
    _info = _Extended()
    _info.BasicLimitInformation.LimitFlags = 0x2000          # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if _job and _k32.SetInformationJobObject(_job, 9, ctypes.byref(_info), ctypes.sizeof(_info)) \
            and _k32.AssignProcessToJobObject(_job, _k32.GetCurrentProcess()):
        _TEST_JOB = _job                                      # kept open for the life of the run, never closed here
        os.environ["BOARD_TEST_JOB"] = "1"

# First, before any mkdtemp below and before pytest imports the test files (each makes a module-level folder): every
# temp folder of the run goes into the one folder run_tmp makes and removes when the run ends, however it was started.
try:
    import run_tmp  # noqa: F401 (the import is the point)
except ImportError:         # a scratch suite that copies only this conftest (test_git_env_isolation, test_suite_runs_to_its_summary)
    pass

# Git hooks (pre-push, pre-commit) export variables that point git at the repository being pushed. A test that runs
# `git init` or `git config user.name test` in a temporary folder then writes into that real repository instead: the
# shared .git/config got core.bare=true, core.worktree=<a worktree> and user.name=test that way (Dec 2026). Every
# test's git works on the folder it names, however pytest was started.
for _k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
           "GIT_COMMON_DIR", "GIT_NAMESPACE", "GIT_PREFIX", "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM"):
    os.environ.pop(_k, None)

os.environ.setdefault("BOARD_POLICY", "strict")
# the suite's many cloud runs start their sessions 0.25 s apart, not the live board's one by one (cloud_runner.LAUNCH_GAP)
os.environ.setdefault("BOARD_CLOUD_LAUNCH_GAP", "0.25")
# tests of other things see the relaunch unpaced: no 20 s between rounds (the pacing test sets app.RELAUNCH_*)
os.environ.setdefault("BOARD_RELAUNCH_GAP_S", "0")
os.environ.setdefault("BOARD_RELAUNCH_PER_ROUND", "1000")   # (and every cut-off thread in one round)
_SETTINGS_TEMP = tempfile.TemporaryDirectory(prefix="board-test-settings-")
_NONE = pathlib.Path(_SETTINGS_TEMP.name)   # empty: the files there don't exist
_SYSTEM_TEMP = pathlib.Path(tempfile.gettempdir()).resolve()
os.environ["BOARD_SETTINGS"] = str(_NONE / "board-settings.json")
os.environ["BOARD_AUTHORITY"] = str(_NONE / "authority.md")
# A board started without BOARD_DATA uses the per-user AppData folder (board/appdata.py): in the tests, a throwaway one,
# never the live board's ~/.board or %APPDATA%\board.
os.environ["BOARD_APPDATA"] = str(_NONE / "appdata")

import sys
import threading
from typing import Any

import pytest

# Each test file loads a fresh board of its own at import time (it drops board.* from sys.modules first), and pytest
# imports every file before it runs any. So without this, a file's tests would run while sys.modules holds the board
# of the last file imported, and a call-time `from . import runs` inside the board finds that other board, not the
# one the file stubbed: test_self_update's restart then reached the real runs.restart_board, which ended the whole
# run with exit code 0 and no summary. The board each file imported is put back in sys.modules for its own tests.
_BOARDS: dict[str, dict] = {}
# The same holds for the environment: many files set BOARD_DATA, BOARD_SETTINGS and more at import, and with
# --dist loadfile a worker imports all its files before it runs any. One file's BOARD_SETTINGS then reached every file
# imported after it in that worker: test_cloud_reviews_t625's settings ({"default_where": "cloud"}, no "agents") made
# test_orch_intake's orchestrator a Codex run, and 36 of its tests failed whenever xdist put the two files on one
# worker (Windows nightly, 22 Dec 2026). Each file is imported from the environment this conftest set, and its tests
# run in the environment its own import left; the next file never sees it.
_BASE_ENV: dict[str, str] = {}
_ENVS: dict[str, dict[str, str]] = {}


_PYTEST_OWN = "PYTEST_CURRENT_TEST"    # pytest sets and removes it around each test itself


def _set_environment(env: dict[str, str]) -> None:
    for key in [k for k in os.environ if k not in env and k != _PYTEST_OWN]:
        os.environ.pop(key, None)
    for key, value in env.items():
        if key != _PYTEST_OWN and os.environ.get(key) != value:
            os.environ[key] = value


def _board_modules() -> dict:
    return {k: m for k, m in sys.modules.items() if k == "board" or k.startswith("board.")}


def _set_board_modules(mods: dict) -> None:
    for k in list(_board_modules()):
        if k not in mods:
            del sys.modules[k]
    sys.modules.update(mods)


def _import_board(path: Any) -> dict | None:
    """The board modules already imported for this file or an already-imported test file it imports."""
    key = _file_key(path)
    if key in _BOARDS:
        return _BOARDS[key]
    for dep in _imported_test_files(path, _test_files_loaded()):
        if dep in _BOARDS:
            return _BOARDS[dep]
    return None


_SLOW_FILE_RANK = {
    name: idx for idx, name in enumerate((
        "test_followups_http.py",
        "test_policy_hook.py",
        "test_restart_keeps_timers.py",
        "test_status_and_routing.py",
        "test_decision_engine.py",
        "test_reattach_offset.py",
        "test_selfupdate_canary_wave4a.py",
        "test_idle_working_rows.py",
        "test_screen_card_fits.py",
        "test_continuity_runner_process.py",
        "test_review_gate.py",
        "test_queue_delivery.py",
        "test_codex_gate.py",
        "test_live_saves_coalesce.py",
        "test_review_conversation.py",
        "test_signals_telemetry_review_wave5b.py",
    ))
}


def pytest_collection_modifyitems(items):
    # Preserve intra-file order (Timsort is stable) while scheduling heavy files first.
    fallback = len(_SLOW_FILE_RANK)
    items.sort(key=lambda item: _SLOW_FILE_RANK.get(item.path.name, fallback))


def _file_key(path: Any) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _test_files_loaded() -> dict[str, str]:
    """module name -> file key of every test file (tests/test_*.py) already imported."""
    out = {}
    for name, mod in list(sys.modules.items()):
        file = getattr(mod, "__file__", None)
        if file and os.path.basename(file).startswith("test_") and file.endswith(".py"):
            out[name] = _file_key(file)
    return out


def _imported_test_files(path: Any, loaded: dict[str, str]) -> list[str]:
    """The already imported test files that this file imports at its top (`import test_x`, `from test_x import y`)."""
    import ast
    try:
        tree = ast.parse(pathlib.Path(str(path)).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return []
    names = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.append(node.module)
    return [loaded[n] for n in names if n in loaded and loaded[n] in _ENVS]


def _import_environment(path: Any) -> dict[str, str]:
    """The environment a test file is imported in: this conftest's, plus what the import of each already imported test
    file it imports set (Python does not run that file again, so its BOARD_DATA would be missing), or, for a file that
    an earlier file imported first, the environment of that import."""
    key = _file_key(path)
    if key in _ENVS:
        return dict(_ENVS[key])
    env = dict(_BASE_ENV)
    for dep in _imported_test_files(path, _test_files_loaded()):
        dep_env = _ENVS[dep]
        for k in [k for k in env if k not in dep_env]:
            env.pop(k, None)
        env.update({k: v for k, v in dep_env.items() if _BASE_ENV.get(k) != v})
    return env


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(collector):
    module = isinstance(collector, pytest.Module)
    if module:
        if not _BASE_ENV:
            _BASE_ENV.update(os.environ)
        _set_environment(_import_environment(collector.path))
        prior_board = _import_board(collector.path)
        if prior_board:
            _set_board_modules(prior_board)
        before = set(_test_files_loaded().values())
    report = yield
    if module:
        key = _file_key(collector.path)
        boards = _board_modules()
        _BOARDS[key] = boards
        env = dict(os.environ)
        _ENVS[key] = env
        for other in set(_test_files_loaded().values()) - before:     # test files this one imported first
            _ENVS.setdefault(other, env)
            _BOARDS.setdefault(other, boards)
        _set_environment(_BASE_ENV)
    return report


@pytest.fixture(autouse=True)
def _restore_gate_environment():
    # In-process calls to pi_gate and policy_hook set BOARD_* for the permission bridge, and tests set GH_REPO, proxies,
    # PATH and more. A leaked test port can make ordinary command arguments look like board access. The whole
    # environment is put back after each test, not a list of keys.
    before = dict(os.environ)
    try:
        yield
    finally:
        if dict(os.environ) != before:
            for key in [k for k in os.environ if k not in before]:
                os.environ.pop(key, None)
            for key, value in before.items():
                if os.environ.get(key) != value:
                    os.environ[key] = value
        for leaked in (_NONE / "board-settings.json", _NONE / "authority.md"):
            if leaked.exists():
                leaked.unlink(missing_ok=True)


@pytest.fixture(autouse=True, scope="module")
def _own_board(request):
    mods = _BOARDS.get(_file_key(request.path))
    if mods:
        _set_board_modules(mods)
    env = _ENVS.get(_file_key(request.path))
    if env is not None:
        _set_environment(env)
    try:
        yield
    finally:
        if env is not None:
            _set_environment(_BASE_ENV)


@pytest.fixture(autouse=True)
def _own_snapshot(request):
    # Legacy scenario suites reset their in-memory dictionaries and reuse IDs
    # such as m0 in each test. Clear their previous real snapshot between cases:
    # an earlier test's finished history must not become the next case's input.
    # Use the real store's supported clear operation, not a bypass of its guard.
    # Use the suite's actual store reference: some suites import other test
    # helpers while collecting, which can replace the sys.modules snapshot.
    store = getattr(request.module, "store", None)
    if callable(getattr(store, "board_store", None)):
        config = store.config
        path = config.STATE_FILE.with_name("board.db")
        if path.exists():
            assert path.resolve().is_relative_to(_SYSTEM_TEMP), "test data must be temporary"
            # Retire any snapshot captured by the previous case before waiting
            # for the same disk mutex used by the real asynchronous writer.
            with store.lock:
                store._save_generation += 1
                store._dirty.clear()
            with store._disk:
                store.board_store().write_state({"threads": {}, "messages": [], "permissions": []})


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
    _SETTINGS_TEMP.cleanup()
    os._exit, os.kill, os.abort, signal.raise_signal = (_REAL[k] for k in ("os._exit", "os.kill", "os.abort",
                                                                           "signal.raise_signal"))
    subprocess.Popen.__init__ = _REAL["Popen.__init__"]
    if EXITS and session.exitstatus == 0:
        session.exitstatus = 1


def pytest_terminal_summary(terminalreporter):
    if EXITS:
        terminalreporter.write_line("tried to end the test process: " + "; ".join(EXITS), red=True)


# Include existing platform-specific reasons from tests that exercise Windows APIs.
_PLATFORM_REASONS = ("windows only", "linux only", "posix only", "macos only", "[optional]",
                     "windows access lists", "windows file sharing", "uses posix file locks",
                     "needs a posix shell", "the process lookup is for windows and linux",
                     "the mark is in the environment on linux", "the connection's process is found in /proc on linux")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    if (os.environ.get("BOARD_STRICT_SKIPS") == "1" and report.skipped
            and not hasattr(report, "wasxfail")):
        reason = report.longrepr[2] if isinstance(report.longrepr, tuple) else str(report.longrepr)
        if not any(tag in reason.casefold() for tag in _PLATFORM_REASONS):
            report.outcome = "failed"
            report.longrepr = (f"{item.nodeid} skipped under BOARD_STRICT_SKIPS=1 ({reason}). "
                               "Install missing requirements or explicitly mark a platform-only or [optional] skip.")
    return report
