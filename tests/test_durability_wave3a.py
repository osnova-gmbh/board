"""Wave 3A concurrency and persistence regressions on a disposable board."""
import http.client
import json
import logging
import os
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
DATA = Path(tempfile.mkdtemp(prefix="board-wave3a-"))
os.environ["BOARD_DATA"] = str(DATA)
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]
from board import app, config, continuity, decisions, intake, payload, permissions, reviews, stats, store, waits, web

assert config.DATA == DATA


@pytest.fixture(autouse=True)
def board_state(monkeypatch):
    state = {"threads": {"T1": {"id": "T1"}}, "messages": [], "permissions": []}
    monkeypatch.setattr(store, "state", state)
    monkeypatch.setattr(store, "log_decision", Mock())
    monkeypatch.setattr(payload, "feed", payload.Feed())
    return state


def test_late_success_cannot_delete_newer_pending(board_state, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(store, "CACHE_INTERVAL", 0)  # exercise every compatibility cache placement
    monkeypatch.setattr(store, "save_trouble", {})
    monkeypatch.setattr(store, "_retry", [None])
    ready, resume = threading.Event(), threading.Event()
    real_after, replace, sync = store._after_place, Path.replace, os.fsync
    synced = []

    state_tmp = config.STATE_FILE.with_suffix(".tmp")

    def fsync(fd):
        try:
            st = state_tmp.stat()
        except FileNotFoundError:
            st = None
        if st is not None and os.path.samestat(os.fstat(fd), st):
            assert os.fstat(fd).st_size
            sync(fd)
            synced.append(board_state["version"])
            return
        sync(fd)

    def place(path, target):
        if target in (config.STATE_FILE, store.pending_file()):
            assert synced[-1] == board_state["version"]
            if target == config.STATE_FILE and board_state["version"] == 2:
                raise PermissionError
        return replace(path, target)

    def after(ok, generation):
        if ok and board_state["version"] == 1:
            ready.set()
            assert resume.wait(5)
        real_after(ok, generation)

    monkeypatch.setattr(store, "_after_place", after)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(Path, "replace", place)
    with patch.object(threading, "Timer"), ThreadPoolExecutor(1) as pool:
        board_state["version"] = 1
        first = pool.submit(store.save_and_push)
        try:
            assert ready.wait(5)
            board_state["version"] = 2
            store.save_and_push()
        finally:
            resume.set()
        first.result()
        assert json.loads(store.pending_file().read_text())["version"] == 2
        assert store.save_trouble["fails"] == 1 and store._retry[0]
        board_state["version"] = 3
        store.save_and_push()
        assert not store.pending_file().exists() and not store.save_trouble
        assert synced == [1, 2, 3]


def test_transcript_and_utc():
    continuity.record_turn("T1", dict(state="answered", text="\ud800é", answer="🙂\udfff"), "claude", "run")
    row = continuity.transcript("T1")[-1]
    assert (row["message"], row["answer"]) == ("?é", "🙂?")
    with patch.object(continuity.time, "mktime", side_effect=AssertionError):
        for epoch in (1704067200, 1719792000):
            assert continuity._secs(continuity._stamp(epoch)) == epoch


@pytest.mark.parametrize("target", ["codex", "antigravity"])
def test_cloud_switch(target):
    t = dict(engine="claude", cloud=True, cloudProvider="claude", cloudSid="old", cloudPick="opus", cloudEnv="old")
    with (patch.object(continuity, "enabled", return_value=True), patch.object(continuity, "mark_out"),
          patch.object(continuity, "next_engine", return_value=target), patch.object(continuity, "_cloud_branch", return_value="work"),
          patch.object(continuity, "handover_note", return_value="handover")):
        assert continuity.failover("T1", t, {}, {"kind": "limit", "engine": "cloud"})
    assert t["cloud"] and t["cloudProvider"] == t["engine"] == target
    assert not {"cloudSid", "cloudEnv", "cloudPick"}.intersection(t)


def test_backpressure(board_state, monkeypatch):
    monkeypatch.setattr(payload, "BACKLOG", 2)
    feed = payload.feed
    slow, fast = feed.subscribe(board_state), feed.subscribe(board_state)
    fast.get_nowait()
    for i in range(4):
        board_state["threads"]["T1"]["title"] = str(i)
        feed.publish(board_state)
        assert json.loads(fast.get_nowait())["threads"]["set"]["T1"]["title"] == str(i)
    assert slow.full() and slow.maxsize == 2 and feed.listeners == [fast]


@pytest.mark.parametrize("failure,level", [
    (TimeoutError, logging.DEBUG), (BrokenPipeError, logging.DEBUG),
    (ConnectionResetError, logging.DEBUG), (ConnectionAbortedError, logging.DEBUG),
    (RuntimeError, logging.WARNING),
])
def test_sse_disconnect_logging_and_shutdown(failure, level, caplog):
    assert app.Server.daemon_threads
    finished = threading.Event()
    timeouts = []

    class FailingStream(web.H):
        def end_headers(self):
            super().end_headers()
            if self.path == "/api/events":
                # Inject just the socket write failure after serving real HTTP headers.
                def fail_write(_data):
                    timeouts.append(self.request.gettimeout())
                    raise failure("test stream failure")
                self.wfile.write = fail_write

        def do_GET(self):
            try:
                super().do_GET()
            finally:
                finished.set()

    srv = app.Server(("127.0.0.1", 0), FailingStream)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
    thread.start()
    try:
        with caplog.at_level(logging.DEBUG, logger=web.__name__):
            conn.request("GET", "/api/events", headers={
                "Host": next(iter(web.HOSTS)), "Cookie": f"{web.COOKIE}={config.SESSION}"})
            response = conn.getresponse()
            assert response.status == 200
            response.close()
            assert finished.wait(5)
        records = [r for r in caplog.records if r.name == web.__name__]
        assert len(records) == 1
        assert records[0].levelno == level
        assert timeouts == [30]
        assert not payload.feed.listeners
    finally:
        conn.close()
        srv.shutdown()
        srv.server_close()
        thread.join(5)


def test_startup_order(board_state):
    board_state["messages"].append(dict(thread="T1", answer="done", state="answered"))
    order = []

    def thread(target, **kw):
        assert target == app.summaries.summarize
        assert not store.lock._is_owned()
        order.append("summary")
        raise StopIteration

    with (patch.object(app, "claim", return_value=(None, None)), patch.object(app.agents, "runtime"),
          patch.object(app.selfupdate, "mark_start"), patch.object(app.relay, "key"), patch.object(config, "copy_examples", return_value=[]),
          patch.object(app.threads, "ensure_orch", return_value=False), patch.object(app.intake, "recover_at_start"),
          patch.object(app.summaries, "recheck_complete_at_start"), patch.object(store, "save_and_push", side_effect=lambda: order.append("save")),
          patch.object(threading, "Thread", side_effect=thread), pytest.raises(StopIteration)):
        app.main()
    assert order == ["save", "summary"]


def test_live_stats_singleflight(board_state, monkeypatch, tmp_path):
    monkeypatch.setattr(web, "_STATS_CACHE", {})
    monkeypatch.setattr(web.usage, "LEDGER", tmp_path / "runs")
    monkeypatch.setattr(store, "DECISIONS_LOG", tmp_path / "decisions")
    feed = payload.feed
    board_state["messages"].append(dict(thread="T1", state="running", id="m"))
    feed.subscribe(board_state)

    def get():
        return web._stats_payload("week", "engine", {k: [] for k in web.usage.DIMS})

    with (patch.object(web.usage, "ensure_backfill"), patch.object(web.usage, "stats", side_effect=dict_result),
          patch.object(web.cleanup, "totals"), patch.object(stats, "report") as report, ThreadPoolExecutor(6) as pool):
        first = [pool.submit(get) for _ in range(6)]
        assert all(f.result() is first[0].result() for f in first)
        before = feed.seq
        board_state["messages"][0]["live"] = "chunk"
        store._save_soon_now()
        assert feed.seq > before and get() is first[0].result()
        board_state["threads"]["T1"]["status"] = "done"
        feed.publish(board_state)
        get()
        for path in (web.usage.LEDGER, store.DECISIONS_LOG):
            path.write_text("{}")
            get()
        assert report.call_count == 4


def dict_result(*args):
    return {}


def test_stats_snapshot(board_state, monkeypatch):
    board_state["messages"].append(dict(thread="T1", id="m"))
    board_state["permissions"].append(dict(thread="T1"))
    original = stats._messages

    def inspect(state):
        for part in ("messages", "permissions", "threads"):
            key = "T1" if part == "threads" else 0
            assert state[part][key] is not board_state[part][key]
        return original(state)

    monkeypatch.setattr(stats, "_messages", inspect)
    with patch.object(stats.json, "dumps", side_effect=AssertionError):
        stats.gather(runs={}, decisions=[])


def test_live_intake():
    with (patch.object(intake.runs, "tail", return_value=['{"type":"assistant"}']), patch.object(intake, "finish"),
          patch.object(intake.usage, "record_end"), patch.object(store, "save_soon") as soon, patch.object(store, "save_and_push") as save):
        intake.read("run", [{}], 1, None)
        soon.assert_called_once()
        save.assert_not_called()


def test_watcher_retries():
    pending = Mock()
    pending.glob.side_effect = [OSError, [Path("next.json")]]
    with (patch.object(config, "PENDING", pending), patch.object(permissions, "take") as take,
          patch.object(permissions.time, "sleep", side_effect=[None, KeyboardInterrupt]), pytest.raises(KeyboardInterrupt)):
        permissions.watch_permissions()
    take.assert_called_once_with(Path("next.json"))


def test_asked_clears_flag(board_state):
    t = board_state["threads"]["T1"]
    t.update(deciding=True, status="working", needs="Proceed?", lastDecision={"kind": "ask-user"})
    with patch.object(store, "save_and_push") as save:
        assert decisions.decide_next("T1", {}, {}) == "asked"
        assert "deciding" not in t and t["status"] == "need"
        save.assert_called_once()


def test_wake_retries(board_state):
    t = board_state["threads"]["T1"]
    w = t["waitFor"] = {"conds": [{"run": "ci", "met": True}]}
    with (patch.object(waits.startwhen, "mark"), patch.object(waits.startwhen, "impossible", return_value=""),
          patch.object(waits.threads, "enqueue", side_effect=[None, OSError, {"id": "m"}]), patch.object(store, "save_and_push")):
        assert waits.due() == [] and t["waitFor"] is w
        with pytest.raises(OSError):
            waits.due()
        assert t["waitFor"] is w
        assert waits.due() == ["T1"] and "waitFor" not in t


def test_review_race(board_state):
    board_state["threads"]["T1"].update(cwd=str(DATA), repo="board")
    barrier = threading.Barrier(2, timeout=5)

    def create(*args, before=None, **kw):
        board_state["threads"]["T2"] = kw
        if before:
            before("T2")
        return "T2"

    with (patch.object(reviews.reviewgate, "snapshot", side_effect=lambda *a: (barrier.wait(), {"snapshot_digest": "d1", "repo": "board", "work": "T1"})[1]),
          patch.object(reviews, "reviewer_engine", return_value="claude"),
          patch.object(reviews.reviewgate, "tier", return_value=dict(model="", effort="high")),
          patch.object(reviews.threads, "new_thread", side_effect=create) as new, patch.object(store, "save_and_push"),
          ThreadPoolExecutor(2) as pool):
        jobs = [pool.submit(reviews.spawn_review, "T1", {}, "code") for _ in range(2)]
        assert [j.result() for j in jobs] == ["T2", "T2"]
        new.assert_called_once()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q", "-p", "no:cacheprovider"]))
