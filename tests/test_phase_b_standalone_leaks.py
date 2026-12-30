"""Phase B standalone leaks: oneshot.reply without a board, RunContext host checks, burn_rate on a zero span and the
cycle report's consistent database snapshot."""
import contextlib
import json
import os
import pathlib
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import threading

import pytest

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from board.engines import base
from board.engines import quota as engine_quota

REPORT = HERE / "scripts" / "cycle_time_report.py"


def test_oneshot_reply_reads_an_account_notice_with_no_board_runtime():
    code = (
        "import sys, json, importlib.abc\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "class Guard(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name.startswith('board.') and not name.startswith(('board.engines', 'board.runners')):\n"
        "            raise ImportError('blocked ' + name)\n"
        "sys.meta_path.insert(0, Guard())\n"
        "from board.engines import oneshot\n"
        "ev = {'type': 'message_end', 'message': {'role': 'assistant', 'stopReason': 'error',\n"
        "      'errorMessage': 'You have hit your usage limit. Try again at 11:30 PM.'}}\n"
        "final, info = oneshot.reply(json.dumps(ev))\n"
        "loaded = sorted(k for k in sys.modules if k.startswith('board.') and not k.startswith(('board.engines', 'board.runners')))\n"
        "print(json.dumps({'info': info, 'board': loaded}))\n")
    with tempfile.TemporaryDirectory() as data:
        r = subprocess.run([sys.executable, "-I", "-c", code, str(HERE)], capture_output=True, text=True, timeout=60,
                           cwd=data, env={"PATH": "", "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")})
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout)
    assert got["board"] == []
    assert got["info"].get("error") == "usage limit" and got["info"].get("usage_limit")


def test_cloud_adapter_is_not_on_the_standalone_list():
    ns = runpy.run_path(str(HERE / "tests" / "test_engines_standalone_imports.py"))
    assert "cloud" not in ns["STANDALONE_ENGINE_MODULES"]
    doc = (HERE / "docs" / "engines.md").read_text(encoding="utf-8")
    item = doc.split("1. **Take only what stands alone.**", 1)[1].split("2. **Cut the lazy", 1)[0]
    assert "`cloud`," not in item and "`cloudreceipts`" in item


class NotAHost:
    """Has no run folders or runners: not a RunHost."""


def context(host):
    return base.RunContext(tid="T1", thread={}, message={}, run_id="r1", text="hi", host=host)


def test_run_context_refuses_a_host_that_keeps_no_run_folders():
    ctx = context(NotAHost())
    with pytest.raises(TypeError):
        ctx.run_dir()
    with pytest.raises(TypeError):
        ctx.runner_args("steer_runner", pathlib.Path("run.json"))


def test_run_context_without_a_host_uses_the_board_host_and_a_run_host_is_used_as_given(tmp_path):
    assert context(None).run_dir() == pathlib.Path(base.BoardHost().run_dir("T1", "r1"))

    class Mine(base.BoardHost):
        def run_dir(self, tid, run_id):
            return str(tmp_path / tid / run_id)

        def python(self):
            return "py-mine"

    mine = context(Mine())
    assert mine.run_dir() == tmp_path / "T1" / "r1"
    assert mine.runner_args("steer_runner", tmp_path / "run.json")[0] == "py-mine"


def test_burn_rate_on_a_zero_or_negative_span_is_empty_not_a_crash():
    assert engine_quota.burn_rate(60, 50, 0, 95) == {}
    assert engine_quota.burn_rate(60, 50, -30, 95) == {}
    assert engine_quota.burn_rate(60, 50, 1800, 95) == {"pctPerHour": 20.0, "estMinutesToRed": 105.0}


def test_cycle_report_snapshot_step_uses_the_backup_api_not_a_file_copy():
    source = REPORT.read_text(encoding="utf-8")
    assert "copyfile" not in source and ".backup(" in source and "mode=ro" in source


def test_the_backup_snapshot_of_a_wal_database_under_writes_is_always_intact(tmp_path):
    db = tmp_path / "board.db"
    writer = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE t (n INTEGER)")
    stop = threading.Event()

    def churn():
        i = 0
        while not stop.is_set():
            writer.execute("INSERT INTO t VALUES (?)", (i,))
            i += 1

    thread = threading.Thread(target=churn)
    thread.start()
    try:
        for n in range(5):
            copy = tmp_path / f"copy{n}.db"
            with (contextlib.closing(sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)) as live,
                  contextlib.closing(sqlite3.connect(copy)) as out):
                live.backup(out)
            with contextlib.closing(sqlite3.connect(copy)) as check:
                assert check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        stop.set()
        thread.join()
        writer.close()


def test_cycle_report_runs_on_a_wal_snapshot_and_leaves_the_source_alone(tmp_path):
    from board.db import SqliteBoardStore
    data = tmp_path / "data"
    data.mkdir()
    SqliteBoardStore(data / "board.db").write_state({"threads": {}, "messages": [], "permissions": []})
    (data / "usage.jsonl").write_text("", encoding="utf-8")
    before = (data / "board.db").read_bytes()
    env = {k: v for k, v in os.environ.items() if k != "BOARD_DATA"}
    r = subprocess.run([sys.executable, "-I", str(REPORT), "--data", str(data)], env=env, capture_output=True,
                       text=True, timeout=90)
    assert r.returncode == 0, r.stderr
    json.loads(r.stdout)
    assert (data / "board.db").read_bytes() == before
