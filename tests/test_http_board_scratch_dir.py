"""The HTTP test fixture's scratch directory must outlast a file handle that Windows releases late."""
import sqlite3
import threading
import time

from http_board import scratch_dir


def test_scratch_dir_waits_for_a_database_handle_released_after_exit_and_then_removes_everything():
    with scratch_dir("board-scratch-test-") as path:
        db = path / "board.db"
        con = sqlite3.connect(db, check_same_thread=False)
        con.execute("CREATE TABLE t(x)")
        con.commit()
        # A real open database file, closed shortly after the directory is released: on Windows a plain
        # TemporaryDirectory cleanup fails here with WinError 32, and this one must wait for the close.
        threading.Timer(0.8, con.close).start()
    assert not path.exists()


def test_scratch_dir_gives_up_quietly_when_a_handle_is_never_released():
    started = time.monotonic()
    holder = None
    try:
        with scratch_dir("board-scratch-held-", wait_s=0.5) as path:
            holder = open(path / "held.bin", "wb")  # noqa: SIM115 - the handle must outlive the context
        assert time.monotonic() - started < 15
    finally:
        if holder:
            holder.close()
        import shutil
        shutil.rmtree(path, ignore_errors=True)
