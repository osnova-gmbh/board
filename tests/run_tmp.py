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

atexit.register(remove_run_tmp)
