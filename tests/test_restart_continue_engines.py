"""Zero-mock behavioral tests for T904: forced-restart auto-resume across engines, Windows owner_access
fast-path/caching, PID-reuse hardening, pre-receipt --board-observe recovery, and non-blocking HTTP startup."""
from contextlib import ExitStack
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import sqlite3
import stat
import subprocess
import sys
import textwrap
import time

from fixtures.continuity.stand_in import make_python_cli

ROOT = Path(__file__).resolve().parents[1]
DEAD_PID = 2 ** 30 + 9


def _run_board(data: Path, code: str, *, extra_env: dict[str, str] | None = None, settings: dict | None = None) -> None:
    cfg = data / "settings.json"
    cfg.write_text(json.dumps(settings or {"local_runs_max": 1, "cloud_runs_max": {"claude": 1, "antigravity": 1, "codex": 1}}),
                   encoding="utf-8")
    env = dict(os.environ, BOARD_DATA=str(data), BOARD_SETTINGS=str(cfg), BOARD_CANARY="0", **(extra_env or {}))
    subprocess.run(
        [sys.executable, "-I", "-c",
         "import os, sys; sys.path.insert(0, '.')\n"
         "from board import agents, app, cloudobserve, cloudturns, config, peers, runs, store\n"
         + textwrap.dedent(code)],
        cwd=ROOT, env=env, check=True,
    )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_forced_restart_reconciliation_across_all_engines(tmp_path: Path) -> None:
    """Forced-restart reconciliation marks un-reattached interrupted runs across every local and cloud engine
    for safe auto-resume, while respecting holds, user stops, done threads, and active Codex Cloud guards."""
    threads = {
        "T_CODEX": {"id": "T_CODEX", "engine": "codex", "run": "running", "status": "working", "driver": "board",
                    "pid": DEAD_PID, "pidStarted": 11111, "log": str(tmp_path / "codex.jsonl"), "cwd": str(tmp_path)},
        "T_CLAUDE": {"id": "T_CLAUDE", "engine": "claude", "run": "running", "status": "working", "driver": "board",
                     "pid": DEAD_PID, "pidStarted": 11112, "log": str(tmp_path / "claude.jsonl"), "cwd": str(tmp_path)},
        "T_AGY": {"id": "T_AGY", "engine": "antigravity", "run": "running", "status": "working", "driver": "board",
                  "pid": DEAD_PID, "pidStarted": 11113, "log": str(tmp_path / "agy.jsonl"), "cwd": str(tmp_path)},
        "T_PI": {"id": "T_PI", "engine": "pi", "run": "running", "status": "working", "driver": "board",
                 "pid": DEAD_PID, "pidStarted": 11114, "log": str(tmp_path / "pi.jsonl"), "cwd": str(tmp_path)},
        "T_CLAUDE_CLOUD": {"id": "T_CLAUDE_CLOUD", "engine": "claude", "cloud": True, "cloudProvider": "claude",
                           "run": "running", "status": "working", "driver": "board",
                           "pid": DEAD_PID, "pidStarted": 11115, "log": str(tmp_path / "cc.jsonl"), "cwd": str(tmp_path)},
        "T_AGY_CLOUD": {"id": "T_AGY_CLOUD", "engine": "antigravity", "cloud": True, "cloudProvider": "antigravity",
                        "run": "running", "status": "working", "driver": "board",
                        "pid": DEAD_PID, "pidStarted": 11116, "log": str(tmp_path / "ac.jsonl"), "cwd": str(tmp_path)},
        "T_CODEX_CLOUD_FREE": {"id": "T_CODEX_CLOUD_FREE", "engine": "codex", "cloud": True, "cloudProvider": "codex",
                               "run": "running", "status": "working", "driver": "board",
                               "pid": DEAD_PID, "pidStarted": 11117, "log": str(tmp_path / "ccf.jsonl"), "cwd": str(tmp_path)},
        "T_CODEX_CLOUD_GUARDED": {"id": "T_CODEX_CLOUD_GUARDED", "engine": "codex", "cloud": True, "cloudProvider": "codex",
                                  "run": "running", "status": "working", "driver": "board",
                                  "pid": DEAD_PID, "pidStarted": 11118, "log": str(tmp_path / "ccg.jsonl"), "cwd": str(tmp_path)},
        "T_STRANDED": {"id": "T_STRANDED", "engine": "codex", "run": "idle", "status": "need", "driver": "board",
                       "cwd": str(tmp_path)},
        "T_MISSING_LOG": {"id": "T_MISSING_LOG", "engine": "claude", "run": "running", "status": "working", "driver": "board",
                          "pid": DEAD_PID, "log": str(tmp_path / "does-not-exist.jsonl"), "cwd": str(tmp_path)},
        "T_HELD": {"id": "T_HELD", "engine": "claude", "run": "running", "status": "working", "driver": "board",
                   "pid": DEAD_PID, "pidStarted": 11119, "hold": {"stop": True, "by": "user", "why": "paused"},
                   "cwd": str(tmp_path)},
        "T_STOPPED": {"id": "T_STOPPED", "engine": "codex", "run": "idle", "status": "need", "driver": "board",
                      "cwd": str(tmp_path)},
        "T_DONE": {"id": "T_DONE", "engine": "codex", "run": "running", "status": "done", "driver": "board",
                   "pid": DEAD_PID, "pidStarted": 11120, "cwd": str(tmp_path)},
    }
    messages = [
        {"id": f"m-{tid}", "thread": tid, "state": "running", "text": "work"}
        for tid in threads if tid != "T_STOPPED"
    ]
    messages.append({"id": "m-T_STOPPED", "thread": "T_STOPPED", "state": "stopped", "text": "work",
                     "answer": "stopped by you."})
    (tmp_path / "state.json").write_text(json.dumps({"threads": threads, "messages": messages}), encoding="utf-8")

    # Guard on disk for T_CODEX_CLOUD_GUARDED simulates an active/uncertain remote Codex Cloud turn.
    guard = tmp_path / "cloud-requests" / hashlib.sha256(b"T_CODEX_CLOUD_GUARDED").hexdigest()
    guard.mkdir(parents=True)
    (guard / "request.json").write_text(json.dumps({
        "thread": "T_CODEX_CLOUD_GUARDED", "message": "m-T_CODEX_CLOUD_GUARDED", "run": "r-g",
        "provider": "codex", "session": "sess-g", "status": "unknown", "watcher_pid": DEAD_PID,
    }), encoding="utf-8")

    _run_board(tmp_path, """
        import subprocess
        app.reconcile_startup_state(store.state, {str(r[0]) for r in store.REATTACH})
        ts = store.state["threads"]
        assert store.REATTACH == [], store.REATTACH
        assert ts["T_STRANDED"].get("cutOff") == "m-T_STRANDED"
        assert ts["T_MISSING_LOG"].get("cutOff") == "m-T_MISSING_LOG"
        # Occupy local and per-provider cloud slots with real sleeping processes so enqueue exercises
        # real slotWait admission without launching any external agent binary.
        holders = {
            "_LOC": {"id": "_LOC", "driver": "board", "run": "running"},
            "_CL": {"id": "_CL", "driver": "board", "run": "running", "cloud": True, "cloudProvider": "claude"},
            "_AG": {"id": "_AG", "driver": "board", "run": "running", "cloud": True, "cloudProvider": "antigravity"},
            "_CX": {"id": "_CX", "driver": "board", "run": "running", "cloud": True, "cloudProvider": "codex"},
        }
        ts.update(holders)
        procs = []
        try:
            for key in holders:
                p = subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
                procs.append(p)
                store.procs[key] = p
            resumed = set(app.continue_cut_off())
            expected = {
                "T_CODEX", "T_CLAUDE", "T_AGY", "T_PI",
                "T_CLAUDE_CLOUD", "T_AGY_CLOUD", "T_CODEX_CLOUD_FREE",
                "T_STRANDED", "T_MISSING_LOG",
            }
            assert resumed == expected, f"resumed={resumed} expected={expected}"
            assert ts["T_CODEX_CLOUD_GUARDED"].get("cutOff") == "m-T_CODEX_CLOUD_GUARDED"
            assert ts["T_HELD"].get("cutOff") == "m-T_HELD"
            assert "cutOff" not in ts["T_STOPPED"]
            assert "cutOff" not in ts["T_DONE"]
            # Lifting the hold allows the held thread to auto-resume cleanly.
            del ts["T_HELD"]["hold"]
            assert app.continue_cut_off() == ["T_HELD"]
            for key in holders:
                ts.pop(key, None)
                store.procs.pop(key, None)
            store.flush()
        finally:
            for p in procs:
                if p.stdin:
                    p.stdin.close()
                p.terminate()
                p.wait(timeout=5)
    """)

    # Reopen from SQLite in a second fresh interpreter to verify durability and idempotency.
    _run_board(tmp_path, """
        queued_threads = {m["thread"] for m in store.state["messages"] if m.get("state") == "queued"}
        expected = {
            "T_CODEX", "T_CLAUDE", "T_AGY", "T_PI",
            "T_CLAUDE_CLOUD", "T_AGY_CLOUD", "T_CODEX_CLOUD_FREE",
            "T_STRANDED", "T_MISSING_LOG", "T_HELD",
        }
        assert queued_threads == expected, queued_threads
        assert store.state["threads"]["T_CODEX_CLOUD_GUARDED"].get("cutOff") == "m-T_CODEX_CLOUD_GUARDED"
        assert app.continue_cut_off() == []
    """)


def test_pid_reuse_guard_and_watcher_liveness(tmp_path: Path) -> None:
    """runs.pid_alive and cloudturns.request_info detect PID reuse via process start timestamp using a real child."""
    _run_board(tmp_path, """
        import json, subprocess
        child = subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
        try:
            started = peers.started(child.pid)
            assert started is not None, "platform must report process start timestamp"
            assert runs.pid_alive(child.pid) is True
            assert runs.pid_alive(child.pid, started=started) is True
            assert runs.pid_alive(child.pid, started=started - 1) is False

            # tail() with a missing log and mismatched start timestamp exits cleanly instead of raising.
            assert list(runs.tail(config.DATA / "absent.jsonl", child.pid, started=started - 1)) == []

            # cloudturns.request_info must block while the real watcher is alive, but allow when PID was reused.
            tid = "T_PID"
            t = {"id": tid, "cloud": True, "cloudProvider": "codex", "run": "idle", "runId": "r1",
                 "status": "need", "cwd": str(config.DATA)}
            store.state["threads"][tid] = t
            guard = cloudturns.guard(tid)
            cloudturns.claim({"thread": tid, "message": "m1", "run": "r1", "session": "sess-1",
                              "request_guard": str(guard)})
            assert not (guard / "request.json").exists()

            # Same PID and matching watcher_started -> genuinely alive -> blocked.
            cloudturns.receipt(guard, watcher_pid=child.pid, watcher_started=started)
            assert cloudturns.request_info(tid)["can_abandon"] is False

            # Same live PID, different watcher_started (PID reuse) -> verifiably gone -> allowed.
            cloudturns.receipt(guard, watcher_pid=child.pid, watcher_started=started - 1)
            assert cloudturns.request_info(tid)["can_abandon"] is True

            # Pre-patch guard lacking watcher_started falls back to thread.pidStarted.
            cloudturns.receipt(guard, watcher_pid=child.pid, watcher_started=None)
            t.update(pid=child.pid, pidStarted=started)
            assert cloudturns.request_info(tid)["can_abandon"] is False
            t["pidStarted"] = started - 1
            assert cloudturns.request_info(tid)["can_abandon"] is True

            # Even if the reused PID now belongs to Board itself, mismatched watcher_started proves dead watcher.
            me_started = peers.started(os.getpid())
            assert me_started is not None
            cloudturns.receipt(guard, watcher_pid=os.getpid(), watcher_started=me_started - 1)
            assert cloudturns.request_info(tid)["can_abandon"] is True

            # Bool values (subclass of int) must never be accepted as PIDs or start timestamps.
            t.update(pid=2 ** 30 + 9, pidStarted=12345)
            cloudturns.receipt(guard, watcher_pid=True, watcher_started=None)
            assert cloudturns.request_info(tid)["can_abandon"] is False
            cloudturns.receipt(guard, watcher_pid=False, watcher_started=None)
            assert cloudturns.request_info(tid)["can_abandon"] is False
            # Live watcher with boolean watcher_started/pidStarted must NOT trigger false PID-reuse mismatch.
            t.update(pid=child.pid, pidStarted=True)
            cloudturns.receipt(guard, watcher_pid=child.pid, watcher_started=True)
            assert cloudturns.request_info(tid)["can_abandon"] is False
            cloudturns.receipt(guard, watcher_pid=child.pid, watcher_started=False)
            assert cloudturns.request_info(tid)["can_abandon"] is False
            cloudturns.receipt(guard, watcher_pid=child.pid, watcher_started=None)
            assert cloudturns.request_info(tid)["can_abandon"] is False
        finally:
            if child.stdin:
                child.stdin.close()
            child.terminate()
            child.wait(timeout=5)
        assert runs.pid_alive(child.pid) is False
    """)


def test_windows_owner_access_fast_path_and_caching(tmp_path: Path) -> None:
    """agents.owner_access skips recursive icacls /grant when effective access exists and caches folder checks."""
    fast_dir = tmp_path / "cogit-core"
    owner_only_dir = tmp_path / "owner-only"
    admin_only_dir = tmp_path / "admin-only"
    fast_dir.mkdir()
    owner_only_dir.mkdir()
    admin_only_dir.mkdir()

    extra_env: dict[str, str] = {"USERNAME": "alice"}
    posix_check = ""
    if sys.platform != "win32":
        bin_dir = tmp_path / "fake-bin"
        bin_dir.mkdir()
        invocations = tmp_path / "icacls-calls.log"
        # Real executable fake `icacls` script on PATH; no unittest.mock used.
        fake_icacls = bin_dir / "icacls"
        fake_icacls.write_text(textwrap.dedent(f"""\
            #!{sys.executable}
            import pathlib, sys
            log = pathlib.Path({str(invocations)!r})
            with log.open("a", encoding="utf-8") as f:
                f.write(" ".join(sys.argv[1:]) + "\\n")
            folder = sys.argv[1]
            if "/grant" in sys.argv:
                print("processed file:", folder)
                raise SystemExit(0)
            name = pathlib.Path(folder).name
            if name == "cogit-core":
                print(folder + r" NT AUTHORITY\\Authenticated Users:(I)(M)")
                print(r"               BUILTIN\\Administrators:(I)(F)")
                print(r"               BUILTIN\\Users:(I)(RX)")
            elif name == "admin-only":
                print(folder + r" BUILTIN\\Administrators:(I)(F)")
                print(r"               BUILTIN\\Users:(I)(RX)")
            else:
                print(folder + r" OWNER RIGHTS:(OI)(CI)(F)")
        """), encoding="utf-8")
        fake_icacls.chmod(fake_icacls.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        extra_env["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
        posix_check = f"""
        agents._OWNER_ACCESS_CACHE.clear()
        assert agents.owner_access({str(fast_dir)!r}, sid=sid) is True
        assert agents.owner_access({str(fast_dir)!r}, sid=sid) is True  # cache hit: zero extra icacls calls
        calls = pathlib.Path({str(invocations)!r}).read_text(encoding="utf-8").splitlines()
        assert len(calls) == 1, calls
        assert "/grant" not in calls[0], calls

        # OWNER RIGHTS-only folder still runs /grant once and caches the result.
        assert agents.owner_access({str(owner_only_dir)!r}, sid=sid) is True
        assert agents.owner_access({str(owner_only_dir)!r}, sid=sid) is True  # cache hit
        calls = pathlib.Path({str(invocations)!r}).read_text(encoding="utf-8").splitlines()
        assert len(calls) == 3, calls
        assert "/grant" in calls[2] and f"*{{sid}}:(OI)(CI)(M)" in calls[2], calls

        # Administrators-only folder requires /grant when unelevated, and skips /grant when elevated.
        assert agents.owner_access({str(admin_only_dir)!r}, sid=sid, admin_enabled=False) is True
        calls = pathlib.Path({str(invocations)!r}).read_text(encoding="utf-8").splitlines()
        assert len(calls) == 5 and "/grant" in calls[4], calls
        assert agents.owner_access({str(admin_only_dir)!r}, sid=sid, admin_enabled=True) is True
        calls = pathlib.Path({str(invocations)!r}).read_text(encoding="utf-8").splitlines()
        assert len(calls) == 6 and "/grant" not in calls[5], calls
        """
    else:
        posix_check = f"""
        agents._OWNER_ACCESS_CACHE.clear()
        assert agents.owner_access({str(fast_dir)!r}) is True
        key = (os.path.normcase(str(pathlib.Path({str(fast_dir)!r}).resolve())), agents.user_sid(), agents._is_elevated_admin())
        assert key in agents._OWNER_ACCESS_CACHE and agents._OWNER_ACCESS_CACHE[key][1] is True
        assert agents.owner_access({str(fast_dir)!r}) is True
        """

    body = textwrap.dedent("""
        import pathlib
        # Direct ACL parser verification for English, German, read-only, OWNER RIGHTS, UAC Admin, anchored SID, and DENY ACEs.
        sid = "S-1-5-21-100-200-300-100"
        assert agents._acl_grants_access(r"C:\\cogit\\cogit-core NT AUTHORITY\\Authenticated Users:(I)(M)", sid, "alice")
        assert not agents._acl_grants_access(r"C:\\cogit\\cogit-core BUILTIN\\Administrators:(I)(F)", sid, "alice", admin_enabled=False)
        assert agents._acl_grants_access(r"C:\\cogit\\cogit-core BUILTIN\\Administrators:(I)(F)", sid, "alice", admin_enabled=True)
        assert agents._acl_grants_access(r"C:\\cogit\\cogit-core NT-AUTORITÄT\\Authentifizierte Benutzer:(I)(OI)(CI)(M)", sid, "alice")
        assert agents._acl_grants_access(r"C:\\work PC\\alice:(OI)(CI)(M)", sid, "alice")
        assert agents._acl_grants_access(r"C:\\work *S-1-5-21-100-200-300-100:(OI)(CI)(M)", sid, "alice")
        assert not agents._acl_grants_access(r"C:\\work *S-1-5-21-100-200-300-1001:(OI)(CI)(M)", sid, "alice")
        assert not agents._acl_grants_access(r"C:\\work S-1-5-21-100-200-300-1002:(OI)(CI)(M)", sid, "alice")
        assert not agents._acl_grants_access(r"C:\\Temp\\acl-1 OWNER RIGHTS:(OI)(CI)(F)", sid, "alice")
        assert not agents._acl_grants_access(r"C:\\ro BUILTIN\\Users:(I)(RX)", sid, "alice")
        deny_acl = "C:\\\\deny PC\\\\alice:(DENY)(M)\\nNT AUTHORITY\\\\Authenticated Users:(I)(M)"
        assert not agents._acl_grants_access(deny_acl, sid, "alice")
        # Under UAC, an Administrators DENY ACE still denies even when unelevated (USE_FOR_DENY_ONLY).
        admin_deny = "C:\\\\deny BUILTIN\\\\Administrators:(DENY)(M)\\nNT AUTHORITY\\\\Authenticated Users:(I)(M)"
        assert not agents._acl_grants_access(admin_deny, sid, "alice", admin_enabled=False)
    """) + "\n" + textwrap.dedent(posix_check)
    _run_board(tmp_path, body, extra_env=extra_env)


def test_pre_receipt_completed_board_observe_handling(tmp_path: Path) -> None:
    """Pre-receipt Codex Cloud sessions with a dead watcher stay blocked while any remote turn is inProgress,
    and collect or reconcile cleanly without forcing hold once --board-observe confirms every turn is completed."""
    observe_payload = tmp_path / "observe-response.json"
    fake_exe = tmp_path / "codex-exec"
    if sys.platform != "win32":
        fake_exe.write_text(textwrap.dedent(f"""\
            #!{sys.executable}
            import pathlib, sys
            if len(sys.argv) == 2 and sys.argv[1] == "--board-observe":
                print("board-history-v1")
                raise SystemExit(0)
            if len(sys.argv) >= 3 and sys.argv[1] == "--board-observe":
                print(pathlib.Path({str(observe_payload)!r}).read_text(encoding="utf-8"))
                raise SystemExit(0)
            raise SystemExit(2)
        """), encoding="utf-8")
        fake_exe.chmod(fake_exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    def run_observe_expr() -> str:
        if sys.platform != "win32":
            return f"cloudobserve.observe(tid, {str(fake_exe)!r})"
        return (
            "info = cloudturns.request_info(tid); "
            "rec = cloudturns.get_guard(tid); "
            f"cloudobserve._apply_history(tid, info, rec, json.loads(pathlib.Path({str(observe_payload)!r}).read_text(encoding='utf-8')))"
        )

    step = run_observe_expr()

    # Case 1 & 2: inProgress stays blocked, then completed pre-receipt collects result without forcing hold.
    _run_board(tmp_path, f"""
        import json, pathlib
        payload_file = pathlib.Path({str(observe_payload)!r})
        tid = "T_PRE1"
        t = {{"id": tid, "cloud": True, "cloudProvider": "codex", "cloudSid": "sess-pre1",
             "run": "idle", "runId": "r1", "status": "need", "driver": "board",
             "cwd": str(config.DATA), "needs": cloudturns.WAIT, "cutOff": "m1"}}
        msg = {{"id": "m1", "thread": tid, "state": "stopped", "text": "ship fix",
               "answeredAt": store.now(), "answer": store.CUT_OFF_ANSWER}}
        store.state.update(threads={{tid: t}}, messages=[msg])
        store.flush()

        guard = cloudturns.guard(tid)
        cloudturns.claim({{"thread": tid, "message": "m1", "run": "r1", "session": "sess-pre1", "request_guard": str(guard)}})
        cloudturns.receipt(guard, watcher_pid={DEAD_PID})
        assert not (guard / "request.json").exists()

        # While any remote turn is inProgress, safety guard MUST stay closed.
        payload_file.write_text(json.dumps({{
            "session": "sess-pre1",
            "history": [
                {{"turn": {{"id": "turn-2", "status": "inProgress"}}, "items": []}},
                {{"turn": {{"id": "turn-1", "status": "completed"}}, "items": [
                    {{"turnId": "turn-1", "item": {{"type": "agentMessage", "phase": "final_answer", "text": "older"}}}}
                ]}},
            ],
        }}), encoding="utf-8")
        {step}
        assert cloudturns.has_guard(tid)
        assert t.get("observingCloud") is True
        assert cloudturns.reason(tid, t)

        # Once --board-observe confirms EVERY remote turn is completed, collect result without forcing hold.
        payload_file.write_text(json.dumps({{
            "session": "sess-pre1",
            "history": [
                {{"turn": {{"id": "turn-2", "status": "completed"}}, "items": [
                    {{"turnId": "turn-2", "item": {{"type": "agentMessage", "phase": "final_answer",
                                                    "text": "Remote fix complete.\\nDONE: fixed\\nLEFT: nothing\\nNEEDS YOU: nothing"}}}}
                ]}},
                {{"turn": {{"id": "turn-1", "status": "completed"}}, "items": [
                    {{"turnId": "turn-1", "item": {{"type": "agentMessage", "phase": "final_answer", "text": "older"}}}}
                ]}},
            ],
        }}), encoding="utf-8")
        {step}
        assert not cloudturns.has_guard(tid)
        assert not t.get("hold")
        assert "cutOff" not in t
        assert cloudturns.reason(tid, t) == ""
        assert not t.get("needs") or "unresolved" not in t["needs"].lower()
        saved = store.load()
        assert any(m.get("state") == "answered" and "Remote fix complete." in (m.get("answer") or "")
                   for m in saved["messages"])
    """)

    # Case 3: Pre-receipt where watcher died before creating a new turn (latest completed turn already in history)
    # reconciles cleanly without duplicating the old answer and without forcing hold.
    data2 = tmp_path / "case3"
    data2.mkdir()
    _run_board(data2, f"""
        import json, pathlib
        payload_file = pathlib.Path({str(observe_payload)!r})
        tid = "T_PRE2"
        t = {{"id": tid, "cloud": True, "cloudProvider": "codex", "cloudSid": "sess-pre2",
             "run": "idle", "runId": "r2", "status": "need", "driver": "board",
             "cwd": str(config.DATA), "needs": cloudturns.WAIT, "cutOff": "m2"}}
        m1 = {{"id": "m1", "thread": tid, "state": "answered", "text": "first",
              "answeredAt": store.now(), "answer": "Already collected answer"}}
        m2 = {{"id": "m2", "thread": tid, "state": "stopped", "text": "second",
              "answeredAt": store.now(), "answer": store.CUT_OFF_ANSWER}}
        store.state.update(threads={{tid: t}}, messages=[m1, m2])
        store.flush()

        guard = cloudturns.guard(tid)
        cloudturns.claim({{"thread": tid, "message": "m2", "run": "r2", "session": "sess-pre2", "request_guard": str(guard)}})
        cloudturns.receipt(guard, watcher_pid={DEAD_PID})

        payload_file.write_text(json.dumps({{
            "session": "sess-pre2",
            "history": [
                {{"turn": {{"id": "turn-1", "status": "completed"}}, "items": [
                    {{"turnId": "turn-1", "item": {{"type": "agentMessage", "phase": "final_answer",
                                                    "text": "Already collected answer"}}}}
                ]}},
            ],
        }}), encoding="utf-8")
        {step}
        assert not cloudturns.has_guard(tid)
        assert not t.get("hold")
        assert cloudturns.reason(tid, t) == ""
        assert t.get("needs") == ""
        # Old answer was NOT duplicated onto m2; m2 remains cutOff so continue_cut_off can now safely resume it.
        answered = [m for m in store.load()["messages"] if m.get("state") == "answered"]
        assert len(answered) == 1 and answered[0]["id"] == "m1"
        assert t.get("cutOff") == "m2"
    """)

    # Case 4: Explicit user stop stays terminal and is NOT overwritten by pre-receipt observation.
    data3 = tmp_path / "case4"
    data3.mkdir()
    _run_board(data3, f"""
        import json, pathlib
        payload_file = pathlib.Path({str(observe_payload)!r})
        tid = "T_PRE3"
        t = {{"id": tid, "cloud": True, "cloudProvider": "codex", "cloudSid": "sess-pre3",
             "run": "idle", "runId": "r3", "status": "need", "driver": "board",
             "cwd": str(config.DATA), "needs": cloudturns.WAIT}}
        m1 = {{"id": "m1", "thread": tid, "state": "stopped", "text": "work",
              "answeredAt": store.now(), "answer": "stopped watching; the remote task may still be running."}}
        store.state.update(threads={{tid: t}}, messages=[m1])
        store.flush()

        guard = cloudturns.guard(tid)
        cloudturns.claim({{"thread": tid, "message": "m1", "run": "r3", "session": "sess-pre3", "request_guard": str(guard)}})
        cloudturns.receipt(guard, watcher_pid={DEAD_PID})
        payload_file.write_text(json.dumps({{
            "session": "sess-pre3",
            "history": [
                {{"turn": {{"id": "turn-1", "status": "completed"}}, "items": [
                    {{"turnId": "turn-1", "item": {{"type": "agentMessage", "phase": "final_answer", "text": "Remote result"}}}}
                ]}},
            ],
        }}), encoding="utf-8")
        {step}
        assert cloudturns.has_guard(tid)
        assert m1["state"] == "stopped"
    """)

    # Case 5: split_closing normalization prevents duplicating an already-saved prior answer whose closing lines
    # were normalized by textrules.split_closing() when stored.
    data4 = tmp_path / "case5"
    data4.mkdir()
    _run_board(data4, f"""
        import json, pathlib
        from board import textrules
        payload_file = pathlib.Path({str(observe_payload)!r})
        tid = "T_PRE4"
        raw_prior = "Shipped fix. DONE: fixed LEFT: nothing **Goal reached:** yes"
        t = {{"id": tid, "cloud": True, "cloudProvider": "codex", "cloudSid": "sess-pre4",
             "run": "idle", "runId": "r4", "status": "need", "driver": "board",
             "cwd": str(config.DATA), "needs": cloudturns.WAIT, "cutOff": "m2"}}
        m1 = {{"id": "m1", "thread": tid, "state": "answered", "text": "first",
              "answeredAt": store.now(), "answer": textrules.split_closing(raw_prior)}}
        m2 = {{"id": "m2", "thread": tid, "state": "stopped", "text": "second",
              "answeredAt": store.now(), "answer": store.CUT_OFF_ANSWER}}
        store.state.update(threads={{tid: t}}, messages=[m1, m2])
        store.flush()

        guard = cloudturns.guard(tid)
        cloudturns.claim({{"thread": tid, "message": "m2", "run": "r4", "session": "sess-pre4", "request_guard": str(guard)}})
        cloudturns.receipt(guard, watcher_pid={DEAD_PID})
        payload_file.write_text(json.dumps({{
            "session": "sess-pre4",
            "history": [
                {{"turn": {{"id": "turn-1", "status": "completed"}}, "items": [
                    {{"turnId": "turn-1", "item": {{"type": "agentMessage", "phase": "final_answer", "text": raw_prior}}}}
                ]}},
            ],
        }}), encoding="utf-8")
        {step}
        assert not cloudturns.has_guard(tid)
        assert not t.get("hold")
        assert cloudturns.reason(tid, t) == ""
        answered = [m for m in store.load()["messages"] if m.get("state") == "answered"]
        assert len(answered) == 1 and answered[0]["id"] == "m1"
        assert t.get("cutOff") == "m2"
    """)

    # Case 6 & 7: Pre-receipt when msg is already answered (without observedRun) reconciles and retires the guard
    # without overwriting the answer, and cloudturns.compact() compacts the aged observer-reconciled row in board.db.
    data5 = tmp_path / "case6"
    data5.mkdir()
    _run_board(data5, f"""
        import json, pathlib, time
        payload_file = pathlib.Path({str(observe_payload)!r})
        tid = "T_PRE5"
        t = {{"id": tid, "cloud": True, "cloudProvider": "codex", "cloudSid": "sess-pre5",
             "run": "idle", "runId": "r5", "status": "need", "driver": "board",
             "cwd": str(config.DATA), "needs": cloudturns.WAIT}}
        m1 = {{"id": "m1", "thread": tid, "state": "answered", "text": "first",
              "answeredAt": store.now(), "answer": "Original answer already recorded"}}
        store.state.update(threads={{tid: t}}, messages=[m1])
        store.flush()

        guard = cloudturns.guard(tid)
        cloudturns.claim({{"thread": tid, "message": "m1", "run": "r5", "session": "sess-pre5", "request_guard": str(guard)}})
        cloudturns.receipt(guard, watcher_pid={DEAD_PID})
        payload_file.write_text(json.dumps({{
            "session": "sess-pre5",
            "history": [
                {{"turn": {{"id": "turn-9", "status": "completed"}}, "items": [
                    {{"turnId": "turn-9", "item": {{"type": "agentMessage", "phase": "final_answer", "text": "Different remote text"}}}}
                ]}},
            ],
        }}), encoding="utf-8")
        {step}
        assert not cloudturns.has_guard(tid)
        assert not t.get("hold")
        assert cloudturns.reason(tid, t) == ""
        assert m1["answer"] == "Original answer already recorded"
        assert cloudturns.retired(guard, "r5") is True

        # Compact aged observer-reconciled run rows in board.db and verify replay identity + turn are retained.
        assert cloudturns.compact(now=time.time() + cloudturns.FULL_RECEIPT_KEEP_S + 60) >= 1
        assert cloudturns.retired(guard, "r5") is True
    """)
    with sqlite3.connect(data5 / "board.db") as conn:
        rows = conn.execute("SELECT state, payload_json FROM runs WHERE kind='run' AND run_id='r5'").fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "reconciled"
    saved_meta = json.loads(rows[0][1])
    assert saved_meta["_compact"] is True
    assert saved_meta["by"] == "observer"
    assert saved_meta["status"] == "reconciled"
    assert saved_meta["turn"] == "turn-9"


def test_http_server_accepts_immediately_while_startup_deferred_runs(tmp_path: Path) -> None:
    """Server HTTP port responds immediately without waiting on slow deferred startup tasks."""
    port = _free_port()
    marker = tmp_path / "deferred-started"
    script = textwrap.dedent(f"""\
        import pathlib, sys, threading
        sys.path.insert(0, '.')
        from board import app
        def slow_continue():
            pathlib.Path({str(marker)!r}).write_text("started", encoding="utf-8")
            threading.Event().wait(60)
            raise TimeoutError("HTTP startup test did not stop the server")
        app.continue_cut_off = slow_continue
        app.main()
    """)
    env = dict(os.environ, BOARD_DATA=str(tmp_path), BOARD_PORT=str(port),
               BOARD_SETTINGS=str(tmp_path / "board-settings.json"), BOARD_AUTHORITY=str(tmp_path / "authority.md"),
               BOARD_NO_BROWSER="1", BOARD_CLEANUP="0", BOARD_CANARY="0")
    with ExitStack() as cleanup:
        job = None
        if os.name == "nt":
            from restart_runner_cleanup import RestartJob
            job = RestartJob()
            cleanup.callback(job.close)
        proc = subprocess.Popen([sys.executable, "-I", "-c", script], cwd=ROOT, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                creationflags=(subprocess.CREATE_NO_WINDOW | 0x4) if job else 0)
        assert proc.stdout is not None
        cleanup.enter_context(proc.stdout)

        def stop_server() -> None:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

        cleanup.callback(stop_server)
        if job:
            cleanup.callback(job.drain)
            job.start(proc)

        # Interpreter imports are setup, not the deferred-work responsiveness check.
        # Recovery stays blocked, so the response proves it runs independently.
        setup_deadline = time.monotonic() + 30
        while not marker.exists() and time.monotonic() < setup_deadline:
            if proc.poll() is not None:
                out = proc.stdout.read() if proc.stdout else ""
                raise AssertionError(f"server exited early ({proc.returncode}): {out}")
            time.sleep(0.05)
        assert marker.exists(), "deferred startup thread never started"
        t0 = time.monotonic()
        deadline = t0 + 3.5
        status_code = 0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                out = proc.stdout.read() if proc.stdout else ""
                raise AssertionError(f"server exited early ({proc.returncode}): {out}")
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
                try:
                    conn.request("GET", "/")
                    resp = conn.getresponse()
                    status_code = resp.status
                    resp.read()
                finally:
                    conn.close()
                if status_code in (200, 303):
                    break
            except OSError:
                time.sleep(0.05)
        elapsed = time.monotonic() - t0
        assert status_code in (200, 303), f"server did not respond in time (status={status_code}, elapsed={elapsed:.2f}s)"
        # HTTP must serve while recovery is still blocked, within the original deadline.
        assert elapsed < 3.5, f"HTTP blocked on deferred startup ({elapsed:.2f}s)"


def test_interrupted_cloud_launch_releases_only_its_message_after_restart(tmp_path: Path) -> None:
    # First Board process exits after claiming the request, before recording a session.
    _run_board(tmp_path, """
        tid = "T1403"
        t = dict(id=tid, title="work", cloud=True, cloudProvider="codex", engine="codex",
                 cwd=str(config.DATA), status="working", driver="board", run="running",
                 pid=os.getpid(), runId="cut", log=str(config.LOGS / "T1403-cut.jsonl"),
                 updated="2020-01-01T00:00:00Z", options=[])
        store.state["threads"][tid] = t
        for mid, state in [("first", "running"), ("next", "queued")]:
            store.state["messages"].append(dict(id=mid, thread=tid, state=state, text=mid, principal="user", at=t["updated"]))
        cloudturns.claim(dict(thread=tid, message="first", run="cut", session="", request_guard=str(cloudturns.guard(tid))))
        store.save_and_push()
        store.flush()
    """)
    client = tmp_path / "codex-exec"
    client.write_text("""#!/bin/sh
if [ "$1" = "--help" ]; then echo '--cloud --json'; exit 0; fi
for arg in "$@"; do if [ "$arg" = resume ]; then exit 1; fi; done
cat >/dev/null
echo '{"type":"thread.started","thread_id":"fresh"}'
echo '{"type":"turn.started"}'
echo '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}'
echo '{"type":"turn.completed","usage":{}}'
""", encoding="utf-8")
    client.chmod(0o755)
    _run_board(tmp_path, """
        import json, sqlite3, time
        from board import status
        tid = "T1403"
        t = store.state["threads"][tid]
        app.reconcile_startup_state(store.state, set())
        assert t["needs"] == cloudturns.NO_SESSION and status.cloud_blocked(t), t
        cloudobserve.observe(tid, "")
        assert cloudturns.has_guard(tid) and not runs.stranded()
        with sqlite3.connect(config.DATA / "board.db") as db:
            db.execute("UPDATE runs SET created_at='2020-01-01T00:00:00Z' WHERE kind='guard'")
        cloudobserve.observe(tid, "")
        cloudobserve.observe(tid, "")
        assert not cloudturns.has_guard(tid) and not t.get("hold"), t
        assert cloudturns.seen(cloudturns.guard(tid), "first") and cloudturns.retired(cloudturns.guard(tid), "cut")
        assert not cloudturns.reason(tid, t, "next")
        assert [m["id"] for _, m in runs.stranded()] == ["next"]
        assert t["engine"] == t["cloudProvider"] == "codex" and not t.get("cloudSid")
        decisions = [json.loads(line) for line in store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines()]
        assert len([d for d in decisions if d["decision"] == "cloud-request-abandoned"]) == 1
        if os.name == "posix":
            assert tid in runs.sweep_queue(), (t, store.state["messages"])
            deadline = time.monotonic() + 15
            while tid in store.procs and time.monotonic() < deadline:
                time.sleep(0.05)
            assert t.get("cloudSid") == "fresh" and t["cloudProvider"] == "codex", (t, store.state["messages"])
            assert cloudturns.collected_receipt(tid, "next")["session"] == "fresh"
    """, extra_env={"BOARD_CODEX_CLOUD": str(client)})


def test_old_cloud_guard_keeps_session_or_live_watcher(tmp_path: Path) -> None:
    _run_board(tmp_path, """
        import sqlite3, subprocess, time
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        dead_pid = child.pid
        from board import settle
        for tid, session, sid, pid in [("T1", "remote", "", dead_pid), ("T2", "", "remote", dead_pid),
                                       ("T3", "", "", os.getpid())]:
            t = dict(id=tid, cloud=True, cloudProvider="codex", cloudSid=sid, cwd=str(config.DATA),
                     status="need", run="idle", runId="r", updated="2020-01-01T00:00:00Z", needs=cloudturns.WAIT)
            store.state["threads"][tid] = t
            path = cloudturns.guard(tid)
            cloudturns.claim(dict(thread=tid, message="first", run="r", session=session, request_guard=str(path)))
            cloudturns.receipt(path, watcher_pid=pid)
            with sqlite3.connect(config.DATA / "board.db") as db:
                db.execute("UPDATE runs SET created_at='2020-01-01T00:00:00Z' WHERE kind='guard'")
            cloudobserve.observe(tid, "")
            assert not settle.due(t, "cloud-request", time.time())
            assert cloudturns.has_guard(tid) and not t.get("hold")
    """)


def test_collected_cloud_result_cannot_reopen_a_thread_closed_during_the_read(tmp_path: Path) -> None:
    script = tmp_path / "history.py"
    script.write_text(textwrap.dedent("""\
        import json, pathlib, time
        pathlib.Path("reading").touch()
        deadline = time.monotonic() + 10
        while not pathlib.Path("release").exists():
            assert time.monotonic() < deadline
            time.sleep(.02)
        print(json.dumps({"session": "session", "history": [{"turn": {"id": "turn", "status": "completed"},
            "items": [{"turnId": "turn", "item": {"type": "agentMessage", "phase": "final_answer",
                                                    "text": "Earlier work finished"}}]}]}))
    """), encoding="utf-8")
    client = make_python_cli(tmp_path / "bin", script, name="history")
    _run_board(tmp_path, f"""
        import threading, time
        tid = "T1"
        row = dict(id=tid, cloud=True, cloudProvider="codex", cloudSid="session", cwd=str(config.DATA),
                   status="need", run="idle", runId="run", needs=cloudturns.WAIT)
        msg = dict(id="notice", thread=tid, state="queued", principal="board", text="an earlier automatic notice")
        store.state.update(threads={{tid: row}}, messages=[msg])
        path = cloudturns.guard(tid)
        cloudturns.claim(dict(thread=tid, message="notice", run="run", session="session", request_guard=str(path)))
        cloudturns.receipt(path, turn="turn")
        cloudturns.completed(path)

        results = []
        reader = threading.Thread(target=lambda: results.append(cloudobserve._reconcile_collected(tid, {client!r})))
        reader.start()
        deadline = time.monotonic() + 10
        while not (config.DATA / "reading").exists():
            assert time.monotonic() < deadline
            time.sleep(.02)
        with store.lock:
            row["status"] = "done"
        (config.DATA / "release").touch()
        reader.join(timeout=10)
        assert results == [False], results
        assert row["status"] == "done" and msg["state"] == "queued", (row, msg)
    """)


def test_restart_checks_original_running_message_before_admitting_a_new_turn(tmp_path: Path) -> None:
    _run_board(tmp_path, """
        for tid in ("saved", "collected", "pending"):
            store.state["threads"][tid] = dict(id=tid, title=tid, engine="codex", cloud=True, cloudProvider="codex",
                runId=tid, run="running", pid=os.getpid(), pidStarted=peers.started(os.getpid()),
                status="working", driver="board", cwd=str(config.DATA))
            store.state["messages"].append(dict(id=tid, thread=tid, state="running", text="work", at=store.now(),
                **({"answer": "finished"} if tid == "saved" else {})))
            if tid != "saved":
                path = cloudturns.claim(dict(thread=tid, message=tid, run=tid, session="remote",
                                             request_guard=str(cloudturns.guard(tid))))
                if tid == "collected":
                    cloudturns.receipt(path, turn="original")
                    cloudturns.completed(path)
        store.flush()
    """)
    for _ in range(2):
        _run_board(tmp_path, """
            import subprocess
            app.reconcile_startup_state(store.state, set())
            threads = store.state["threads"]
            with subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as p:
                threads["busy"] = dict(id="busy", run="running", cloud=True, cloudProvider="codex")
                store.procs["busy"] = p
                assert app.continue_cut_off() == []
                del threads["busy"], store.procs["busy"]
            assert len(store.state["messages"]) == 3
            saved = next(m for m in store.state["messages"] if m["thread"] == "saved")
            assert (saved["state"], saved["answer"]) == ("answered", "finished")
            assert not threads["saved"].get("cutOff")
            assert cloudturns.collected_receipt("collected", "collected")["status"] == "completed"
            assert threads["pending"]["cutOff"] == "pending" and cloudturns.has_guard("pending")
            store.flush()
        """)

    # Read-only history becomes available later. Collect the original answer exactly once.
    script = tmp_path / "history.py"
    script.write_text("""
import json, sys
assert sys.argv[1] == "--board-observe"
if len(sys.argv) == 2:
    print("board-history-v1")
else:
    assert sys.argv[2:] == ["remote", "original"]
    print(json.dumps({"session": "remote", "history": [
        {"turn": {"id": "original", "status": "completed"}, "items": [
            {"turnId": "original", "item": {"type": "agentMessage", "phase": "final_answer", "text": "recovered"}}]}]}))
""", encoding="utf-8")
    reader = make_python_cli(tmp_path / "bin", script, name="history")
    _run_board(tmp_path, f"""
        from board import watchdog
        store.state["threads"]["pending"]["hold"] = dict(by="user", why="paused")
        assert watchdog.check_cloud_observe(exe={reader!r})["tombstonesReconciled"] == 1
        assert watchdog.check_cloud_observe(exe={reader!r})["tombstonesReconciled"] == 0
        assert app.continue_cut_off() == []
        saved = store.board_store().read_state()
        assert "cutOff" not in saved["threads"]["collected"]
        assert [(m["supersedes"], m["answer"]) for m in saved["messages"]
                if m["thread"] == "collected" and m["state"] == "answered"] == [("collected", "recovered")]
    """)


def _restart_with_receipt(data: Path, *, completed: bool, expired: bool = True) -> None:
    _run_board(data, """
        completed = os.environ["TEST_COMPLETED"] == "1"
        expired = os.environ["TEST_EXPIRED"] == "1"
        tid = "T27"
        store.state["threads"][tid] = dict(id=tid, title=tid, cloud=True, engine="codex", cloudProvider="codex",
            runId="run", run="running", pid=os.getpid(), status="working", driver="board", cwd=str(config.DATA))
        store.state["messages"].append(dict(id="original", thread=tid, state="running", text="work", at=store.now()))
        path = cloudturns.claim(dict(thread=tid, message="original", run="run",
            session="remote" if completed else "", request_guard=str(cloudturns.guard(tid))))
        if completed:
            cloudturns.receipt(path, turn="turn")
            cloudturns.completed(path)
        elif expired:
            import sqlite3
            with sqlite3.connect(config.DATA / "board.db") as db:
                db.execute("UPDATE runs SET created_at='2020-01-01T00:00:00Z' WHERE kind='guard'")
        store.flush()
    """, extra_env={"TEST_COMPLETED": str(int(completed)), "TEST_EXPIRED": str(int(expired))})


def test_expired_launch_without_session_needs_no_reader(tmp_path: Path) -> None:
    _restart_with_receipt(tmp_path, completed=False)
    _run_board(tmp_path, """
        from board import watchdog
        watchdog.check_cloud_observe(exe="")
        assert not cloudturns.has_guard("T27")
        assert cloudturns.seen(cloudturns.guard("T27"), "original")
        assert not store.state["threads"]["T27"].get("cutOff")
    """)


def test_unexpired_launch_without_session_stays_guarded(tmp_path: Path) -> None:
    # A launch still within its window can yet get its session: the watchdog keeps its guard and its message.
    _restart_with_receipt(tmp_path, completed=False, expired=False)
    _run_board(tmp_path, """
        from board import watchdog
        for _ in range(2):
            watchdog.check_cloud_observe(exe="")
            assert cloudturns.has_guard("T27")
            assert not cloudturns.seen(cloudturns.guard("T27"), "original")
        msg = next(m for m in store.state["messages"] if m["thread"] == "T27")
        assert msg["answer"] == store.CUT_OFF_ANSWER and store.state["threads"]["T27"]["cutOff"] == "original"
    """)


def test_switch_after_observer_retires_launch(tmp_path: Path) -> None:
    _restart_with_receipt(tmp_path, completed=False)
    _run_board(tmp_path, """
        from board import threads
        cloudobserve.observe("T27", "")
        with store.lock:
            assert not threads.change_engine("T27", "claude", "")
        assert store.state["threads"]["T27"]["engine"] == "claude"
        assert not store.state["threads"]["T27"].get("cutOff")
    """)


def test_completed_empty_turn_allows_fresh_continuation(tmp_path: Path) -> None:
    _restart_with_receipt(tmp_path, completed=True)
    script = tmp_path / "empty.py"
    script.write_text("""
import json
print(json.dumps({"session": "remote", "history": [
    {"turn": {"id": "turn", "status": "completed"}, "items": []}]}))
""", encoding="utf-8")
    reader = make_python_cli(tmp_path / "bin", script, name="history")
    _run_board(tmp_path, f"""
        assert cloudobserve._reconcile_collected("T27", {reader!r})
        t = store.state["threads"]["T27"]
        assert cloudturns.reason("T27", t, "original")
        assert app._resume_ready("T27", t, "original"), t
        assert t["cloudSid"] == "remote"
    """)


def test_unavailable_history_hands_off_once_after_observation_window(tmp_path: Path) -> None:
    _restart_with_receipt(tmp_path, completed=True)
    _run_board(tmp_path, """
        from board import watchdog
        t = store.state["threads"]["T27"]
        watchdog.check_cloud_observe(exe="")
        assert t["cutOff"] == "original" and not t.get("handoff")
        msg = next(m for m in store.state["messages"] if m["thread"] == "T27")
        msg["answeredAt"] = "2020-01-01T00:00:00Z"
        watchdog.check_cloud_observe(exe="")
        assert t["handoff"]["msg"] == "original" and not t.get("cutOff"), t
        assert not cloudobserve._reconcile_collected("T27", "")
        assert cloudturns.reason("T27", t, "original")
    """)


def test_ambiguous_answers_cannot_authorize_continuation(tmp_path: Path) -> None:
    _restart_with_receipt(tmp_path, completed=True)
    script = tmp_path / "ambiguous.py"
    script.write_text("""
import json
print(json.dumps({"session": "remote", "history": [
    {"turn": {"id": "turn", "status": "completed"}, "items": [
        {"turnId": "turn", "item": {"type": "agentMessage", "phase": "final_answer", "text": text}}
        for text in ("one", "two")]}]}))
""", encoding="utf-8")
    reader = make_python_cli(tmp_path / "bin", script, name="history")
    _run_board(tmp_path, f"""
        from board import threads
        assert not cloudobserve._reconcile_collected("T27", {reader!r})
        t = store.state["threads"]["T27"]
        assert not app._resume_ready("T27", t, "original")
        t.pop("cutOff")
        t["cloudObservedPending"] = "original"
        with store.lock:
            assert threads.change_engine("T27", "claude", "")
        assert t["cloudProvider"] == "codex"
    """)


def test_refused_move_off_the_cloud_leaves_thread_and_messages_unchanged(tmp_path: Path) -> None:
    _run_board(tmp_path, """
        import copy
        from board import threads
        for tid, provider, target in (("C", "codex", "claude"), ("A", "claude", "codex")):
            store.state["threads"][tid] = dict(id=tid, title=tid, engine=provider, cloud=True, cloudProvider=provider,
                cloudSid="previous", cloudPick="claude-opus-5-5", cloudNamed=True, run="idle", status="need",
                driver="board", cwd=str(config.DATA))
            store.state["messages"] += [
                dict(id=tid + "-next", thread=tid, state="queued", text="next", at=store.now(),
                     remoteWait=1.0, blockingTurn="old", alerted=True),
                # an earlier request still waits for its remote turn: the move off the cloud is refused
                dict(id=tid + "-earlier", thread=tid, state="stopped", text="earlier", at=store.now(), remoteWait=1.0)]
            view = lambda: copy.deepcopy((store.state["threads"][tid],
                                          [m for m in store.state["messages"] if m["thread"] == tid]))
            before = view()
            with store.lock:
                why = threads.change_engine(tid, target, "")
            assert why == "waiting for remote turn", why
            assert view() == before, (view(), before)
    """)


def test_local_choice_naming_another_engine_starts_a_fresh_conversation(tmp_path: Path) -> None:
    # The cloud session runs on Claude while the stored local choice still names Codex: choosing Claude keeps the
    # cloud session and never resumes the older local Claude conversation.
    _run_board(tmp_path, """
        from board import threads
        store.state["threads"]["T"] = t = dict(id="T", title="T", engine="codex", cloud=True, cloudProvider="claude",
            cloudSid="remote", ccid="older-local", run="idle", status="need", driver="board", cwd=str(config.DATA))
        with store.lock:
            assert threads.change_engine("T", "claude", "") == ""
        assert (t["engine"], t["cloudSid"]) == ("claude", "remote"), t
        assert "ccid" not in t, t
        t["ccid"] = "current"
        with store.lock:
            assert threads.change_engine("T", "claude", "") == ""      # nothing moves: the conversation stays
        assert t["ccid"] == "current"
    """)


def test_retried_run_does_not_report_its_earlier_failure_after_restart(tmp_path: Path) -> None:
    script = tmp_path / "slow.py"
    script.write_text("import sys, time\n"
                      "if '--version' in sys.argv:\n    print('2.1.999 (Claude Code)')\n    raise SystemExit\n"
                      "time.sleep(120)\n", encoding="utf-8")
    exe = make_python_cli(tmp_path / "bin", script, name="claude")
    pid_file = tmp_path / "run.pid"
    _run_board(tmp_path, f"""
        store.state["threads"]["T"] = t = dict(id="T", title="T", engine="claude", run="idle", status="need",
                                               driver="board", cwd=str(config.DATA))
        m = dict(id="m", thread="T", state="failed", text="work", at=store.now(),
                 answer="the earlier try failed", answeredAt=store.now())
        store.state["messages"].append(m)
        runs.start_run("T", m)
        assert t.get("run") == "running" and m["state"] == "running", (t, m)
        assert "answer" not in m and "answeredAt" not in m, m
        with store.lock:
            store.flush()
        open({str(pid_file)!r}, "w").write(str(t["pid"]))
        os._exit(0)                                # the board goes away while the run works
    """, extra_env={"BOARD_CLAUDE": exe})
    import signal
    pid = int(pid_file.read_text())
    os.kill(pid, signal.SIGTERM)
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except OSError:
            break
        time.sleep(0.1)
    _run_board(tmp_path, """
        m = next(m for m in store.state["messages"] if m["id"] == "m")
        assert (m["state"], m["answer"]) == ("stopped", store.CUT_OFF_ANSWER), m
        assert store.state["threads"]["T"]["cutOff"] == "m"
    """, extra_env={"BOARD_CLAUDE": exe})
