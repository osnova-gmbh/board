"""Prescribe interleavings at real function boundaries, without replacing Board code or using sleeps."""
import os
import copy
import pathlib
import sys
import tempfile
from contextlib import contextmanager

import pytest

_directory = tempfile.TemporaryDirectory(prefix="board-t649-admission-")
DATA = pathlib.Path(_directory.name)
os.environ["BOARD_DATA"] = str(DATA)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]
from board import config, decider, decisions, grants, holds, policy, reviewgate, reviews, runs, status, store, threads, waits

assert config.DATA == DATA
REPORT = "Tests passed.\nDONE: verified\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"


@pytest.fixture
def turn():
    t = dict(id="T1", title="fixture", goal="verify", driver="board", cwd=str(DATA), status="working",
             run="idle", options=[], needs="")
    msg = dict(principal="user", id="m1", thread="T1", state="answered", at=store.now(), answer=REPORT, text="Email the customer")
    store.state.clear()
    store.state.update(threads={"T1": t, "T2": dict(t, id="T2")}, messages=[msg], permissions=[])
    store.DECISIONS_LOG.unlink(missing_ok=True)
    old = policy.FORCED
    policy.FORCED = {"preset": "balanced"}
    try:
        yield t, msg
    finally:
        policy.FORCED = old


@contextmanager
def interleave(function, event, action):
    previous = sys.getprofile()
    fired = False

    def schedule(frame, kind, value):
        nonlocal fired
        if not fired and kind == event and frame.f_code is function.__code__:
            fired = True
            with store.lock:
                action()

    sys.setprofile(schedule)
    try:
        yield
        assert fired
    finally:
        sys.setprofile(previous)


@pytest.mark.parametrize("change", ["message", "stop", "hold-release", "close"])
def test_completion_is_invalidated_during_gate(turn, change):
    t, msg = turn

    def intervene():
        if change == "message":
            store.state["messages"].append(dict(msg, id="new", state="queued"))
        elif change == "stop":
            runs.stop_run("T1")
        elif change == "hold-release":
            holds.put("T1", t, "wait", "user")
            holds.lift(t, "user")
        else:
            t.update(status="done")

    with interleave(reviewgate.gate, "return", intervene):
        result = decisions.apply_decision("T1", t, msg, {}, dict(decision="complete", reason="Tests passed"), msg["at"])
    assert result == "superseded"
    assert not t.get("complete") and not t.get("lastDecision")
    assert store.recent_decisions("T1")[-1]["decision"] == "superseded"


@pytest.mark.parametrize("preset", policy.PRESETS)
def test_dependency_alone_parks_and_cancel_wins_at_admission(turn, preset):
    t, msg = turn
    policy.FORCED = {"preset": preset}
    d = dict(decision="park", reason="waiting for fixture", wait_on="T2 done", message="Read the fixture")
    assert decisions.apply_decision("T1", t, msg, {}, d, msg["at"]) == "park"
    assert t["waitFor"]["conds"][0]["thread"] == "T2"
    store.state["threads"]["T2"]["status"] = "done"
    with interleave(threads.enqueue, "call", lambda: waits.end("T1", t, "cancel", "user")):
        assert waits.due() == []
    assert "waitFor" not in t and store.state["messages"] == [msg]
    assert "wait-woke" not in [e["decision"] for e in store.recent_decisions("T1")]


@pytest.mark.parametrize("change", ["stop", "order", "accepted"])
def test_consent_commits_only_on_delivery(turn, change):
    t, msg = turn
    t["waitingProbe"] = "T2"  # real queue retains admitted messages until the probe returns
    d = dict(decision="continue", reason="Explicit approval", classes="real-people", message="Email the customer",
             user_said="real-people | Email the customer")
    assert not decisions.held_step(t, d, [msg])
    assert not grants.for_next(t)

    def intervene():
        if change == "stop":
            runs.stop_run("T1")
        elif change == "order":
            store.state["messages"].append(dict(msg, id="order", decider="orchestrator", by_orch=True, state="queued"))

    with interleave(threads.enqueue, "call", intervene):
        result = decisions.apply_decision("T1", t, msg, {}, d, msg["at"])
    if change == "accepted":
        assert result == "continue"
        assert store.state["messages"][-1]["orch_kind"] == "continue"
        assert grants.for_next(t)["real-people"] == "user"
        assert store.recent_decisions("T1")[-1]["delivery"] == "queued"
    else:
        assert result == "rejected"
        assert not grants.for_next(t) and "saidOnce" not in t and "lastDecision" not in t
        assert "continue" not in [e["decision"] for e in store.recent_decisions("T1")]


def test_equal_timestamps_use_turn_order(turn):
    _, msg = turn
    store.state["messages"].insert(0, dict(msg, id="old"))
    assert not decider.superseded_by_user("T1", msg, msg["at"])
    store.state["messages"].append(dict(msg, id="new"))
    assert decider.superseded_by_user("T1", msg, msg["at"])


def test_stop_blocks_late_failure_rest_and_probe_creation(turn):
    t, msg = turn
    runs.stop_run("T1")
    for failure in ("empty reply", "usage limit"):
        assert decisions.engine_gave_up("T1", t, msg, failure, {}, 4, revision=0) == "superseded"
        assert not t.get("limit")
    spec = dict(title="read", folder="scratch", question="Count local files", evidence="total")
    with interleave(threads.new_thread, "call", lambda: runs.stop_run("T1")):
        result = decisions.apply_decision("T1", t, msg, {}, dict(decision="spawn", reason="Need a count", spawn=spec), msg["at"])
    assert result == "superseded"
    assert set(store.state["threads"]) == {"T1", "T2"}
    assert "waitingProbe" not in t


def test_prompt_displays_enforced_streak_after_rest(turn):
    t, msg = turn
    decs = [{"decision": "continue", "at": msg["at"]}] * 10
    decs.append(dict(decision="rest", rest="brake", reason="brake: 10 automatic continues in a row", at=msg["at"]))
    decs.extend([decs[0]] * 3)
    prompt = decisions.engine_prompt("T1", t, msg, {}, [msg], decs)
    assert "Automatic continues since the user last wrote: 3 of 10." in prompt


def test_consent_lost_at_admission_raises_protected_question(turn):
    t, msg = turn
    t["waitingProbe"] = "T2"
    d = dict(decision="continue", reason="Explicit approval", classes="real-people", message="Email the customer",
             user_said="real-people | Email the customer")
    with interleave(threads.enqueue, "call", lambda: grants.card_refused(t, ["real-people"], msg["text"], msg["id"])):
        assert decisions.apply_decision("T1", t, msg, {}, d, msg["at"]) == "rejected"
    assert store.state["messages"] == [msg]
    assert not grants.for_next(t)
    assert status.asks_user("T1") and "Email the customer" in t["needs"]
    assert threads.enqueue("T1", "Resume now", auto=True) is None
    assert not decisions.lost_decision("T1", msg)


def test_late_lease_rejection_does_not_settle_the_answer(turn):
    t, msg = turn
    t.update(status="need", waitingProbe="T2")
    order = dict(msg, id="order", decider="orchestrator", state="steering", by_orch=True, text="Read the report")
    store.state["messages"].insert(0, order)
    d = dict(decision="continue", reason="Next step", message="Check the local fixture and report the total")
    assert decisions.apply_decision("T1", t, msg, {}, d, msg["at"]) == "rejected"
    assert [e["decision"] for e in store.recent_decisions("T1")] == ["decision-held", "decision-rejected"]
    order["state"] = "deleted"
    t.pop("waitingProbe")
    assert decisions.lost_decision("T1", msg)
    assert decisions.waiting_threads(["T1"]) == [("T1", msg)]


def test_queued_review_is_independent_of_current_turn(turn):
    t, msg = turn
    review = dict(msg, id="r", review="quality", state="queued")
    store.state["messages"].append(review)
    assert decisions.current_turn("T1", t, msg, 0)
    assert not decider.superseded_by_user("T1", msg, msg["at"])
    review.pop("review")
    assert not decisions.current_turn("T1", t, msg, 0)
    assert decider.superseded_by_user("T1", msg, msg["at"])


def test_late_stop_does_not_log_findings_as_sent(turn):
    t, msg = turn
    msg.update(reviewThread="R", review="quality", reviewRevision=0)
    original = copy.deepcopy(msg)
    t["waitingProbe"] = "T2"
    with interleave(threads.enqueue, "call", lambda: runs.stop_run("T1")):
        reviews.deliver_review("T1", "R", "quality", {"verdict": "stop", "must_fix": "Fix the typo"}, "report", False)
    assert store.state["messages"] == [original, msg]
    assert msg["supersedes"] == original["id"]
    assert not any(m["state"] == "queued" for m in store.state["messages"])
    assert "review-findings" not in [e["decision"] for e in store.recent_decisions("T1")]
    assert "findingsAt" not in t
