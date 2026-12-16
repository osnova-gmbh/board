"""Late reviews and finite decision recovery on a real, isolated Board."""
import os
import pathlib
import sys
import tempfile
import time

import pytest

_directory = tempfile.TemporaryDirectory(prefix="board-review-return-")
TMP = pathlib.Path(_directory.name)
os.environ["BOARD_DATA"] = str(TMP)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]

from board import config, decisions, limits, reviews, runs, store

assert config.DATA == TMP


@pytest.fixture
def parent():
    t = {"id": "T1", "driver": "board", "status": "working", "waitingReview": "R1",
         "run": "idle", "cwd": str(TMP), "title": "test"}
    msg = {"id": "review", "thread": "T1", "state": "answered", "review": "quality",
           "reviewThread": "R1", "reviewRevision": 0, "by_orch": True, "at": store.now(),
           "answer": "VERDICT: ok", "text": "review"}
    store.state.clear()
    store.state.update(threads={"T1": t, "R1": {"kind": "review", "reviewOf": "T1"}},
                       messages=[msg], permissions=[])
    store.DECISIONS_LOG.unlink(missing_ok=True)
    return t, msg


@pytest.mark.parametrize("change", ["question", "wait", "stop", "done", "message"])
@pytest.mark.parametrize("must", ["nothing", "fix the spelling"])
def test_late_review_preserves_parent(parent, change, must):
    t, msg = parent
    if change == "question":
        t.update(needs="Which branch?", status="need", lastDecision={"kind": "ask-user", "at": store.now()})
    elif change == "wait":
        t.update(waitFor={"conditions": [{"thread": "T2"}]}, status="need")
    elif change == "stop":
        runs.stop_run("T1")
    elif change == "done":
        t.update(status="done", complete=True)
    else:
        store.state["messages"].append(dict(id="new", thread="T1", at=msg["at"], state="answered"))
    expected = dict(t)
    expected.pop("waitingReview")
    size = len(store.state["messages"])
    reviews.deliver_review("T1", "R1", "quality", {"verdict": "ok", "must_fix": must}, "report", False)
    assert t == expected
    assert len(store.state["messages"]) == size
    assert "report" in msg["answer"]


def test_recovery_selects_only_rested_review_and_bounds_unavailable_retries(parent):
    t, msg = parent
    t.pop("waitingReview")
    with store.lock:
        limits.rest("T1", t, msg, time.time(), "engine", "unavailable", event=False)
        assert not decisions.waiting_threads(["T1"])
        assert not decisions.waiting_threads(["T1"], review_msg_id="other")
        assert decisions.waiting_threads(["T1"], review_msg_id="review") == [("T1", msg)]
    msg["answer"] = ""
    for _ in range(limits.BRAKE_RESTS_MAX):
        assert limits.resume_due("9999") == []
    assert "limit" not in t
    assert t["handoff"]["msg"] == "review"
    assert not limits.due("9999")


def test_rests_survive_journal_eviction_and_reset_by_identity(parent):
    t, msg = parent
    t.pop("waitingReview")
    user = dict(thread="T1", id="u1", state="answered", at=store.now())
    store.state["messages"].insert(0, user)
    with store.lock:
        for kind in ("brake", "engine", "stuck"):
            limits.rest("T1", t, msg, time.time(), kind, "try later", event=False)
        for _ in range(store.INDEX_KEEP):
            store.log_decision({"thread": "T1", "decision": "audit"})
        for kind in ("brake", "engine", "stuck"):
            assert limits.rests_in_a_row("T1", kind) == 1
        assert limits.engine_rest_secs("T1") == limits.ENGINE_REST_SECS[1]
        store.log_decision({"thread": "T1", "decision": "continue"})
        assert limits.rests_in_a_row("T1", "engine") == limits.rests_in_a_row("T1", "stuck") == 0
        assert limits.rests_in_a_row("T1", "brake") == 1
        store.state["messages"].append(dict(user, id="u2", at=t["brakeRests"]["at"]))
        assert limits.rests_in_a_row("T1", "brake") == 0


def test_stopped_review_timer_cannot_restart_a_decision(parent):
    t, msg = parent
    t.pop("waitingReview")
    with store.lock:
        limits.rest("T1", t, msg, time.time(), "engine", "unavailable", event=False)
    runs.stop_run("T1")
    assert not limits.resume_due("9999")
    assert "limit" not in t
    assert "handoff" not in t
