"""Every cloud run reads its session through the board's one shared helper (cloud_helper.py: one `claude mcp serve`,
no model call): many runs at once share one server and start no `claude -p`, each gets only its own session, a session
that fails or ends after a long quiet spell is noticed in the next round, and the runs keep working when the helper
itself dies under them. Real runner processes, the real helper process and the stand-in Claude CLI
(tests/fixtures/continuity/fake_claude.py)."""
import datetime
import http.server
import json
import os
import pathlib
import signal
import sys
import threading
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


def replace_session(stage, sid, evs):
    """Rewrite a session while runs read it: a reader sees the old file or the new one, never half of one. Windows
    refuses the replace while a reader has the file open for a moment."""
    target = stage.dir / "fake"
    fake_claude.save_session({"dir": str(target)}, sid + ".next", {"events": evs})
    source = fake_claude.session_file({"dir": str(target)}, sid + ".next")
    end = time.monotonic() + 10
    while True:
        try:
            os.replace(source, fake_claude.session_file({"dir": str(target)}, sid))
            return
        except PermissionError:
            if time.monotonic() > end:
                raise
            time.sleep(0.05)


def test_one_server_serves_every_run_and_each_gets_only_its_own_session(stage):
    stage.helper()
    now = time.time()
    sids = [f"session_many{k}" for k in range(6)]
    # Each session finishes only once its run reads it. Six runners and the helper took 15 s to start on the Windows
    # nightly (22 Dec 2026): sessions timed from the test's start were over before the first read, and each run saw its
    # answer at once (2 reads a run instead of a read every round).
    for sid in sids:
        session(stage, sid, working_session(sid, now, 3600)[:2])
    runs = [attach(stage, sid, now) for sid in sids]

    def read_once():
        return {json.loads(r["text"])["session_id"] for r in stage.records("mcp-call") if r["action"] == "get_run_log"}

    wait_for(lambda: read_once() >= set(sids), 120, "every run reading its session")
    first = time.time()
    for k, sid in enumerate(sids):
        replace_session(stage, sid, working_session(sid, now, first - now + 3 + k))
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


@pytest.mark.parametrize("failed", [True, False], ids=["failed", "finished"])
def test_a_session_that_fails_or_ends_after_a_quiet_spell_is_noticed_in_the_next_round(stage, failed):
    stage.helper()
    now = time.time()
    sid = "session_quietfail" if failed else "session_quietdone"
    history = [[now - 500, "user", "do the task"], [now - 420, "assistant", "Waiting on CI."]]
    session(stage, sid, history)
    run = attach(stage, sid, now, since=600)
    # Exclude process startup. Wait for a complete quiet poll after the initial history.
    wait_for(lambda: said(run).count("board.alive") >= 2, 20, "two live polls before the result")
    calls = len(stage.records("mcp-call"))
    at = time.time()
    if failed:
        history.append([at, "result", "error_during_execution is_error=true — the sandbox died"])
    else:
        history.extend([[at - 0.1, "assistant", f"DONE: {sid} finished"],
                        [at, "result", f"success is_error=false — DONE: {sid} finished"]])
    started = time.monotonic()
    session(stage, sid, history)
    # One 1 s poll plus scheduler and local I/O slack. Measure the flushed event, not process teardown.
    wait_for(lambda: '"type": "result"' in said(run), 1.8, "result on the first poll after publication")
    elapsed = time.monotonic() - started
    result = events(run, 10)[-1]
    assert result["type"] == "result" and result["is_error"] is failed, said(run)[-2000:]
    if not failed:
        assert f"DONE: {sid} finished" in result["result"]
    reads = stage.records("mcp-call")[calls:]
    # each read's time against the publication's: one before it is a read already under way, not a second round
    assert [r["action"] for r in reads] == ["get_run_log"], {"published": at, "reads": [(r["action"], r["at"]) for r in reads]}
    assert stage.records("cloud-helper") == []
    print(f"{sid}: one log read, result after {elapsed:.3f}s (poll 1s)")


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


def test_http_read_failures_report_unread_until_the_session_recovers(stage):
    sid = "session_recover"
    now = time.time()
    statuses: list[int] = []

    class Log(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            # The first read attaches to a working session. Only the next poll can report it alive.
            status = {1: 403, 2: 503}.get(len(statuses), 200)
            statuses.append(status)
            if len(statuses) == 1:
                body = f"[{iso(now - 5)}] assistant: Still running"
            elif status == 403:
                body = json.dumps({"error": "cloud session session_other is archived"})
            elif status == 503:
                body = "Service unavailable"
            else:
                body = f"[{iso(now)}] result: success is_error=false — recovered"
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body.encode())

    with http.server.HTTPServer(("127.0.0.1", 0), Log) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            stage.control(log_port=server.server_port)
            stage.helper()
            run = attach(stage, sid, now)
            seen = events(run, 30)
            assert statuses == [200, 403, 503, 200]
            assert not any(e["type"] == "board.alive" for e in seen), said(run)
            unread = [e for e in seen if e["type"] == "board.unread"]
            assert [e["said"] for e in unread] == ["HTTP 403", "HTTP 503"]
            assert seen[-1]["type"] == "result" and not seen[-1]["is_error"]
            assert "recovered" in seen[-1]["result"]
            assert not stage.records("cloud-send") and not stage.records("cloud-helper")
        finally:
            server.shutdown()
            thread.join()


def test_first_archived_read_ends_a_watch_after_helper_restart(stage):
    """Simulate an HTTP refusal with the known send error. The live read status is unknown."""
    sid = "session_archived"
    notice = f"cloud session {sid} is archived and cannot accept new messages"
    archived = threading.Event()
    reads = []
    now = time.time()

    class Log(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            gone = archived.is_set()
            reads.append((self.path, gone))
            # Quoting the error in a healthy session must never terminate it.
            body = json.dumps({"error": notice}) if gone else f"[{iso(now - 5)}] assistant: Example: {notice}"
            self.send_response(410 if gone else 200)
            self.end_headers()
            self.wfile.write(body.encode())

    with http.server.HTTPServer(("127.0.0.1", 0), Log) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            stage.control(log_port=server.server_port)
            first = stage.helper()
            run = attach(stage, sid, now)
            wait_for(lambda: "board.alive" in said(run), 20, "watching through the first helper")
            old = stage.records("mcp-call")[-1]["pid"]
            first.terminate()
            first.wait(timeout=10)
            second = stage.helper()
            wait_for(lambda: stage.records("mcp-call")[-1]["pid"] != old, 20, "replacement server read")
            count = said(run).count("board.alive")
            wait_for(lambda: said(run).count("board.alive") > count, 10, "watch resumed")
            calls = len(stage.records("mcp-call"))
            fallbacks = len(stage.records("cloud-helper"))
            started = time.monotonic()
            archived.set()
            wait_for(lambda: '"type": "result"' in said(run), 1.8, "archive ends the watch on the next poll")
            elapsed = time.monotonic() - started
            result = events(run)[-1]
            assert result["type"] == "result" and result["is_error"] and f"cloud session {sid} is archived" in result["result"], said(run)
            assert all(path == "/" + sid for path, _ in reads)
            assert sum(gone for _, gone in reads) == 1
            assert second.poll() is None and not stage.records("cloud-send")
            assert len(stage.records("mcp-call")) == calls + 1
            assert len(stage.records("cloud-helper")) == fallbacks
            print(f"helpers {first.pid} -> {second.pid}, one archived read, result after {elapsed:.3f}s (poll 1s)")
        finally:
            server.shutdown()
            thread.join()
