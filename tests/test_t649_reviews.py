"""Late reviews and finite decision recovery on a real, isolated Board."""
import os
import copy
import pathlib
import sys
import tempfile
import threading
import time

import pytest

_directory = tempfile.TemporaryDirectory(prefix="board-review-return-")
TMP = pathlib.Path(_directory.name)
os.environ["BOARD_DATA"] = str(TMP)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]

from board import config, decisions, limits, reviews, runs, status, store, threads

assert config.DATA == TMP


@pytest.fixture
def parent():
    t = {"id": "T1", "driver": "board", "status": "working", "waitingReview": "R1",
         "run": "idle", "cwd": str(TMP), "title": "test"}
    msg = {"id": "review", "thread": "T1", "state": "answered", "review": "quality",
           "reviewThread": "R1", "reviewRevision": 0, "by_orch": True, "principal": "orchestrator", "at": store.now(),
           "answer": "VERDICT: ok", "text": "review"}
    store.state.clear()
    store.state.update(threads={"T1": t, "R1": {"kind": "review", "reviewOf": "T1"}},
                       messages=[msg], permissions=[])
    store.DECISIONS_LOG.unlink(missing_ok=True)
    before = set(threading.enumerate())
    yield t, msg
    # the summary and settling each review return starts end with their test: left running, they settled this file's
    # threads while the next file on the worker ran (test_t667_cloud_verification then failed in the pre-push batch)
    for worker in [w for w in threading.enumerate() if w not in before
                   and getattr(getattr(w, "_target", None), "__module__", "") == "board.summaries"]:
        worker.join(timeout=120)
        assert not worker.is_alive(), f"summary still running: {worker.name}"
    store.procs.clear()


@pytest.mark.parametrize("change", ["question", "wait", "stop", "done", "message"])
@pytest.mark.parametrize("must", ["nothing", "fix the spelling"])
def test_late_review_preserves_parent(parent, change, must):
    t, msg = parent
    store.procs["T1"] = type("Busy", (), {"pid": 0, "poll": lambda self: None})() if change == "message" else None
    if store.procs["T1"] is None:
        store.procs.pop("T1")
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
    original = copy.deepcopy(msg)
    reviews.deliver_review("T1", "R1", "quality", {"verdict": "ok", "must_fix": must}, "report", False)
    if change == "message" and must != "nothing":
        # the thread only went on working: its findings are queued after that work, marked as late
        fix = [m for m in store.state["messages"] if m["thread"] == "T1" and m["state"] == "queued"]
        assert len(fix) == 1 and fix[0].get("reviewFix") == "R1", fix
        assert fix[0]["text"].startswith(reviews.LATE_NOTE) and "fix the spelling" in fix[0]["text"]
        return
    assert t == expected
    assert len(store.state["messages"]) == size + 1  # retained history, never a new queued instruction
    assert next(m for m in store.state["messages"] if m["id"] == original["id"]) == original
    assert msg["supersedes"] == original["id"]
    assert not any(m["state"] == "queued" for m in store.state["messages"])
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
    user = dict(principal="user", thread="T1", id="u1", state="answered", at=store.now())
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


def test_reviewer_question_blocks_automatic_resume(parent):
    t, msg = parent
    t.update(complete=True, waitingProbe="T2")
    store.state["messages"].insert(0, dict(thread="T1", id="work", at=msg["at"], state="answered", answer="done"))
    question = "Deploy to production now?"
    original = copy.deepcopy(msg)
    reviews.deliver_review("T1", "R1", "quality", {"verdict": "ok", "needs": question}, "report", False)
    assert status.asks_user("T1")
    assert not t["complete"] and question in t["needs"]
    assert threads.enqueue("T1", "Continue now", auto=True) is None
    assert len(store.state["messages"]) == 3
    assert next(m for m in store.state["messages"] if m["id"] == original["id"]) == original
    assert not any(m["state"] == "queued" for m in store.state["messages"])


@pytest.mark.parametrize("closed", [False, True])
def test_standalone_findings_are_logged_for_actual_recipient(parent, closed):
    t, _ = parent
    store.state["messages"].clear()
    t.update(status="done", complete=True, waitingProbe="T2", discarded=closed)
    store.state["threads"]["ORCH"] = dict(id="ORCH", waitingProbe="T3")
    reviews.deliver_review("T1", "R1", "quality", {"verdict": "stop", "must_fix": "Fix the typo"}, "report", False)
    [queued] = store.state["messages"]
    [entry] = [e for e in store.recent_decisions("T1") if e["decision"] == "review-findings"]
    assert entry["to"] == queued["thread"] == ("ORCH" if closed else "T1")
    assert entry["reopens"] is not closed
    assert t["status"] == ("done" if closed else "working")


@pytest.mark.parametrize("kind", ["engine", "brake", "stuck", "usage"])
def test_non_review_timer_respects_stop_after_a_previous_revision(parent, kind):
    t, msg = parent
    t.pop("waitingReview")
    for field in ("review", "reviewThread", "reviewRevision"):
        msg.pop(field)
    runs.stop_run("T1")
    with store.lock:
        if kind == "usage":
            limits.hold("T1", t, msg, "decision")
        else:
            limits.rest("T1", t, msg, time.time(), kind, "try later", event=False)
        assert limits.due("9999") == [("T1", t["limit"])]
    runs.stop_run("T1")
    assert not limits.resume_due("9999")
    assert "limit" not in t and not t.get("deciding")
