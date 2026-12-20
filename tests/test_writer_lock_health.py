"""Zero-mock regression tests for T919:
- FinishedMessageConflict isolation & recovery in store._writer() (preserving healthy threads + save_fault visibility)
- Bounded backoff on transient writer errors
- delivery.backfill / delivery.dismiss / delivery.wait & runs.py toCloud ordering without mutating finished rows
- agents.owner_access caching per (resolved_folder, sid) using native Windows ACL calls
- Lock-free cleanup._remove git worktree removal using real Git and a controlled clean filter
- orch.WATCHES single-flight isolation and health visibility (lastRunAt, durationMs, consecutiveFailures, lastError)
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import textwrap

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _run_isolated(data: pathlib.Path, code: str, *, extra_env: dict[str, str] | None = None, timeout: int = 45) -> None:
    env = dict(os.environ, BOARD_DATA=str(data), BOARD_CANARY="0")
    if extra_env:
        env.update(extra_env)
    script = (
        f"import sys; sys.path.insert(0, {str(ROOT)!r})\n"
        + textwrap.dedent(code)
    )
    subprocess.run([sys.executable, "-I", "-c", script], cwd=ROOT, env=env, check=True, timeout=timeout)


def test_writer_isolates_finished_message_conflict_and_persists_healthy_threads(tmp_path):
    _run_isolated(tmp_path, """
        import http.client
        import json
        import threading
        import time
        from http.server import ThreadingHTTPServer
        from board import config, orch, selfupdate, store, web
        from board.db import SqliteBoardStore

        store.state.update(
            threads={
                "T_BAD": {"id": "T_BAD", "title": "bad-v1", "status": "need", "run": "idle"},
                "T_HEALTHY": {"id": "T_HEALTHY", "title": "healthy-v1", "status": "need", "run": "idle"},
            },
            messages=[
                {"id": "m_bad", "thread": "T_BAD", "state": "answered", "text": "orig prompt",
                 "answer": "committed-original", "answeredAt": "2026-01-01T00:00:00Z"},
            ],
            permissions=[],
        )
        store.flush()
        db_path = config.DATA / "board.db"
        assert SqliteBoardStore(db_path).read_state()["threads"]["T_HEALTHY"]["title"] == "healthy-v1"

        store.start_writer()
        try:
            # Illegally mutate a committed finished message while a healthy thread continues changing.
            with store.lock:
                store.state["messages"][0]["answer"] = "illegal-in-memory-edit"
                store.state["threads"]["T_HEALTHY"]["title"] = "healthy-v2"
                store.state["messages"].append(
                    {"id": "m_good", "thread": "T_HEALTHY", "state": "answered", "text": "ok",
                     "answer": "good answer", "answeredAt": "2026-01-01T00:01:00Z"}
                )
            store.save_and_push()

            deadline = time.monotonic() + 5.0
            persisted = None
            while time.monotonic() < deadline:
                snap = SqliteBoardStore(db_path).read_state()
                # SQLite becomes visible before flush publishes the conflict under store.lock.
                if snap and snap["threads"]["T_HEALTHY"]["title"] == "healthy-v2" and store.save_fault_view():
                    persisted = snap
                    break
                time.sleep(0.05)
            assert persisted is not None, "healthy thread update was frozen by FinishedMessageConflict"
            assert any(m["id"] == "m_good" for m in persisted["messages"])
            persisted_bad = next(m for m in persisted["messages"] if m["id"] == "m_bad")
            assert persisted_bad["answer"] == "committed-original"

            fault = store.save_fault_view()
            assert fault["kind"] == "finished_message_conflict", fault
            assert fault["messageId"] == "m_bad", fault
            assert fault["thread"] == "T_BAD", fault
            assert fault["fields"] == ["answer"], fault
            assert len(fault["isolated"]) == 1, fault
            assert "m_bad" in store.save_problem()
            assert not store._dirty.is_set(), "writer must not spin setting _dirty after isolating conflict"

            # Verify HTTP /api/update exposes saveFault and saveProblem.
            with ThreadingHTTPServer(("127.0.0.1", 0), web.H) as srv:
                threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
                host = f"127.0.0.1:{config.PORT}"
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
                conn.request("GET", "/api/update", headers={
                    "Host": host, "Cookie": f"{web.COOKIE}={config.SESSION}",
                })
                resp = conn.getresponse()
                assert resp.status == 200
                body = json.loads(resp.read())
                conn.close()
                srv.shutdown()
            assert body["saveFault"]["messageId"] == "m_bad"
            assert "m_bad" in body["saveProblem"]

            # Subsequent healthy writes succeed cleanly without re-logging or spinning.
            with store.lock:
                store.state["threads"]["T_HEALTHY"]["title"] = "healthy-v3"
            store.save_and_push()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                snap = SqliteBoardStore(db_path).read_state()
                if snap and snap["threads"]["T_HEALTHY"]["title"] == "healthy-v3":
                    break
                time.sleep(0.05)
            assert SqliteBoardStore(db_path).read_state()["threads"]["T_HEALTHY"]["title"] == "healthy-v3"
            assert not store._dirty.is_set()

            decisions = [json.loads(line) for line in store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines() if line.strip()]
            fault_logs = [d for d in decisions if d.get("decision") == "save-fault"]
            assert len(fault_logs) == 1, fault_logs

            # Once the corrupted in-memory row heals, save_fault clears cleanly.
            with store.lock:
                store.state["messages"][0]["answer"] = "committed-original"
            store.save_and_push()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if not store.save_fault_view():
                    break
                time.sleep(0.05)
            assert store.save_fault_view() == {}
            assert store.save_problem() == ""
        finally:
            store._writer_stop.set()
            store._dirty.set()
    """)


def test_writer_bounded_backoff_on_transient_failure(tmp_path):
    _run_isolated(tmp_path, """
        import time
        from board import config, store
        from board.db import SqliteBoardStore

        store.state.update(threads={"T1": {"id": "T1", "title": "v1"}}, messages=[], permissions=[])
        store.flush()

        # Replace board.db with a directory briefly to force a real sqlite3.OperationalError, then restore.
        db_path = config.DATA / "board.db"
        backup = config.DATA / "board.db.bak"
        db_path.replace(backup)
        db_path.mkdir()

        store.WRITER_BACKOFF_BASE = 0.05
        store.WRITER_BACKOFF_MAX = 0.15
        store.start_writer()
        try:
            with store.lock:
                store.state["threads"]["T1"]["title"] = "v2"
            store.save_and_push()

            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                f = store.save_fault_view()
                if f and f.get("count", 0) >= 3:
                    break
                time.sleep(0.03)
            fault = store.save_fault_view()
            assert fault.get("count", 0) >= 3, fault
            assert fault.get("backoffSec") == 0.15, fault
            assert "save failed" in store.save_problem()

            # Restore real board.db and verify recovery clears save_fault and commits v2.
            db_path.rmdir()
            backup.replace(db_path)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if not store.save_fault_view():
                    break
                time.sleep(0.03)
            assert store.save_fault_view() == {}
            assert SqliteBoardStore(db_path).read_state()["threads"]["T1"]["title"] == "v2"
        finally:
            store._writer_stop.set()
            store._dirty.set()
    """)


def test_delivery_backfill_dismiss_and_wait_preserve_finished_rows(tmp_path):
    _run_isolated(tmp_path, """
        import http.client
        import json
        import threading
        import time
        from http.server import ThreadingHTTPServer
        from board import cloud, cloudturns, config, delivery, store, web

        # 1) Committed CUT_OFF_ANSWER stopped row with matching refused-active guard -> backfill must preserve_finished.
        t_cut = {
            "id": "T_CUT", "driver": "board", "cloud": True, "cloudProvider": "codex",
            "engine": "codex", "run": "idle", "runId": "r1", "status": "need",
            "cloudSid": "sess-cut", "cwd": str(config.DATA), "cutOff": "m_cut",
        }
        m_cut = {
            "id": "m_cut", "thread": "T_CUT", "state": "stopped", "principal": "user",
            "text": "owner instruction cut off", "answer": store.CUT_OFF_ANSWER,
            "answeredAt": "2026-01-01T00:00:00Z",
        }
        # 2) Committed finished message carrying stale remoteWait with a retired guard.
        t_ret = {
            "id": "T_RET", "driver": "board", "cloud": True, "cloudProvider": "codex",
            "engine": "codex", "run": "idle", "runId": "r2", "status": "need",
            "cloudSid": "sess-ret", "cwd": str(config.DATA),
        }
        m_ret_fin = {
            "id": "m_ret_fin", "thread": "T_RET", "state": "failed",
            "text": "old failed", "answer": "some error", "answeredAt": "2026-01-01T00:00:00Z",
            "remoteWait": 100.0,
        }
        # 3) Committed failed owner message carrying remoteWait/blockingTurn/alerted -> dismiss must only set dropped.
        t_dism = {
            "id": "T_DISM", "driver": "board", "cloud": True, "cloudProvider": "codex",
            "engine": "codex", "run": "idle", "runId": "r3", "status": "need",
            "cloudSid": "sess-dism", "cwd": str(config.DATA),
        }
        m_dism = {
            "id": "m_dism", "thread": "T_DISM", "state": "failed", "principal": "user",
            "text": "dismiss me", "answer": "Error: remote thread already has an active turn",
            "answeredAt": "2026-01-01T00:00:00Z",
            "remoteWait": 100.0, "blockingTurn": "turn-1", "alerted": True,
        }
        store.state.update(
            threads={"T_CUT": t_cut, "T_RET": t_ret, "T_DISM": t_dism},
            messages=[m_cut, m_ret_fin, m_dism],
            permissions=[],
        )
        store.flush()

        # Real refused-active guard for T_CUT.
        g_cut = cloudturns.guard("T_CUT")
        g_cut.mkdir(parents=True)
        (g_cut / "request.json").write_text(json.dumps({
            "thread": "T_CUT", "run": "r1", "message": "m_cut",
            "provider": "codex", "session": "sess-cut", "status": "refused-active",
        }), encoding="utf-8")

        # Real retired archive for T_RET.
        arch_ret = cloudturns.abandoned_run(cloudturns.guard("T_RET"), "r2")
        arch_ret.mkdir(parents=True)
        (arch_ret / "released.json").write_text(json.dumps({"run": "r2", "at": store.now()}), encoding="utf-8")

        # Run backfill unlocked and flush strictly (isolate_conflicts=False) — must NOT raise FinishedMessageConflict.
        delivery.backfill()
        store.flush()

        cut_msgs = [m for m in store.state["messages"] if m["thread"] == "T_CUT"]
        assert len(cut_msgs) == 2, cut_msgs
        assert cut_msgs[0]["id"] == "m_cut" and cut_msgs[0]["state"] == "stopped" and cut_msgs[0]["retried"] == cut_msgs[1]["id"]
        assert cut_msgs[1]["supersedes"] == "m_cut" and cut_msgs[1]["deliveryId"] == "m_cut"
        assert cut_msgs[1]["state"] == "queued" and cut_msgs[1].get("remoteWait")

        # Verify delivery.resolve still matches and resolves the preserved continuation cleanly.
        rec = delivery.rejected("T_CUT", t_cut, cut_msgs[1])
        assert rec is not None
        with store.lock:
            delivery.resolve("T_CUT", {"run": "r1"}, rec,
                             {"session": "sess-cut", "history": [{"turn": {"id": "t-done", "status": "completed"}}]}, None)
        store.flush()
        assert not g_cut.exists()
        assert not cut_msgs[1].get("remoteWait") and cut_msgs[1]["state"] == "queued"

        # Verify T_DISM manual Done via real HTTP POST /api/status dismisses without FinishedMessageConflict.
        with ThreadingHTTPServer(("127.0.0.1", 0), web.H) as srv:
            threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
            host = f"127.0.0.1:{config.PORT}"
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
            conn.request("POST", "/api/status", json.dumps({"thread": "T_DISM", "status": "done", "by": "you"}),
                         {"Host": host, "Origin": "http://" + host, "Cookie": f"{web.COOKIE}={config.SESSION}",
                          "Content-Type": "application/json"})
            resp = conn.getresponse()
            assert resp.status == 200 and json.loads(resp.read()) == {"ok": True}
            conn.close()
            srv.shutdown()
        store.flush()
        assert m_dism["dropped"] is True
        assert not delivery.pending("T_DISM")
        # Dropped finished remoteWait message must not block cloud.set_cloud.
        with store.lock:
            err = cloud.set_cloud("T_DISM", False)
        assert err != "waiting for remote turn", err
    """)


def test_runs_to_cloud_pops_before_finishing_message(tmp_path):
    _run_isolated(tmp_path, """
        import json
        import subprocess
        import sys
        from board import config, runs, store

        # Spawn and reap a real short-lived subprocess so we have a genuinely dead PID (no mocks).
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait(timeout=10)
        dead_pid = dead.pid

        t = {
            "id": "T_MOVE", "driver": "board", "engine": "claude",
            "cloud": True, "cloudProvider": "claude",
            "run": "running", "runId": "r1", "status": "working", "cwd": str(config.DATA),
            "pid": dead_pid, "hold": {"why": "test", "by": "user", "stop": True},
        }
        msg = {
            "id": "m_move", "thread": "T_MOVE", "state": "running",
            "text": "Continue in cloud", "toCloud": True,
        }
        store.state.update(threads={"T_MOVE": t}, messages=[msg], permissions=[])
        store.flush()

        log_path = config.LOGS / "T_MOVE-r1.jsonl"
        log_path.write_text(json.dumps({"type": "result", "result": "Moved thread to cloud."}) + "\\n", encoding="utf-8")

        runs._read_run("T_MOVE", msg, dead_pid, log_path, runs.RunActivity(), runs.steer.ReplyWatch())
        store.flush()

        assert msg["state"] == "answered"
        assert "toCloud" not in msg
        queued = [m for m in store.state["messages"] if m["thread"] == "T_MOVE" and m["state"] == "queued"]
        assert len(queued) == 1 and queued[0]["text"] == "Continue in cloud" and queued[0]["now"] is True

        # Edge case: already-committed finished message that still carries toCloud must not fail strict flush.
        m_done = {
            "id": "m_already_done", "thread": "T_MOVE", "state": "failed",
            "text": "Already finished", "answer": "failed earlier",
            "answeredAt": "2026-01-01T00:00:00Z", "toCloud": True,
        }
        store.state["messages"].append(m_done)
        t.update(run="running", runId="r2", pid=dead_pid)
        store.flush()
        log_path2 = config.LOGS / "T_MOVE-r2.jsonl"
        log_path2.write_text(json.dumps({"type": "result", "result": "Replay result."}) + "\\n", encoding="utf-8")
        runs._read_run("T_MOVE", m_done, dead_pid, log_path2, runs.RunActivity(), runs.steer.ReplyWatch())
        store.flush()
        reloaded = store.load()["messages"]
        assert any(m["id"] == "m_already_done" and m["toCloud"] is True for m in reloaded)
        assert any(m.get("supersedes") == "m_already_done" and m["state"] == "answered" for m in reloaded)
    """)


def test_owner_access_uses_native_acl_and_resolved_folder_cache(tmp_path):
    folder_a = tmp_path / "work-a"
    folder_b = tmp_path / "work-b"
    folder_a.mkdir()
    folder_b.mkdir()
    link_a = tmp_path / "link-to-a"
    try:
        link_a.symlink_to(folder_a, target_is_directory=True)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            import _winapi
            _winapi.CreateJunction(str(folder_a), str(link_a))
        else:
            raise
    _run_isolated(tmp_path / "data", f"""
        import os
        import pathlib
        import subprocess
        from board import agents
        folder_a = {str(folder_a)!r}
        link_a = {str(link_a)!r}
        folder_b = {str(folder_b)!r}
        sid = agents.user_sid()
        assert agents.owner_access(folder_a, sid=sid)
        assert agents.owner_access(link_a, sid=sid)
        assert agents.owner_access(folder_b, sid=sid)
        for folder in (folder_a, link_a, folder_b):
            target = pathlib.Path(folder) / "owner-written.txt"
            target.write_text("actual owner access", encoding="utf-8")
            assert target.read_text(encoding="utf-8") == "actual owner access"
        if os.name == "nt":
            assert sid, "native Windows SID lookup failed"
            elevated = agents._is_elevated_admin()
            keys = {{(os.path.normcase(str(pathlib.Path(f).resolve())), sid, elevated) for f in (folder_a, folder_b)}}
            assert set(agents._OWNER_ACCESS_CACHE) == keys, (agents._OWNER_ACCESS_CACHE, keys)
            for folder in (folder_a, folder_b):
                acl = subprocess.run(["icacls", folder], capture_output=True, text=True, check=True).stdout
                assert acl.strip(), "real ACL inspection returned no entries"
        else:
            assert sid == ""
            assert agents._OWNER_ACCESS_CACHE == {{}}
    """)


def test_cleanup_real_git_filter_does_not_hold_store_lock(tmp_path):
    # A legitimate clean filter blocks the real git status subprocess. It echoes
    # the tracked bytes unchanged after release; git itself is never substituted.
    repo = tmp_path / "repo"
    repo.mkdir()
    tree = tmp_path / "board-testrun-abcdefgh"
    started = tmp_path / "filter-started"
    release = tmp_path / "filter-release"
    release.touch()
    script = tmp_path / "clean_filter.py"
    script.write_text(
        "import pathlib,sys,time\n"
        f"started=pathlib.Path({str(started)!r}); release=pathlib.Path({str(release)!r})\n"
        "started.touch()\n"
        "deadline=time.monotonic()+30\n"
        "while not release.exists():\n"
        "    if time.monotonic()>deadline: raise TimeoutError('clean filter was not released')\n"
        "    time.sleep(.02)\n"
        "sys.stdout.buffer.write(sys.stdin.buffer.read())\n", encoding="utf-8")
    _run_isolated(tmp_path / "data", f'''
        import pathlib,shlex,subprocess,sys,threading,time
        from board import cleanup,config,store
        config.HERE = pathlib.Path({str(repo)!r})
        tree = pathlib.Path({str(tree)!r})
        started = pathlib.Path({str(started)!r})
        release = pathlib.Path({str(release)!r})
        def git(*args):
            return subprocess.run(["git", *config.GIT_SAFE, "-C", str(config.HERE), *args],
                                  capture_output=True, text=True, timeout=40, check=True)
        git("init", "-b", "main")
        git("config", "user.name", "Board")
        git("config", "user.email", "test@example.invalid")
        git("config", "filter.stall.clean", shlex.quote(sys.executable.replace("\\\\", "/")) + " " +
            shlex.quote({str(script)!r}.replace("\\\\", "/")))
        (config.HERE / ".gitattributes").write_text("payload.txt filter=stall\\n", encoding="utf-8")
        (config.HERE / "payload.txt").write_text("unchanged\\n", encoding="utf-8")
        git("add", ".")
        git("commit", "-m", "real filtered file")
        git("worktree", "add", "-b", "wt-lock-test", str(tree))
        # Change stat data without changing filtered bytes, forcing a real clean.
        time.sleep(1.1)
        (tree / "payload.txt").write_text("unchanged\\n", encoding="utf-8")
        started.unlink(missing_ok=True)
        release.unlink()
        result = []
        errors = []
        def remove():
            try:
                result.append(cleanup._remove(tree, 42))
            except BaseException as exc:
                errors.append(exc)
        worker = threading.Thread(target=remove)
        worker.start()
        try:
            deadline = time.monotonic()+15
            while not started.exists() and worker.is_alive() and time.monotonic()<deadline:
                time.sleep(.02)
            assert started.exists(), ("real git filter did not start", result, errors)
            assert worker.is_alive()
            acquired = store.lock.acquire(timeout=1)
            try:
                assert acquired, "real git I/O holds store.lock"
            finally:
                if acquired: store.lock.release()
        finally:
            release.touch()
            worker.join(timeout=40)
        assert not worker.is_alive()
        assert not errors, errors
        assert result == [42], result
        assert not tree.exists()
        assert "wt-lock-test" not in git("worktree", "list").stdout
    ''')


def test_orch_watches_coordination_and_health_visibility(tmp_path):
    _run_isolated(tmp_path, """
        import http.client
        import json
        import threading
        import time
        from http.server import ThreadingHTTPServer
        from board import config, orch, web

        stall_started = threading.Event()
        stall_release = threading.Event()
        fast_runs = []
        stall_runs = []

        def slow_watch():
            stall_runs.append(1)
            stall_started.set()
            stall_release.wait(timeout=5.0)

        def fast_watch():
            fast_runs.append(time.monotonic())

        def flaky_watch():
            raise RuntimeError("gh api timeout")

        try:
            # Round 1: slow_watch stalls, but fast_watch and flaky_watch finish immediately.
            threads1 = orch.dispatch_watches([slow_watch, fast_watch, flaky_watch])
            assert stall_started.wait(timeout=2.0)
            for t in threads1:
                if "slow_watch" not in t.name:
                    t.join(timeout=2.0)
                    assert not t.is_alive()
            assert len(fast_runs) == 1

            # Round 2 while slow_watch is STILL stalled: slow_watch is skipped (single-flight), siblings still run!
            threads2 = orch.dispatch_watches([slow_watch, fast_watch, flaky_watch])
            for t in threads2:
                t.join(timeout=2.0)
                assert not t.is_alive()
            assert len(fast_runs) == 2
            assert len(stall_runs) == 1

            health = orch.watch_health()
            slow_key = next(k for k in health if k.endswith("slow_watch"))
            fast_key = next(k for k in health if k.endswith("fast_watch"))
            flaky_key = next(k for k in health if k.endswith("flaky_watch"))

            assert health[slow_key]["inFlight"] is True
            assert health[slow_key]["skippedOverlaps"] == 1
            assert health[fast_key]["consecutiveFailures"] == 0
            assert health[fast_key]["lastError"] == ""
            assert health[fast_key]["lastRunAt"]
            assert isinstance(health[fast_key]["durationMs"], int) and health[fast_key]["durationMs"] >= 0
            assert health[flaky_key]["consecutiveFailures"] == 2
            assert "gh api timeout" in health[flaky_key]["lastError"]
            assert health[flaky_key]["lastRunAt"]

            # Expose watch health over real HTTP GET /api/update.
            with ThreadingHTTPServer(("127.0.0.1", 0), web.H) as srv:
                threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
                host = f"127.0.0.1:{config.PORT}"
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
                conn.request("GET", "/api/update", headers={
                    "Host": host, "Cookie": f"{web.COOKIE}={config.SESSION}",
                })
                resp = conn.getresponse()
                assert resp.status == 200
                payload = json.loads(resp.read())
                conn.close()
                srv.shutdown()
            assert payload["watches"][flaky_key]["consecutiveFailures"] == 2
            assert payload["watches"][slow_key]["inFlight"] is True

            # Release slow_watch and confirm completion updates lastRunAt / durationMs / inFlight.
            stall_release.set()
            for t in threads1:
                t.join(timeout=2.0)
                assert not t.is_alive()
            after = orch.watch_health()
            assert after[slow_key]["inFlight"] is False
            assert after[slow_key]["lastRunAt"]
            assert after[slow_key]["durationMs"] >= 0
            assert after[slow_key]["consecutiveFailures"] == 0
            assert after[slow_key]["lastError"] == ""
        finally:
            stall_release.set()
    """)
