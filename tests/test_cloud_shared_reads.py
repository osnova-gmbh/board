"""Every cloud run reads its session through the board's one shared helper (cloud_helper.py: one `claude mcp serve`,
no model call): many runs at once share one server and start no `claude -p`, each gets only its own session, a session
that fails or ends after a long quiet spell is noticed in the next round, and the runs keep working when the helper
itself dies under them. Real runner processes, the real helper process and the stand-in Claude CLI
(tests/fixtures/continuity/fake_claude.py)."""
import datetime
import json
import os
import pathlib
import signal
import sys
import time

import pytest

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "tests"))
sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
import fake_claude
from test_cloud_helper import Stage, events, said, wait_for


def iso(at):
    return datetime.datetime.fromtimestamp(at, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def working_session(sid, now, done_in):
    """A session at work when the runner attaches (a board restart): its answer, naming the session, comes later."""
    return [[now - 60, "user", "do the task"], [now - 20, "assistant", f"Still going on {sid}."],
            [now + done_in, "assistant", f"DONE: {sid} finished"],
            [now + done_in + 0.5, "result", f"success is_error=false — DONE: {sid} finished"]]


@pytest.fixture
def stage(tmp_path):
    s = Stage(tmp_path)
    yield s
    s.close()


def session(stage, sid, evs):
    (stage.dir / "fake").mkdir(parents=True, exist_ok=True)
    fake_claude.save_session({"dir": str(stage.dir / "fake")}, sid, {"events": evs})


def attach(stage, sid, now, since=70):
    """A run the board started again for a session already at work: it watches, nothing is sent."""
    return stage.run(text="Continue where you stopped.", session=sid, attach_since=iso(now - since))


def test_one_server_serves_every_run_and_each_gets_only_its_own_session(stage):
    stage.helper()
    now = time.time()
    sids = [f"session_many{k}" for k in range(6)]
    for k, sid in enumerate(sids):
        session(stage, sid, working_session(sid, now, 8 + k))
    runs = [attach(stage, sid, now) for sid in sids]
    for sid, p in zip(sids, runs, strict=True):
        seen = events(p, 180)
        assert seen[-1]["type"] == "result", said(p)[-2000:]
        assert f"DONE: {sid} finished" in seen[-1]["result"]
        text = " ".join(json.dumps(e) for e in seen)
        assert not [o for o in sids if o != sid and o in text], "a run got another session's events"
        assert not [e for e in seen if e.get("type") == "board.unread"], said(p)[-2000:]
        assert not [e for e in seen if e.get("kind") == "cloud-helper"]   # no model call booked for a read
    reads = [r for r in stage.records("mcp-call") if r["action"] == "get_run_log"]
    print(f"\none helper: {len(reads)} reads for {len(sids)} runs through {len(stage.records('mcp-serve'))} server")
    assert {json.loads(r["text"])["session_id"] for r in reads} == set(sids)
    assert len(reads) >= 3 * len(sids)                       # every run read its session round after round
    assert len(stage.records("mcp-serve")) == 1 and len({r["pid"] for r in reads}) == 1
    assert stage.records("cloud-helper") == []               # not one `claude -p` for any read
    assert stage.records("cloud-send") == []                 # working sessions got no message


def test_a_session_that_fails_or_ends_after_a_quiet_spell_is_noticed_in_the_next_round(stage):
    stage.helper()
    now = time.time()
    quiet = {   # no event of their own for 7 minutes, then the end comes 4 s after the runner attached
        "session_quietfail": [[now - 500, "user", "do the task"], [now - 420, "assistant", "Waiting on CI."],
                              [now + 4, "result", "error_during_execution is_error=true — the sandbox died"]],
        "session_quietdone": [[now - 500, "user", "do the task"], [now - 420, "assistant", "Waiting on CI."],
                              [now + 4, "assistant", "DONE: session_quietdone finished"],
                              [now + 4.5, "result", "success is_error=false — DONE: session_quietdone finished"]],
    }
    for sid, evs in quiet.items():
        session(stage, sid, evs)
    runs = {sid: attach(stage, sid, now, since=600) for sid in quiet}
    got = {sid: events(p, 120) for sid, p in runs.items()}
    took = time.time() - now
    fail, done = got["session_quietfail"], got["session_quietdone"]
    assert fail[-1]["type"] == "result" and fail[-1]["is_error"], said(runs["session_quietfail"])[-2000:]
    assert done[-1]["type"] == "result" and not done[-1]["is_error"], said(runs["session_quietdone"])[-2000:]
    assert "DONE: session_quietdone finished" in done[-1]["result"]
    # poll is 1 s: both ends are seen within a round or two of their arrival, never at a slower "quiet" pace
    assert took < 40, f"the ends were noticed only after {took:.0f} s"
    assert stage.records("cloud-helper") == []


def test_runs_keep_working_when_the_shared_helper_dies_under_them(stage):
    helper = stage.helper()
    now = time.time()
    sids = [f"session_gone{k}" for k in range(3)]
    for sid in sids:
        session(stage, sid, working_session(sid, now, 12))
    runs = [attach(stage, sid, now) for sid in sids]
    wait_for(lambda: len({json.loads(r["text"])["session_id"] for r in stage.records("mcp-call")}) == 3, 30,
             "every run read through the helper")
    os.kill(helper.pid, signal.SIGTERM)   # gone at once, mid-watch
    helper.wait(timeout=10)
    for sid, p in zip(sids, runs, strict=True):
        seen = events(p, 180)
        assert seen[-1]["type"] == "result", said(p)[-2000:]
        assert f"DONE: {sid} finished" in seen[-1]["result"]
    # with the helper gone, the reads went the old way and nothing was lost; none was answered twice
    after = {json.loads(r["text"])["session_id"] for r in stage.records("cloud-helper") if r["action"] == "get_run_log"}
    assert after == set(sids), after
