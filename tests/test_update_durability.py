"""Exercise the local update stop protocol against an independent SQLite writer."""
import os
import pathlib
import subprocess
import sys
import textwrap

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _command(code):
    return [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(ROOT)!r})\n" + textwrap.dedent(code)]


@pytest.mark.parametrize("mode", ["healthy", "conflict", "degraded", "expired"])
def test_stop_requires_a_fresh_durable_commit(tmp_path, mode):
    env = dict(os.environ, BOARD_DATA=str(tmp_path), BOARD_CANARY="0", SAVE_CASE=mode)
    server = _command("""
        import os
        from board import config, quiet, selfupdate, store
        store.state.update(
            threads={"T1": {"id": "T1", "run": "idle", "title": "before"}},
            messages=[{"id": "m", "thread": "T1", "state": "answered", "answer": "original",
                       "answeredAt": "2026-01-01T00:00:00Z"}], permissions=[],
        )
        store.flush()
        store.state["threads"]["T1"]["title"] = "pending"
        if os.environ["SAVE_CASE"] in ("conflict", "degraded"):
            store.state["messages"][0]["answer"] = "illegal edit"
        if os.environ["SAVE_CASE"] == "degraded":
            store.flush(isolate_conflicts=True)
            assert store.has_save_problem()
            assert selfupdate.tick(force=True) == "held"
            assert selfupdate.restart_now("a", "b") == "held"
        (config.DATA / "instance").write_text(f"{os.getpid()} {selfupdate._INSTANCE}")
        quiet.STARTED.set()
        import threading
        threading.Thread(target=selfupdate._watch_stop, daemon=True).start()
        import time
        for _ in range(600):
            if (config.DATA / "done").exists():
                break
            time.sleep(.1)
    """)
    client = _command("""
        import os, time
        from board import config, selfupdate
        from board.db import SqliteBoardStore
        instance = config.DATA / "instance"
        for _ in range(150):
            if instance.exists() and instance.stat().st_size:
                break
            time.sleep(.1)
        pid, token = instance.read_text().split()
        healthy = os.environ["SAVE_CASE"] == "healthy"
        if os.environ["SAVE_CASE"] == "expired":
            request = selfupdate._stop_path(int(pid), token)
            request.parent.mkdir(parents=True, exist_ok=True)
            request.write_text("a" * 32 + " " + str(time.monotonic() - 1))
            for _ in range(50):
                if not request.exists():
                    break
                time.sleep(.1)
            assert not request.exists()
            assert not request.with_suffix("." + "a" * 32 + ".ack").exists()
            sys.exit(0)
        try:
            selfupdate.request_stop(int(pid), token)
        except ValueError as exc:
            assert not healthy and "acknowledge" in str(exc), exc
        else:
            assert healthy
        state = SqliteBoardStore(config.DATA / "board.db").read_state()
        assert state["messages"][0]["answer"] == "original"
        if healthy:
            assert state["threads"]["T1"]["title"] == "pending"
    """)
    with subprocess.Popen(server, env=env) as proc:
        try:
            subprocess.run(client, env=dict(env, BOARD_CANARY="1"), check=True, timeout=50)
            if mode == "healthy":
                assert proc.wait(timeout=5) == 0
            else:
                assert proc.poll() is None
        finally:
            if proc.poll() is None:
                (tmp_path / "done").touch()
                proc.wait(timeout=10)
