"""A queued message the sweep failed for exhausted retries is final: no run starts for it, nothing rewrites it, and
board.db (a real SQLite file) takes every later save. A message that only waits for a busy local slot is not failed.
Run: uv run pytest -q -n 1 tests/test_queue_exhausted_message_final.py"""
import os
import pathlib
import sys
import tempfile
import time

import pytest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-queue-final-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, runs, store
from board.db import SqliteBoardStore
assert config.DATA == TMP


class Proc:
    pid = 0


@pytest.fixture
def board(monkeypatch):
    saved = (store.state["threads"], store.state["messages"])
    store.state["threads"], store.state["messages"] = {}, []
    store.procs.clear()
    runs._reserved.clear()
    monkeypatch.setattr(store, "save_and_push", lambda *a, **k: None)
    monkeypatch.setattr(runs, "SWEEP_AFTER", 0)
    monkeypatch.setattr(runs.time, "sleep", lambda *_: None, raising=False)
    yield
    store.procs.clear()
    runs._reserved.clear()
    store.state["threads"], store.state["messages"] = saved


def fill_slots():
    for i in range(runs.local_cap()):
        store.state["threads"][f"B{i}"] = {"id": f"B{i}", "engine": "claude", "run": "running", "status": "working",
                                           "cwd": str(TMP)}
        store.procs[f"B{i}"] = Proc()


def add_thread():
    old = "2020-01-01T00:00:00Z"
    store.state["threads"]["T105"] = {"id": "T105", "title": "t", "engine": "claude", "run": "idle", "status": "working",
                                      "cwd": str(TMP), "driver": "board", "updated": old}
    msg = {"id": "590d3aac83", "thread": "T105", "text": "decide", "state": "queued", "at": old}
    store.state["messages"].append(msg)
    return msg


def snapshot():
    return {"threads": {k: dict(v) for k, v in store.state["threads"].items()},
            "messages": [dict(m) for m in store.state["messages"]], "permissions": []}


def test_a_message_waiting_for_a_busy_slot_is_not_failed_by_retry_exhaustion(board):
    fill_slots()
    msg = add_thread()
    for _ in range(6):
        store.state["threads"]["T105"]["updated"] = "2020-01-01T00:00:00Z"
        store.state["threads"]["T105"].pop("slotWait", None)        # the wait is lost between sweeps
        runs.sweep_queue()
    assert msg["state"] == "queued" and not msg.get("queueExhausted")


def test_a_message_failed_by_retry_exhaustion_is_never_started_or_rewritten(board, monkeypatch):
    msg = add_thread()
    msg.update(state="failed", queueExhausted=True, sweepTries=3, answeredAt=store.now(),
               answer="the queued message couldn't start after 3 tries: the board did not start a run for it")
    db = SqliteBoardStore(TMP / "board.db")
    db.write_state(snapshot())                                    # the failed message is finished in board.db

    def no_spawn(*a, **k):
        raise AssertionError("a run was started for a failed message")
    monkeypatch.setattr(runs, "spawn", no_spawn)
    runs.start_run("T105", msg)                                   # a stale launch (slots free again) reaches it
    store.state["threads"]["T105"]["slotWait"] = {"since": "a", "msg": msg["id"]}
    assert runs.waits_for_slot("T105", msg)                       # never put back to queued
    runs.free_slots()
    assert "T105" not in store.procs
    assert msg["state"] == "failed" and "startedAt" not in msg and "runCost" not in msg
    db.write_state(snapshot())                                    # no FinishedMessageConflict
    saved = next(m for m in db.read_state()["messages"] if m["id"] == msg["id"])
    assert saved["state"] == "failed" and saved["answer"].startswith("the queued message couldn't start")
