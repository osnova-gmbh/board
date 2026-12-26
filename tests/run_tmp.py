import atexit
import os
import pathlib
import shutil
import tempfile
import errno
import time

SLOT_WAIT_SECONDS = 600


def acquire_slot(folder: pathlib.Path, *, timeout: float = SLOT_WAIT_SECONDS):
    """Keep one of two OS locks until exit. A killed controller frees its slot too."""
    folder.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for index in range(2):
            handle = (folder / f"pytest-{index}.lock").open("a+b")
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return handle
            except OSError as exc:
                handle.close()
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(0.25, remaining))
    raise TimeoutError(f"Timed out after {timeout:g} seconds waiting for a pytest slot in {folder}")


# Shared across worktrees and Board data directories. Workers and nested test
# runs inherit the controller's reservation, even if Windows job setup failed.
if os.name == "nt" and not os.environ.get("BOARD_PYTEST_CONTROLLER"):
    _slot = acquire_slot(pathlib.Path.home() / ".board" / "test-slots")
    os.environ["BOARD_PYTEST_CONTROLLER"] = str(os.getpid())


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

atexit.register(remove_run_tmp)
