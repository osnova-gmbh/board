"""Zero-mock integration tests for board/watchdog.py structural reliability watchdog.

Exercises all four single-purpose invariant checkers with real SQLite SqliteBoardStore,
real git repositories, real background threads, real HTTP server (web.H), and real
subprocess fixtures (gh CLI, codex-exec --board-observe, and sibling board processes).
"""
from __future__ import annotations

import json
import os
import pathlib
import stat
import subprocess
import sys
import textwrap

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEAD_PID = 2 ** 30 + 91


def _run_isolated(
    data: pathlib.Path,
    code: str,
    *,
    extra_env: dict[str, str] | None = None,
    settings: dict[str, object] | None = None,
    timeout: int = 60,
) -> subprocess.CompletedProcess[str]:
    data.mkdir(parents=True, exist_ok=True)
    cfg = data / "board-settings.json"
    if settings is not None:
        cfg.write_text(json.dumps(settings), encoding="utf-8")
    elif not cfg.exists():
        cfg.write_text("{}", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    env.update(
        BOARD_DATA=str(data),
        BOARD_SETTINGS=str(cfg),
        BOARD_CANARY="0",
        BOARD_NO_BROWSER="1",
    )
    if extra_env:
        env.update(extra_env)
    script = f"import sys; sys.path.insert(0, {str(ROOT)!r})\n" + textwrap.dedent(code)
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    assert proc.returncode == 0, f"isolated run exited {proc.returncode}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return proc


def _make_gh_fixture(bin_dir: pathlib.Path, script_body: str) -> pathlib.Path:
    """Create a real executable `gh` CLI shim on PATH (POSIX script or Windows .cmd wrapper)."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    helper = bin_dir / "gh_fixture.py"
    helper.write_text(textwrap.dedent(script_body), encoding="utf-8")
    if sys.platform == "win32":
        wrapper = bin_dir / "gh.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" -I "{helper}" %*\r\n', encoding="utf-8")
        return wrapper
    wrapper = bin_dir / "gh"
    wrapper.write_text(f"#!{sys.executable}\nimport runpy, sys\nrunpy.run_path({str(helper)!r}, run_name='__main__')\n", encoding="utf-8")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return wrapper


def _init_git_repo(repo_dir: pathlib.Path, remote_url: str) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo_dir, check=True, timeout=15)
    subprocess.run(["git", "remote", "add", "origin", remote_url], cwd=repo_dir, check=True, timeout=15)


def test_pr_recovery_seeds_dispatches_prunes_reconciles_trunk_and_releases_lock(tmp_path: pathlib.Path) -> None:
    """Invariant 1: active-repo conflicted PR recovery, deleted-thread pruning, stale Trunk reconciliation,
    and proof that store.lock is NOT held while the real `gh` subprocess runs."""
    data = tmp_path / "data"
    repo_dir = tmp_path / "workrepo"
    bin_dir = tmp_path / "bin"
    gh_gate = tmp_path / "gh-entered.flag"
    gh_release = tmp_path / "gh-release.flag"
    _init_git_repo(repo_dir, "https://github.com/osnova-gmbh/watchdog-demo.git")

    head_conflict = "1" * 40
    head_merged = "2" * 40
    _make_gh_fixture(
        bin_dir,
        f"""
        import json, pathlib, sys, time

        args = sys.argv[1:]
        if args[:2] == ["api", "rate_limit"]:
            print(json.dumps({{"resources": {{"core": {{"remaining": 4500, "limit": 5000, "reset": int(time.time()) + 3600}},
                                             "graphql": {{"remaining": 4500, "limit": 5000, "reset": int(time.time()) + 3600}}}}}}))
            raise SystemExit(0)

        if args[:2] == ["pr", "view"]:
            pr_num = args[2]
            if pr_num == "41":
                pathlib.Path({str(gh_gate)!r}).write_text("entered", encoding="utf-8")
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline and not pathlib.Path({str(gh_release)!r}).exists():
                    time.sleep(0.02)
                print(json.dumps({{
                    "number": 41,
                    "state": "OPEN",
                    "headRefOid": {head_conflict!r},
                    "headRefName": "feat/t1",
                    "baseRefName": "main",
                    "isCrossRepository": False,
                    "isDraft": False,
                    "mergeable": "CONFLICTING",
                    "mergeStateStatus": "DIRTY",
                    "statusCheckRollup": [{{"name": "tests", "conclusion": "SUCCESS"}}],
                }}))
                raise SystemExit(0)
            if pr_num == "42":
                print(json.dumps({{
                    "number": 42,
                    "state": "MERGED",
                    "headRefOid": {head_merged!r},
                    "headRefName": "feat/t2",
                    "url": "https://github.com/osnova-gmbh/watchdog-demo/pull/42",
                    "mergedAt": "2026-12-16T10:00:00Z",
                    "mergeCommit": {{"oid": "3" * 40}},
                    "comments": [],
                    "statusCheckRollup": [],
                }}))
                raise SystemExit(0)
        raise SystemExit(1)
        """,
    )

    extra_env = {
        "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
        "WD_REPO_DIR": str(repo_dir),
        "WD_HEAD_CONFLICT": head_conflict,
        "WD_HEAD_MERGED": head_merged,
        "WD_GH_GATE": str(gh_gate),
        "WD_GH_RELEASE": str(gh_release),
    }
    _run_isolated(
        data,
        """
        import json, os, pathlib, subprocess, sys, threading, time
        from tests.claim_github import install
        install()
        from board import config, ownbranches, pr_recovery, store, trunk_webhooks, watchdog
        from board.db import SqliteBoardStore

        repo_dir = os.environ["WD_REPO_DIR"]
        head_conflict = os.environ["WD_HEAD_CONFLICT"]
        head_merged = os.environ["WD_HEAD_MERGED"]
        gh_gate = pathlib.Path(os.environ["WD_GH_GATE"])
        gh_release = pathlib.Path(os.environ["WD_GH_RELEASE"])

        repo = "osnova-gmbh/watchdog-demo"
        now = time.time()
        old_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3600))
        store.state.clear()
        store.state.update(
            threads={
                "ORCH": {"id": "ORCH", "title": "orch", "status": "done", "run": "idle", "driver": "board"},
                "T1": {"id": "T1", "title": "conflicted pr", "cwd": repo_dir, "driver": "board",
                       "cloud": True, "cloudProvider": "codex", "engine": "codex",
                       "status": "need", "run": "idle", "updated": old_iso,
                       "done": "Opened https://github.com/osnova-gmbh/watchdog-demo/pull/41"},
                "T2": {"id": "T2", "title": "merged trunk pr", "cwd": repo_dir, "driver": "board",
                       "status": "need", "run": "idle", "updated": old_iso,
                       "trunkQueue": {"repo": repo, "pr": 42, "branch": "feat/t2", "head": head_merged,
                                      "state": "queued", "updatedAt": old_iso},
                       "parked": {"on": "outside", "why": trunk_webhooks.TRUNK_PARK_WHY, "note": "queued"}},
            },
            messages=[
                {"id": "m-t1", "thread": "T1", "state": "answered", "at": old_iso, "answeredAt": old_iso,
                 "answer": "Opened https://github.com/osnova-gmbh/watchdog-demo/pull/41"},
            ],
            permissions=[],
            trunkWebhooks={
                "deliveries": {},
                "prEvents": {},
                "tracked": {
                    f"{repo}#42": {"repo": repo, "pr": 42, "thread": "T2", "head": head_merged,
                                   "state": "queued", "updatedAt": old_iso},
                },
            },
        )
        holder = subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
        store.state["threads"]["HOLD_CODEX"] = {
            "id": "HOLD_CODEX", "driver": "board", "status": "working", "run": "running",
            "cloud": True, "cloudProvider": "codex", "engine": "codex",
        }
        store.procs["HOLD_CODEX"] = holder
        try:
            store.flush()
            ownbranches.record("T1", "git switch -c feat/t1")
            ownbranches.record("T2", "git switch -c feat/t2")
            pr_recovery.track(repo, 99, "T_DELETED", "feat/deleted", "main")

            # Verify store.lock is NOT held while check_pr_recovery invokes real `gh`.
            lock_acquired_during_gh = threading.Event()
            result_box = {}

            def run_check():
                result_box["res"] = watchdog.check_pr_recovery(now_s=now)

            worker = threading.Thread(target=run_check, daemon=True)
            worker.start()

            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline and not gh_gate.exists():
                time.sleep(0.02)
            assert gh_gate.exists(), "real gh subprocess was not invoked"

            got_lock = store.lock.acquire(blocking=False)
            if got_lock:
                lock_acquired_during_gh.set()
                store.lock.release()
            gh_release.write_text("go", encoding="utf-8")
            worker.join(timeout=15)
            assert not worker.is_alive(), "check_pr_recovery hung"
            assert lock_acquired_during_gh.is_set(), "store.lock was held during gh subprocess I/O"

            res = result_box["res"]
            assert res["seeded"] >= 1, res
            assert res["pruned"] == 1, res
            assert res["reconciled"] >= 1, res
            assert res["trunkReconciled"] >= 1, res

            with SqliteBoardStore.recovery_database(config.DATA) as db:
                rows = {r["pr"]: dict(r) for r in db.execute("SELECT * FROM prs").fetchall()}
            assert 99 not in rows, rows
            assert 41 in rows and rows[41]["attempts"] == 1, rows

            repairs = [m for m in store.state["messages"] if m["thread"] == "T1" and m.get("repairPr") == 41]
            assert len(repairs) == 1 and head_conflict in repairs[0]["text"], repairs

            receipt, = store.state["threads"]["T1"]["repairClaims"].values()
            assert receipt["scope"] == "41" and receipt["ident"] > 0
            t2 = store.state["threads"]["T2"]
            assert t2["trunkQueue"]["state"] == "merged", t2
            assert "parked" not in t2, t2

            decs = [json.loads(ln) for ln in store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines() if ln.strip()]
            assert any(d.get("decision") == "watchdog-pr-recovery" and d.get("source") == "watchdog" for d in decs), decs
        finally:
            if holder.stdin:
                holder.stdin.close()
            holder.terminate()
            holder.wait(timeout=5)
        """,
        extra_env=extra_env,
        settings={"cloud_runs_max": {"codex": 1}, "trunk_reconcile_minutes": 15},
    )


def test_cloud_observe_recovers_guard_releases_orphan_reconciles_tombstone_and_clears_banner(tmp_path: pathlib.Path) -> None:
    """Invariant 2: real SQLite board.db active cloud guards, legacy migration, orphan guard release
    on done/deleted threads, collected tombstone reconciliation, stale banner cleanup, and lock-free --board-observe."""
    data = tmp_path / "data"
    obs_payload = tmp_path / "observe-response.json"
    obs_gate = tmp_path / "obs-entered.flag"
    obs_release = tmp_path / "obs-release.flag"
    fake_exe = tmp_path / "codex-exec"
    if sys.platform != "win32":
        fake_exe.write_text(
            textwrap.dedent(f"""\
                #!{sys.executable}
                import pathlib, sys, time
                if len(sys.argv) == 2 and sys.argv[1] == "--board-observe":
                    print("board-history-v1")
                    raise SystemExit(0)
                if len(sys.argv) >= 3 and sys.argv[1] == "--board-observe":
                    pathlib.Path({str(obs_gate)!r}).write_text("entered", encoding="utf-8")
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline and not pathlib.Path({str(obs_release)!r}).exists():
                        time.sleep(0.02)
                    print(pathlib.Path({str(obs_payload)!r}).read_text(encoding="utf-8"))
                    raise SystemExit(0)
                raise SystemExit(2)
            """),
            encoding="utf-8",
        )
        fake_exe.chmod(fake_exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    extra_env = {"BOARD_CODEX_CLOUD": str(fake_exe)} if sys.platform != "win32" else {}
    _run_isolated(
        data,
        f"""
        import json, pathlib, sys, threading, time
        from board import cloudturns, config, store, watchdog
        from board.db import SqliteBoardStore

        obs_file = pathlib.Path({str(obs_payload)!r})
        obs_file.write_text(json.dumps({{
            "session": "sess-active",
            "history": [{{
                "turn": {{"id": "turn-99", "status": "completed"}},
                "items": [
                    {{"turnId": "turn-99", "item": {{"type": "agentMessage", "phase": "final_answer",
                                                     "text": "Recovered answer.\\nDONE: fixed\\nLEFT: none\\nNEEDS YOU: nothing"}}}},
                ],
            }}],
        }}), encoding="utf-8")

        base = {{"driver": "board", "cloud": True, "engine": "codex", "cloudProvider": "codex",
                "cwd": str(config.DATA), "run": "idle", "status": "need"}}
        store.state.clear()
        store.state.update(
            threads={{
                "T_ACTIVE": {{**base, "id": "T_ACTIVE", "cloudSid": "sess-active", "runId": "r-active",
                              "needs": cloudturns.WAIT, "cutOff": "m-active"}},
                "T_DONE_ORPHAN": {{**base, "id": "T_DONE_ORPHAN", "status": "done", "runId": "r-done"}},
                "T_TOMB": {{**base, "id": "T_TOMB", "runId": "r-tomb",
                            "needs": "Cloud request already collected/retired"}},
                "T_BANNER": {{**base, "id": "T_BANNER", "runId": "r-banner", "observingCloud": True,
                              "needs": "Observing active Codex Cloud turn. New submissions are blocked."}},
            }},
            messages=[
                {{"id": "m-active", "thread": "T_ACTIVE", "state": "stopped", "text": "finish task",
                  "answer": store.CUT_OFF_ANSWER, "answeredAt": store.now()}},
                {{"id": "m-tomb", "thread": "T_TOMB", "state": "queued", "text": "already abandoned"}},
            ],
            permissions=[],
        )
        store.flush()

        # 1) Active guard in SQLite for T_ACTIVE with dead watcher PID and known turn id.
        g_active = cloudturns.guard("T_ACTIVE")
        cloudturns.claim({{"thread": "T_ACTIVE", "message": "m-active", "run": "r-active",
                           "session": "sess-active", "request_guard": str(g_active)}})
        cloudturns.receipt(g_active, turn="turn-99", watcher_pid={DEAD_PID})

        # 2) Orphaned active guard in SQLite for T_DONE_ORPHAN (status=done, dead watcher PID).
        g_done = cloudturns.guard("T_DONE_ORPHAN")
        cloudturns.claim({{"thread": "T_DONE_ORPHAN", "message": "m-done", "run": "r-done",
                           "session": "sess-done", "request_guard": str(g_done)}})
        cloudturns.receipt(g_done, watcher_pid={DEAD_PID})

        # 3) Abandoned tombstone in SQLite for T_TOMB's queued message m-tomb.
        g_tomb = cloudturns.guard("T_TOMB")
        repo = store.board_store()
        assert isinstance(repo, SqliteBoardStore)
        repo.import_legacy_cloud_runs([{{
            "id": f"msg:{{g_tomb.name}}-{{cloudturns._hash('m-tomb')}}",
            "thread_id": "T_TOMB", "thread_hash": g_tomb.name,
            "run_id": "r-tomb", "message_id": "m-tomb", "kind": "message",
            "state": "abandoned", "provider": "codex",
            "created_at": store.now(), "updated_at": store.now(), "released_at": store.now(),
            "payload_json": json.dumps({{"thread": "T_TOMB", "message": "m-tomb", "run": "r-tomb",
                                         "provider": "codex", "status": "abandoned"}}),
        }}])

        if sys.platform != "win32":
            lock_free = threading.Event()
            res_box = {{}}

            def run_obs():
                res_box["res"] = watchdog.check_cloud_observe()

            t = threading.Thread(target=run_obs, daemon=True)
            t.start()
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline and not pathlib.Path({str(obs_gate)!r}).exists():
                time.sleep(0.02)
            assert pathlib.Path({str(obs_gate)!r}).exists(), "codex-exec --board-observe subprocess was not invoked"
            if store.lock.acquire(blocking=False):
                lock_free.set()
                store.lock.release()
            pathlib.Path({str(obs_release)!r}).write_text("go", encoding="utf-8")
            t.join(timeout=15)
            assert not t.is_alive()
            assert lock_free.is_set(), "store.lock was held during --board-observe subprocess"
            res = res_box["res"]
            assert res["observed"] >= 1, res
            assert not cloudturns.has_guard("T_ACTIVE"), "T_ACTIVE guard should be completed and released"
            m_act = next(m for m in store.state["messages"] if m["thread"] == "T_ACTIVE" and m["state"] == "answered")
            assert "Recovered answer." in m_act["answer"], m_act
        else:
            res = watchdog.check_cloud_observe(exe="")

        assert res["releasedOrphanGuards"] == 1, res
        assert not cloudturns.has_guard("T_DONE_ORPHAN"), "orphan guard on done thread must be released"
        assert res["tombstonesReconciled"] >= 1, res
        m_tomb = next(m for m in store.state["messages"] if m["id"] == "m-tomb")
        assert m_tomb["state"] == "stopped" and m_tomb.get("remoteAbandoned") is True, m_tomb
        t_banner = store.state["threads"]["T_BANNER"]
        assert not t_banner.get("observingCloud") and t_banner["needs"] == "", t_banner

        decs = [json.loads(ln) for ln in store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert any(d.get("decision") == "watchdog-cloud-guard-released" and d.get("thread") == "T_DONE_ORPHAN" for d in decs), decs
        assert any(d.get("decision") == "watchdog-cloud-observe" and d.get("thread") == "T_BANNER" for d in decs), decs
        """,
        extra_env=extra_env,
    )


@pytest.mark.skipif(sys.platform == "win32", reason="observer fixture uses a POSIX shebang and inherited pipe")
@pytest.mark.parametrize(("holder", "collector", "tombstone"), [
    ("user", "worker", False),
    ("orchestrator", "watchdog", True),
])
def test_held_cloud_observe_collects_exact_history_and_defers_followup(
    tmp_path: pathlib.Path, holder: str, collector: str, tombstone: bool,
) -> None:
    data = tmp_path / "data"
    response = tmp_path / "history.json"
    client = tmp_path / "codex-exec"
    client.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import pathlib, sys
        assert sys.stdin.read() == ""
        assert sys.argv[1] == "--board-observe"
        print("board-history-v1" if len(sys.argv) == 2 else pathlib.Path({str(response)!r}).read_text())
    """), encoding="utf-8")
    client.chmod(0o755)
    env = {"BOARD_CODEX_CLOUD": str(client)}
    settings = {"agents": "codex"}
    expire_guards = "UPDATE runs SET created_at='2020-01-01T00:00:00Z' WHERE kind='guard'"
    report = ("MERGE REQUEST: sample/project#12 " if tombstone else
              "WINDOWS VERIFY REQUEST: sample/project@feature ") + "1" * 40
    _run_isolated(data, f"""
        import json, os, pathlib, sqlite3, time
        from board import cloudobserve, cloudturns, config, holds, runs, store, watchdog

        stdin_read, stdin_write = os.pipe()
        os.dup2(stdin_read, 0)
        os.close(stdin_read)
        # Retain the pipe writer so an observer inheriting stdin waits indefinitely.
        tid = "T_HELD"
        worktree = config.DATA / "missing-worktree"
        t = store.state["threads"][tid] = dict(id=tid, driver="board", cloud=True, cloudProvider="codex",
            engine="codex", run="idle", runId="run-held", status="need", cwd=str(worktree),
            cloudSid="native", title="held cloud recovery")
        msg = dict(id="original", thread=tid, state="queued", text="Finish the outstanding work",
                   principal="user", at="2020-01-01T00:00:00Z")
        queued = dict(msg, id="next", text="A different instruction")
        store.state["messages"].extend([msg, queued])
        holds.put(tid, t, "wait for release", {holder!r}, stop={not tombstone!r})
        hold_fields = {{key: t[key] for key in ("hold", "options", "status")}}
        t.update(needs=cloudturns.WAIT, observingCloud=True)
        path = cloudturns.claim(dict(thread=tid, message="original", run="run-held", session="native",
                                     request_guard=str(cloudturns.guard(tid))))
        cloudturns.receipt(path, client_message="exact-client", watcher_pid={DEAD_PID})
        if {tombstone!r}:
            cloudturns.completed(path)

        def sweep():
            if {collector!r} == "worker":
                assert cloudobserve._busy.acquire(False)
                cloudobserve.worker()
            else:
                watchdog.check_cloud_observe()

        def history(session, client_id, status):
            pathlib.Path({str(response)!r}).write_text(json.dumps({{
                "session": session, "history": [{{
                    "turn": {{"id": "turn", "status": status}},
                    "items": [
                        {{"turnId": "turn", "item": {{"type": "userMessage", "clientId": client_id, "text": msg["text"]}}}},
                        {{"turnId": "turn", "item": {{"type": "agentMessage", "phase": "final_answer", "text": {report!r}}}}},
                    ],
                }}],
            }}), encoding="utf-8")
            sweep()

        for session, client_id, status in [("native", "other", "completed"),
                                            ("other", "exact-client", "completed"),
                                            ("native", "exact-client", "inProgress")]:
            history(session, client_id, status)
            assert msg["state"] == "queued", msg
            assert cloudturns.has_guard(tid) == {not tombstone!r}
            assert t["needs"] == cloudturns.WAIT and t["observingCloud"]
        history("native", "exact-client", "completed")
        assert msg["state"] == "answered" and msg["observedRun"] == "run-held", msg
        assert cloudturns.collected_receipt(tid, "original")["status"] == "completed"
        assert not cloudturns.has_guard(tid)
        for key, value in hold_fields.items():
            assert t[key] == value, t
        assert t["needs"] == "" and not t.get("observingCloud")
        assert t["cloudObservedPending"] == msg["id"]
        assert not msg.get("winVerifyAsked") and not msg.get("mergeAsked") and not msg.get("summarizing")
        runs.start_run(tid, queued)
        assert not runs.stranded(time.time() + 60)
        assert queued["state"] == "queued" and tid not in store.procs

        if not {tombstone!r}:
            for other, session, status in [("no-session", "", "unknown"), ("refused", "native", "refused-active")]:
                row = store.state["threads"][other] = dict(t, id=other, runId=other, cloudSid=session)
                row.pop("cloudObservedPending")
                item = dict(queued, thread=other, id=other, remoteWait=time.time())
                store.state["messages"].append(item)
                guard = cloudturns.claim(dict(thread=other, run=other, session=session, message=other,
                    request_guard=str(cloudturns.guard(other))))
                cloudturns.receipt(guard, status=status, watcher_pid={DEAD_PID})
            with sqlite3.connect(config.DATA / "board.db") as db:
                db.execute({expire_guards!r})
            sweep()
            assert cloudturns.has_guard("no-session") and cloudturns.has_guard("refused")
            assert item["state"] == "queued" and item["remoteWait"]
        store.flush()
        os.close(stdin_write)
    """, extra_env=env, settings=settings, timeout=25)

    _run_isolated(data, f"""
        import pathlib, time
        from board import config, holds, store, watchdog
        tid = "T_HELD"
        t = store.state["threads"][tid]
        msg = next(m for m in store.state["messages"] if m["id"] == "original")
        watchdog.check_cloud_observe(exe="")
        assert t["cloudObservedPending"] == msg["id"]
        assert not msg.get("winVerifyAsked") and not msg.get("mergeAsked")
        with store.lock:
            holds.lift(t, {holder!r})
            # Keep the real test follow-up receipt from starting an unrelated cloud run.
            t["startWhen"] = {{"kind": "test", "state": "waiting"}}
        for _ in range(3):
            watchdog.check_cloud_observe(exe="")
        assert "cloudObservedPending" not in t
        marker = {"'mergeAsked'" if tombstone else "'winVerifyAsked'"}
        assert msg[marker] is True, msg
        receipt = config.DATA / "win-verify" / f"{{tid}}.jsonl"
        deadline = time.monotonic() + 5.0
        if {tombstone!r}:
            while not t.get("mergeRefusals") and time.monotonic() < deadline:
                time.sleep(0.02)
            assert len(t["mergeRefusals"]) == 1, t
        else:
            while not t.get("winVerify") and time.monotonic() < deadline:
                time.sleep(0.02)
            assert len(receipt.read_text(encoding="utf-8").splitlines()) == 1
        store.flush()
        assert next(m for m in store.board_store().read_state()["messages"] if m["id"] == "original")[marker]
    """, settings=settings)


_OBSERVER_SETUP = """
    import json, os, pathlib, subprocess, sys, threading, time
    from board import cloudobserve, cloudturns, config, holds, store

    tid = "T_OBS"
    t = store.state["threads"][tid] = dict(id=tid, driver="board", cloud=True, cloudProvider="codex",
        engine="codex", run="idle", runId="run-obs", status="need", cwd=str(WORKDIR),
        cloudSid="native", title="cloud observer")
    msg = dict(id="original", thread=tid, state="queued", text="Finish the outstanding work",
               principal="user", at="2020-01-01T00:00:00Z")
    store.state["messages"].append(msg)
    if HOLD:
        holds.put(tid, t, "wait for release", "user", stop=True)
    t.update(needs=cloudturns.WAIT, observingCloud=True)
    path = cloudturns.claim(dict(thread=tid, message="original", run="run-obs", session="native",
                                 request_guard=str(cloudturns.guard(tid))))
    cloudturns.receipt(path, client_message="exact-client", watcher_pid=DEAD_PID)
    pathlib.Path(RESPONSE).write_text(json.dumps({"session": "native", "history": [{
        "turn": {"id": "turn", "status": "completed"},
        "items": [
            {"turnId": "turn", "item": {"type": "userMessage", "clientId": "exact-client", "text": msg["text"]}},
            {"turnId": "turn", "item": {"type": "agentMessage", "phase": "final_answer", "text": "all done"}},
        ],
    }]}), encoding="utf-8")
"""


def _observer_code(work: pathlib.Path, response: pathlib.Path, hold: bool, body: str) -> str:
    header = f"WORKDIR, HOLD, RESPONSE, DEAD_PID = {str(work)!r}, {hold!r}, {str(response)!r}, {DEAD_PID}\n"
    return header + textwrap.dedent(_OBSERVER_SETUP) + textwrap.dedent(body)


def _observer_client(path: pathlib.Path, response: pathlib.Path, *, wait_for: pathlib.Path | None = None,
                     started: pathlib.Path | None = None) -> None:
    path.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import pathlib, sys, time
        assert sys.argv[1] == "--board-observe"
        assert sys.stdin.read() == ""
        if len(sys.argv) == 2:
            print("board-history-v1")
            raise SystemExit
        if {str(started)!r} != "None":
            pathlib.Path({str(started)!r}).write_text("probing")
        while {str(wait_for)!r} != "None" and not pathlib.Path({str(wait_for)!r}).exists():
            time.sleep(0.02)
        print(pathlib.Path({str(response)!r}).read_text())
    """), encoding="utf-8")
    path.chmod(0o755)


@pytest.mark.skipif(sys.platform == "win32", reason="observer fixture uses a POSIX shebang and inherited pipe")
def test_cloud_observe_closes_stdin_for_an_unheld_request_in_a_valid_folder(tmp_path: pathlib.Path) -> None:
    """The reported hang by itself: no hold, an existing working folder. The observer blocks until stdin ends."""
    response = tmp_path / "history.json"
    client = tmp_path / "codex-exec"
    work = tmp_path / "work"
    work.mkdir()
    _observer_client(client, response)
    _run_isolated(tmp_path / "data", _observer_code(work, response, False, f"""
        stdin_read, stdin_write = os.pipe()
        os.dup2(stdin_read, 0)
        os.close(stdin_read)
        # The writer stays open: an observer that inherits stdin never sees end of input.
        cloudobserve.observe(tid, {str(client)!r})
        assert msg["state"] == "answered" and msg["answer"] == "all done", msg
        os.close(stdin_write)
    """), extra_env={"BOARD_CODEX_CLOUD": str(client)}, settings={"agents": "codex"}, timeout=25)


@pytest.mark.skipif(sys.platform == "win32", reason="observer fixture uses a POSIX shebang")
@pytest.mark.parametrize("hold", [False, True])
def test_cloud_observe_drops_history_when_a_run_starts_during_the_probe(tmp_path: pathlib.Path, hold: bool) -> None:
    """The history read happens outside the lock: a run that starts meanwhile keeps its message, banner and guard."""
    response = tmp_path / "history.json"
    started = tmp_path / "started"
    release = tmp_path / "release"
    client = tmp_path / "codex-exec"
    work = tmp_path / "work"
    work.mkdir()
    _observer_client(client, response, wait_for=release, started=started)
    _run_isolated(tmp_path / "data", _observer_code(work, response, hold, f"""
        probe = threading.Thread(target=cloudobserve.observe, args=(tid, {str(client)!r}))
        probe.start()
        deadline = time.monotonic() + 15
        while not pathlib.Path({str(started)!r}).exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pathlib.Path({str(started)!r}).exists(), "the observer never reached the history read"
        runner = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"])
        try:
            with store.lock:
                store.procs[tid] = runner
                t["run"] = "running"
            pathlib.Path({str(release)!r}).write_text("go")
            probe.join(15)
            assert not probe.is_alive()
            assert msg["state"] == "queued" and "answer" not in msg, msg
            assert t["needs"] == cloudturns.WAIT and t["observingCloud"], t
            assert cloudturns.has_guard(tid)
        finally:
            runner.terminate()
            runner.wait(10)
    """), extra_env={"BOARD_CODEX_CLOUD": str(client)}, settings={"agents": "codex"}, timeout=40)


@pytest.mark.parametrize("outcome", ["completed", "failed", "unmatched-session", "unmatched-turn", "inProgress", "ambiguous"])
def test_cloud_history_keeps_uncertain_requests_and_starts_verified_followup_once(tmp_path: pathlib.Path, outcome: str) -> None:
    """Real SQLite, native-reader subprocess, HTTP and queue: only one exact successful final allows a new launch."""
    sys.path.insert(0, str(ROOT / "tests" / "fixtures" / "continuity"))
    from stand_in import make_python_cli

    response = tmp_path / "history.json"
    submitted = tmp_path / "submitted.jsonl"
    release = tmp_path / "release"
    client_script = tmp_path / "client.py"
    client_script.write_text(textwrap.dedent(f"""\
        import json, pathlib, sys, time
        if sys.argv[1:] == ["--help"]:
            print("--cloud --json")
        elif sys.argv[1] == "--board-observe":
            assert sys.stdin.read() == ""
            if len(sys.argv) == 2:
                print("board-history-v1")
            else:
                assert sys.argv[2:] == ["native", "exact-turn"]
                print(pathlib.Path({str(response)!r}).read_text())
        elif "--cloud" in sys.argv:
            sys.stdin.read()
            with pathlib.Path({str(submitted)!r}).open("a") as out:
                out.write(json.dumps(sys.argv[1:]) + "\\n")
            print(json.dumps({{"type": "thread.started", "thread_id": "native"}}), flush=True)
            deadline = time.monotonic() + 30
            while not pathlib.Path({str(release)!r}).exists() and time.monotonic() < deadline:
                time.sleep(0.02)
        else:
            raise SystemExit("fixture supports only observation and test cloud execution")
    """), encoding="utf-8")
    client = make_python_cli(tmp_path / "bin", client_script, name="codex-exec")
    _run_isolated(tmp_path / "data", f"""
        import http.client, json, pathlib, threading, time
        from http.server import ThreadingHTTPServer
        from board import cloudobserve, cloudturns, config, runs, store, web
        from board.db import SqliteBoardStore

        runs.SWEEP_AFTER = 0  # Exercise the real sweeper immediately, without a wall-clock delay.
        tid = "T_HISTORY"
        t = store.state["threads"][tid] = dict(id=tid, driver="board", cloud=True, cloudProvider="codex",
            engine="codex", cloudSid="native", cloudModel="gpt-6.1-sol", cloudPick="gpt-6.1-sol",
            cloudSessionEnv="", cwd={str(tmp_path)!r}, run="idle", runId="old-run", status="need",
            title="history recovery", needs=cloudturns.WAIT)
        original = dict(id="original", thread=tid, principal="user", state="failed", answer="watcher lost",
                        text="Original task", at=store.now(), summarizing=True)
        followup = dict(id="followup", thread=tid, principal="user", state="queued", text="Queued work", at=store.now())
        store.state["messages"].extend([original, followup])
        store.flush()
        assert isinstance(store.board_store(), SqliteBoardStore)
        path = cloudturns.claim(dict(thread=tid, message="original", run="old-run", session="native",
                                    request_guard=str(cloudturns.guard(tid))))
        cloudturns.receipt(path, turn="exact-turn", client_message="exact-client", watcher_pid={DEAD_PID})
        outcome = {outcome!r}
        turn = "other-turn" if outcome == "unmatched-turn" else "exact-turn"
        status = outcome if outcome in ("failed", "inProgress") else "completed"
        page = dict(turn=dict(id=turn, status=status), items=[dict(turnId=turn,
            item=dict(type="agentMessage", phase="final_answer", text="Recovered result", id="answer-one"))])
        if outcome == "failed":
            page["turn"]["error"] = dict(message="test failure")
            page["items"] = []
        if outcome == "ambiguous":
            page["items"].append(dict(turnId=turn,
                item=dict(type="agentMessage", phase="final_answer", text="Different result", id="answer-two")))
        history = dict(session="other" if outcome == "unmatched-session" else "native", history=[page])
        pathlib.Path({str(response)!r}).write_text(json.dumps(history))

        with ThreadingHTTPServer(("127.0.0.1", 0), web.H) as srv:
            serving = threading.Thread(target=srv.serve_forever, kwargs=dict(poll_interval=0.01), daemon=True)
            serving.start()
            try:
                # The running queue cannot submit anything before matching history is collected.
                assert runs.sweep_queue() == []
                for _ in range(2):
                    cloudobserve.observe(tid, {client!r})
                    runs.sweep_queue()
                if outcome == "completed":
                    deadline = time.monotonic() + 15
                    while not pathlib.Path({str(submitted)!r}).exists() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    assert pathlib.Path({str(submitted)!r}).exists(), (t, followup)
                    for _ in range(2):
                        cloudobserve.observe(tid, {client!r})
                        runs.sweep_queue()
                    assert len(pathlib.Path({str(submitted)!r}).read_text().splitlines()) == 1
                    assert original["state"] == "answered" and original["answer"] == "Recovered result"
                    assert followup["state"] == "running"
                    assert cloudturns.seen(path, "original")
                    saved = store.board_store().read_state()
                    recovered = next(m for m in saved["messages"] if m["id"] == original["id"])
                    assert recovered["observedRun"] == "old-run" and recovered["supersedes"] == "original"
                    assert next(m for m in saved["messages"] if m["id"] == "original")["state"] == "failed"
                    assert cloudturns.get_guard(tid)["message"] == "followup"
                else:
                    assert cloudturns.get_guard(tid)["message"] == "original"
                    assert cloudturns.reason(tid, t, "followup")
                    assert original["state"] == "failed" and original["answer"] == "watcher lost"
                    assert followup["state"] == "queued"
                    assert not pathlib.Path({str(submitted)!r}).exists()
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
                conn.request("GET", "/api/state", headers={{"Host": f"127.0.0.1:{{config.PORT}}",
                    "Cookie": f"{{web.COOKIE}}={{config.SESSION}}"}})
                resp = conn.getresponse()
                assert resp.status == 200
                body = json.loads(resp.read())
                assert body["threads"][tid]["run"] == ("running" if outcome == "completed" else "idle")
                conn.close()
            finally:
                # Finish only this fixture's process, keeping automatic follow-ups paused.
                t["hold"] = dict(by="user", why="test cleanup", stop=True)
                pathlib.Path({str(release)!r}).touch()
                proc = store.procs.get(tid)
                if proc:
                    proc.wait(timeout=15)
                srv.shutdown()
                serving.join(timeout=5)
    """, extra_env={"BOARD_CODEX_CLOUD": client, "BOARD_CODEX": client}, settings={"agents": "codex"}, timeout=60)


def test_delivery_receipts_replays_pending_inbox_runs_backfill_and_clears_orphan_remote_wait(tmp_path: pathlib.Path) -> None:
    """Invariant 3: replays uncollected pending SQLite inbox receipts, runs runtime delivery.backfill(),
    clears orphaned remoteWait markers when no cloud guard exists, and persists to board.db."""
    data = tmp_path / "data"
    _run_isolated(
        data,
        """
        import json, time
        from board import cloudturns, config, delivery, store, watchdog
        from board.db import SqliteBoardStore

        now = time.time()
        old_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 600))
        store.state.clear()
        store.state.update(
            threads={
                # T_INBOX has a settled-admission pending inbox receipt whose message is missing from store.state.
                "T_INBOX": {"id": "T_INBOX", "title": "inbox recovery", "driver": "board",
                            "status": "need", "run": "idle", "updated": old_iso,
                            "hold": {"by": "user", "why": "prevent cli launch", "stop": True}},
                # T_UNDEL has a failed owner instruction with 'active turn' that backfill should surface.
                "T_UNDEL": {"id": "T_UNDEL", "title": "undelivered", "driver": "board",
                            "status": "done", "run": "idle", "updated": old_iso},
                # T_ORPHAN_RW has a queued message with stale remoteWait > 120s and NO active cloud guard.
                "T_ORPHAN_RW": {"id": "T_ORPHAN_RW", "title": "orphan remote wait", "driver": "board",
                                "cloud": True, "engine": "codex", "cloudProvider": "codex",
                                "status": "working", "run": "idle", "updated": old_iso,
                                "needs": delivery.WAIT, "slotWait": {"reason": "keep-queued"}},
                # T_GUARDED_RW has a stale remoteWait WITH a real active guard: must NOT be cleared.
                "T_GUARDED_RW": {"id": "T_GUARDED_RW", "title": "guarded remote wait", "driver": "board",
                                 "cloud": True, "engine": "codex", "cloudProvider": "codex",
                                 "status": "working", "run": "idle", "updated": old_iso,
                                 "needs": delivery.WAIT},
            },
            messages=[
                {"id": "m-undel", "thread": "T_UNDEL", "principal": "user", "state": "failed",
                 "text": "please deploy staging", "answer": "Error: remote thread already has an active turn",
                 "at": old_iso, "answeredAt": old_iso},
                {"id": "m-orphan-rw", "thread": "T_ORPHAN_RW", "principal": "user", "state": "queued",
                 "text": "continue after guard gone", "at": old_iso, "remoteWait": now - 300.0,
                 "blockingTurn": "turn-old", "alerted": True},
                {"id": "m-guarded-rw", "thread": "T_GUARDED_RW", "principal": "user", "state": "queued",
                 "text": "still guarded", "at": old_iso, "remoteWait": now - 300.0},
            ],
            permissions=[],
        )
        store.flush()

        # Real active guard for T_GUARDED_RW.
        g_ok = cloudturns.guard("T_GUARDED_RW")
        cloudturns.claim({"thread": "T_GUARDED_RW", "message": "m-guarded-rw", "run": "r-guarded",
                          "session": "sess-g", "request_guard": str(g_ok)})

        # Real SQLite pending inbox recovery entry for T_INBOX (never added to in-memory store.state).
        repo = store.board_store()
        assert isinstance(repo, SqliteBoardStore)
        seq = repo.reserve("http", "user", "send", "idem-watchdog-1", {"thread": "T_INBOX"}, 10, 100)
        assert isinstance(seq, int)
        entry = {
            "message": {"id": "m-inbox-1", "thread": "T_INBOX", "principal": "user", "state": "queued",
                        "text": "replayed owner message", "at": old_iso},
            "set": {"updated": old_iso},
            "remove": [],
        }
        repo.enqueue(seq, entry, {"ok": True, "id": "m-inbox-1"})
        repo.finish(seq, {"ok": True, "id": "m-inbox-1"})
        assert len(repo.pending_recovery_entries()) == 1

        res = watchdog.check_delivery_receipts(now_s=now)
        assert res["replayedReceipts"] == 1, res
        assert res["backfillChanged"] == 1, res
        assert res["orphanRemoteWaitsCleared"] == 1, res

        # Flush to board.db and verify persistence + inbox recovery_json cleared.
        store.flush()
        saved = repo.read_state()
        assert saved is not None
        assert any(m["id"] == "m-inbox-1" and m["thread"] == "T_INBOX" for m in saved["messages"])
        assert repo.pending_recovery_entries() == [], "replayed inbox recovery_json should be cleared after flush"

        t_undel = saved["threads"]["T_UNDEL"]
        assert t_undel["status"] == "need" and t_undel.get("undelivered") == ["m-undel"], t_undel
        assert "Undelivered instruction" in t_undel["needs"], t_undel

        m_orp = next(m for m in saved["messages"] if m["id"] == "m-orphan-rw")
        assert "remoteWait" not in m_orp and "blockingTurn" not in m_orp and "alerted" not in m_orp, m_orp
        assert saved["threads"]["T_ORPHAN_RW"]["needs"] == ""

        m_grd = next(m for m in saved["messages"] if m["id"] == "m-guarded-rw")
        assert m_grd.get("remoteWait"), "guarded remoteWait must remain protected"

        decs = [json.loads(ln) for ln in store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert any(d.get("decision") == "watchdog-delivery-recovered" for d in decs), decs
        assert any(d.get("decision") == "watchdog-remote-wait-cleared" and d.get("thread") == "T_ORPHAN_RW" for d in decs), decs
        """,
    )


def test_stalled_threads_recovers_orphans_resurfaces_3_retry_and_isolates_sibling_board(tmp_path: pathlib.Path) -> None:
    """Invariant 4: recovers dead-PID orphaned runs, resurfaces 3-retry park/outage & 3-round handoffs
    to Needs You, surfaces long-idle phantom working threads, preserves live runs / waitFor / snoozes,
    and NEVER touches or signals a live sibling Staging/Main board process."""
    data = tmp_path / "data"
    sibling_dir = tmp_path / "sibling-staging"
    sibling_data = sibling_dir / "data"
    sibling_data.mkdir(parents=True)
    sibling_ready = tmp_path / "sibling-ready.json"

    # Spawn a real sibling board-like process holding its own sibling-staging/data/board.lock.
    sibling_script = textwrap.dedent(f"""\
        import json, os, pathlib, sys, time
        sys.path.insert(0, {str(ROOT)!r})
        from board import app, peers
        lock = app.lock_data(pathlib.Path({str(sibling_data)!r}))
        assert lock is not None
        pathlib.Path({str(sibling_ready)!r}).write_text(
            json.dumps({{"pid": os.getpid(), "started": peers.started(os.getpid())}}),
            encoding="utf-8",
        )
        try:
            sys.stdin.read()
        finally:
            lock.close()
    """)
    sibling = subprocess.Popen(
        [sys.executable, "-I", "-c", sibling_script],
        cwd=sibling_dir,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        import time as _t

        deadline = _t.monotonic() + 15.0
        while _t.monotonic() < deadline and not sibling_ready.exists():
            _t.sleep(0.05)
        assert sibling_ready.exists(), f"sibling failed to start: {sibling.stderr.read() if sibling.stderr else ''}"
        sib_info = json.loads(sibling_ready.read_text(encoding="utf-8"))
        sib_pid = int(sib_info["pid"])
        sib_started = int(sib_info["started"])

        _run_isolated(
            data,
            f"""
            import json, subprocess, sys, time
            from board import config, peers, status, store, watchdog
            from board.db import SqliteBoardStore

            now = time.time()
            old_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3600))
            future_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 7200))
            past_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 300))

            # Spawn a real short-lived child that exits immediately (guaranteed dead PID with real pidStarted)
            # and a real live child (guaranteed live PID with matching pidStarted).
            dead_child = subprocess.Popen([sys.executable, "-I", "-c", "pass"])
            dead_started = peers.started(dead_child.pid) or 123456
            dead_child.wait(timeout=10)

            live_child = subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
            live_started = peers.started(live_child.pid)
            assert live_started is not None

            try:
                base = {{"driver": "board", "cwd": str(config.DATA), "updated": old_iso, "needs": "", "options": []}}
                store.state.clear()
                store.state.update(
                    threads={{
                        "ORCH": {{**base, "id": "ORCH", "status": "done", "run": "idle"}},
                        # 1) Orphaned running thread with verifiably dead PID.
                        "T_DEAD_RUN": {{**base, "id": "T_DEAD_RUN", "status": "working", "run": "running",
                                        "pid": dead_child.pid, "pidStarted": dead_started}},
                        # 2) Orphaned running thread whose old PID was reused by the live sibling Staging board!
                        #    Must mark this board's thread idle WITHOUT signaling or harming the sibling process.
                        "T_SIBLING_REUSE": {{**base, "id": "T_SIBLING_REUSE", "status": "working", "run": "running",
                                             "pid": {sib_pid}, "pidStarted": {sib_started} - 999999}},
                        # 3) Genuine live running thread (matching pid + pidStarted) -> must NOT be touched.
                        "T_LIVE_RUN": {{**base, "id": "T_LIVE_RUN", "status": "working", "run": "running",
                                        "pid": live_child.pid, "pidStarted": live_started}},
                        # 4) 3-retry exhausted parked outage thread -> one handoff.
                        "T_3RETRY": {{**base, "id": "T_3RETRY", "status": "working", "run": "idle",
                                      "parked": {{"on": "outside", "note": "Azure 503 outage", "retries": 3, "at": old_iso}},
                                      "limit": {{"until": future_iso, "rest": "retry", "why": "503 outage", "msg": "m-3r"}}}},
                        # 5) 3-round unresolved ORCH handoff -> must escalate to Needs You.
                        "T_HANDOFF3": {{**base, "id": "T_HANDOFF3", "status": "need", "run": "idle",
                                        "handoff": {{"item": "run broke off 3 times in a row", "at": old_iso}},
                                        "parked": {{"on": "orchestrator", "note": "run broke off 3 times", "at": old_iso}}}},
                        # 6) Long-idle phantom 'working' thread with dangling waitingReview -> must resurface to Needs You.
                        "T_IDLE_WORK": {{**base, "id": "T_IDLE_WORK", "status": "working", "run": "idle",
                                         "waitingReview": "T_GONE_REVIEW"}},
                        # 7) Expired snooze -> must clear snoozeUntil.
                        "T_SNOOZE_EXP": {{**base, "id": "T_SNOOZE_EXP", "status": "need", "run": "idle",
                                          "snoozeUntil": past_iso}},
                        # 8) Legitimate active waitFor and active snooze -> must stay untouched.
                        "T_WAITFOR": {{**base, "id": "T_WAITFOR", "status": "need", "run": "idle",
                                       "waitFor": {{"text": "PR merged", "conds": [{{"at": "2099-01-01T00:00:00Z"}}]}},
                                       "parked": {{"on": "outside", "note": "PR merged", "at": old_iso}}}},
                        "T_SNOOZED": {{**base, "id": "T_SNOOZED", "status": "need", "run": "idle",
                                       "snoozeUntil": future_iso,
                                       "parked": {{"on": "outside", "note": "snoozed outage", "retries": 3, "at": old_iso}}}},
                    }},
                    messages=[
                        {{"id": "m-dead", "thread": "T_DEAD_RUN", "state": "running", "text": "work", "at": old_iso}},
                        {{"id": "m-sib", "thread": "T_SIBLING_REUSE", "state": "running", "text": "work", "at": old_iso}},
                        {{"id": "m-live", "thread": "T_LIVE_RUN", "state": "running", "text": "work", "at": old_iso}},
                        {{"id": "m-3r", "thread": "T_3RETRY", "state": "failed", "retryTry": 3, "text": "work", "at": old_iso}},
                        {{"id": "m-orch3", "thread": "ORCH", "state": "answered", "answer": "no action", "at": old_iso, "answeredAt": old_iso}},
                    ],
                    permissions=[],
                    orchRounds={{
                        "on": True,
                        "seen": {{"T_HANDOFF3": {{"misses": 2, "msg": "m-orch3",
                                                  "handoff": {{"item": "run broke off 3 times in a row", "at": old_iso}}}}}},
                    }},
                )
                store.flush()

                res = watchdog.check_stalled_threads(now_s=now)
                assert res["orphanRunsRecovered"] == 2, res
                assert res["handoffsEscalated"] == 1, res
                assert res["snoozesResurfaced"] == 1, res
                assert res["exhaustedSurfaced"] >= 1, res
                assert res["idleWorkingSurfaced"] == 1, res

                store.flush()
                saved = SqliteBoardStore(config.DATA / "board.db").read_state()
                assert saved is not None
                ts = saved["threads"]

                # Dead-PID & PID-reused orphan runs recovered to idle + cutOff.
                assert ts["T_DEAD_RUN"]["run"] == "idle" and ts["T_DEAD_RUN"]["cutOff"] == "m-dead"
                assert ts["T_SIBLING_REUSE"]["run"] == "idle" and ts["T_SIBLING_REUSE"]["cutOff"] == "m-sib"
                # Genuine live run remained untouched.
                assert ts["T_LIVE_RUN"]["run"] == "running" and "cutOff" not in ts["T_LIVE_RUN"]

                # Old persisted budgets use the same handoff as new runs.
                t3 = ts["T_3RETRY"]
                assert t3["retry"]["attempts"] == 3 and t3["retry"]["exhausted"] == "run"
                assert not t3["needs"] and "limit" not in t3 and t3["handoff"]["msg"] == "m-3r"
                assert sum(e["decision"] == "handoff" and e["thread"] == "T_3RETRY"
                           for e in saved["orchEvents"]["pending"]) == 1

                # 3-round handoff escalated to Needs You.
                th = ts["T_HANDOFF3"]
                assert th["status"] == "need" and "handoff" not in th and "three review rounds" in th["needs"]
                assert status.board_tab(th, saved["messages"], saved["permissions"], now) == "need"

                # Idle phantom working thread surfaced and dangling waitingReview cleared.
                ti = ts["T_IDLE_WORK"]
                assert ti["status"] == "need" and "waitingReview" not in ti and ti["options"]

                # Expired snooze cleared; active waitFor and active snooze preserved in waiting.
                assert "snoozeUntil" not in ts["T_SNOOZE_EXP"]
                assert status.board_tab(ts["T_WAITFOR"], saved["messages"], saved["permissions"], now) == "waiting"
                assert status.board_tab(ts["T_SNOOZED"], saved["messages"], saved["permissions"], now) == "waiting"
                assert ts["T_SNOOZED"].get("parked", {{}}).get("retries") == 3
            finally:
                if live_child.stdin:
                    live_child.stdin.close()
                live_child.terminate()
                live_child.wait(timeout=5)
            """,
        )

        # Sibling board process MUST still be alive and holding its own data/board.lock!
        assert sibling.poll() is None, "watchdog must never terminate or signal a sibling Staging/Main board process"
        assert (sibling_data / "board.lock").is_file()
    finally:
        if sibling.stdin:
            sibling.stdin.close()
        sibling.terminate()
        sibling.wait(timeout=5)


def test_watchdog_wiring_background_dispatch_fault_isolation_http_health_and_naming(tmp_path: pathlib.Path) -> None:
    """End-to-end wiring via real orch.dispatch_watches background threads, real HTTP GET /api/update,
    per-invariant fault isolation, and explicit watchdog naming (zero supervisor identifiers)."""
    source = (ROOT / "board" / "watchdog.py").read_text(encoding="utf-8")
    assert "supervisor" not in source.lower(), "board/watchdog.py must use 'watchdog' naming, never 'supervisor'"

    data = tmp_path / "data"
    _run_isolated(
        data,
        """
        import http.client
        import json
        import threading
        import time
        from http.server import ThreadingHTTPServer
        from board import config, orch, store, watchdog, web

        now = time.time()
        old_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 7200))
        store.state.clear()
        store.state.update(
            threads={
                "ORCH": {"id": "ORCH", "title": "orch", "status": "done", "run": "idle", "driver": "board",
                         "hold": {"by": "user", "why": "disable gh in wiring test"}},
                "T_WORK": {"id": "T_WORK", "title": "stalled", "status": "working", "run": "idle",
                           "driver": "board", "updated": old_iso, "needs": "", "options": []},
            },
            messages=[],
            permissions=[],
        )
        store.flush()

        # 1) Dispatch watchdog.tick through real orch.dispatch_watches background thread.
        workers = orch.dispatch_watches([watchdog.tick])
        assert len(workers) == 1
        workers[0].join(timeout=15)
        assert not workers[0].is_alive()

        assert store.state["threads"]["T_WORK"]["status"] == "need"

        # 2) Verify real HTTP GET /api/update exposes both watches['watchdog.tick'] and watchdog health.
        with ThreadingHTTPServer(("127.0.0.1", 0), web.H) as srv:
            srv_thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            srv_thread.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
                conn.request("GET", "/api/update", headers={
                    "Host": f"127.0.0.1:{config.PORT}",
                    "Cookie": f"{web.COOKIE}={config.SESSION}",
                })
                resp = conn.getresponse()
                assert resp.status == 200
                body = json.loads(resp.read().decode("utf-8"))
                conn.close()
            finally:
                srv.shutdown()
                srv_thread.join(timeout=5)

        assert "watchdog.tick" in body["watches"], body["watches"]
        assert body["watches"]["watchdog.tick"]["consecutiveFailures"] == 0
        wd = body["watchdog"]
        assert wd["runs"] >= 1 and wd["inFlight"] is False, wd
        assert set(wd["invariants"]) == {
            "pr_recovery",
            "cloud_observe",
            "delivery_receipts",
            "stalled_threads",
            "nightly_ci",
            "zombie_reconciler",
        }, wd
        assert wd["invariants"]["stalled_threads"]["recoveries"] >= 1, wd["invariants"]["stalled_threads"]

        # 3) Fault isolation: a failing invariant checker logs watchdog-error without stopping sibling checkers.
        orig = watchdog.INVARIANTS
        def boom(_now):
            raise RuntimeError("injected-checker-failure")
        try:
            watchdog.INVARIANTS = (
                ("pr_recovery", boom),
                *orig[1:],
            )
            res = watchdog.run_once(now_s=now)
        finally:
            watchdog.INVARIANTS = orig

        assert "injected-checker-failure" in res["pr_recovery"]["error"]
        assert "error" not in res["stalled_threads"]
        h = watchdog.health()
        assert h["invariants"]["pr_recovery"]["consecutiveFailures"] == 1
        assert h["invariants"]["stalled_threads"]["consecutiveFailures"] == 0
        decs = [json.loads(ln) for ln in store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert any(d.get("decision") == "watchdog-error" and d.get("check") == "pr_recovery" for d in decs), decs
        """,
        settings={"watchdog_interval_seconds": 30},
    )
