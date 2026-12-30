"""Late run completion must preserve finished history while SQLite saves overlap."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest


@pytest.mark.parametrize("ending", ["stopped", "exhausted"])
def test_late_result_preserves_parked_message_during_sqlite_save(tmp_path: Path, ending: str) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text("{}", encoding="utf-8")
    code = """
        import copy
        import json
        import sqlite3
        import threading
        import time
        from board import config, runs, store, waits
        from board.db import message_content

        with subprocess.Popen([sys.executable, "-I", "-c", "pass"]) as process:
            process.wait(timeout=10)
        tid = "T_PARKED"
        thread = dict(id=tid, engine="fixture-agent", driver="board", status="working",
                      run="running", runId="late", pid=process.pid, cwd=str(config.DATA),
                      hold=dict(by="user", why="keep queued work paused", stop=True))
        message = dict(id="original", thread=tid, text="work", state="running", at=store.now())
        store.state.update(threads={tid: thread}, messages=[message], permissions=[])
        store.flush()
        message.update(state="stopped", answer=store.CUT_OFF_ANSWER,
                       answeredAt="2026-01-01T00:00:00Z")
        if ending == "exhausted":
            message.update(state="failed", queueExhausted=True, sweepTries=3,
                           answer="the queued message couldn't start after 3 tries",
                           cost=0.0, startedAt="2026-01-01T00:00:00Z")
        for _ in range(2):
            waits.put(tid, thread, [{"pr": "example/project#1"}], "Continue after merge", "board")
        original = copy.deepcopy(message)
        log = config.LOGS / f"{tid}-late.jsonl"
        log.write_text(json.dumps(dict(type="result", result="Late report", total_cost_usd=1.25)) + "\\n",
                       encoding="utf-8")
        failures = []

        def persist():
            try:
                store.flush()
            except BaseException as exc:
                failures.append(exc)

        # Hold the real writer after it captures the stopped row, before its SQLite commit.
        generation = store._save_generation
        writer = threading.Thread(target=persist)
        with store._disk:
            writer.start()
            deadline = time.monotonic() + 10
            while store._save_generation == generation and time.monotonic() < deadline:
                time.sleep(0.01)
            assert store._save_generation > generation, "writer did not capture its snapshot"
            assert not store.is_committed_finished(message)
            store.background = True
            runs._read_run(tid, message, process.pid, log, runs.RunActivity(), runs.steer.ReplyWatch())
        # Like the server, helper threads started by the run only mark the state dirty: a synchronous save from one of
        # them would take a newer generation and make the held writer or the strict save below skip its snapshot.
        writer.join(timeout=10)
        assert not writer.is_alive(), "writer did not finish"
        assert not failures, failures
        with sqlite3.connect(config.DATA / "board.db") as connection:
            before = connection.execute("SELECT body_json FROM messages").fetchone()[0]
        assert message_content(json.loads(before)) == message_content(original)
        store.flush()  # Strict save: conflict isolation must not hide a history rewrite.
        with sqlite3.connect(config.DATA / "board.db") as connection:
            bodies = [row[0] for row in connection.execute("SELECT body_json FROM messages ORDER BY seq")]
        assert bodies[0] == before
        saved = [json.loads(body) for body in bodies]
        assert len(saved) == 2
        assert saved[1]["id"] != original["id"]
        assert saved[1]["supersedes"] == original["id"]
        assert saved[1]["cost"] == 1.25
        assert store.load()["threads"][tid]["waitFor"]["conds"] == [{"pr": "example/project#1"}]
        assert not store.save_fault_view()
    """
    script = f"import sys, subprocess; sys.path.insert(0, '.'); ending = {ending!r}\n" + textwrap.dedent(code)
    result = subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        env=dict(os.environ, BOARD_DATA=str(tmp_path), BOARD_SETTINGS=str(settings), BOARD_CANARY="0"),
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
