"""Zero-mock behavioral tests for T905 hardening on top of T904/T919."""
import json
import os
import pathlib
import subprocess
import sys
import textwrap

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEAD_PID = 2 ** 30 + 23


def _run_in_board(data: pathlib.Path, code: str, *, settings: dict | None = None,
                  timeout: int = 45) -> subprocess.CompletedProcess[str]:
    cfg = data / "board-settings.json"
    if settings is not None:
        cfg.write_text(json.dumps(settings), encoding="utf-8")
    elif not cfg.exists():
        cfg.write_text("{}", encoding="utf-8")
    env = dict(os.environ, BOARD_DATA=str(data), BOARD_SETTINGS=str(cfg), BOARD_CANARY="0", BOARD_NO_BROWSER="1")
    proc = subprocess.run(
        [sys.executable, "-I", "-c", f"import sys\nsys.path.insert(0, {str(ROOT)!r})\n" + textwrap.dedent(code)],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=timeout,
    )
    assert proc.returncode == 0, f"child exited {proc.returncode}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return proc


def test_reconcile_rearms_orphaned_cut_off_and_skips_superseded_or_held(tmp_path: pathlib.Path) -> None:
    """Orphaned CUT_OFF_ANSWER threads re-arm cutOff on restart while queued-after, held, and user-stopped threads do not."""
    data = tmp_path / "data"
    data.mkdir()

    def thread(tid: str, **kw: object) -> dict[str, object]:
        return {"id": tid, "title": tid, "goal": "g", "cwd": str(tmp_path), "driver": "board",
                "status": "need", "run": "idle", "options": [], **kw}

    threads = {
        "T_ORPHAN": thread("T_ORPHAN", engine="antigravity", cloud=True, cloudProvider="antigravity"),
        "T_SUPERSEDED": thread("T_SUPERSEDED", engine="codex"),
        "T_HELD": thread("T_HELD", engine="claude", hold={"why": "wait", "by": "user", "at": "2026-12-16T10:00:00Z", "stop": False}),
        "T_PROPOSED": thread("T_PROPOSED", engine="pi", held=True),
        "T_USTOP": thread("T_USTOP", engine="codex"),
        "HOLD_AGY": {"id": "HOLD_AGY", "driver": "board", "status": "working", "run": "running",
                     "engine": "antigravity", "cloud": True, "cloudProvider": "antigravity"},
    }
    messages = [
        {"id": "m-orphan", "thread": "T_ORPHAN", "text": "work", "state": "stopped",
         "answer": "the run ended while the board was down.", "answeredAt": "2026-12-16T10:00:00Z"},
        {"id": "m-old-run", "thread": "T_SUPERSEDED", "text": "old", "state": "running", "live": "partial"},
        {"id": "m-new-q", "thread": "T_SUPERSEDED", "text": "new", "state": "queued"},
        {"id": "m-held", "thread": "T_HELD", "text": "work", "state": "stopped",
         "answer": "the run ended while the board was down.", "answeredAt": "2026-12-16T10:00:00Z"},
        {"id": "m-prop", "thread": "T_PROPOSED", "text": "work", "state": "stopped",
         "answer": "the run ended while the board was down.", "answeredAt": "2026-12-16T10:00:00Z"},
        {"id": "m-ustop", "thread": "T_USTOP", "text": "work", "state": "stopped",
         "answer": "stopped by you.", "answeredAt": "2026-12-16T10:00:00Z"},
    ]
    (data / "state.json").write_text(json.dumps({"threads": threads, "messages": messages, "permissions": []}), encoding="utf-8")

    _run_in_board(data, """
        import subprocess, sys
        from board import app, store

        app.reconcile_startup_state(store.state, set())
        ts = store.state["threads"]
        assert ts["T_ORPHAN"].get("cutOff") == "m-orphan", ts["T_ORPHAN"]
        assert "cutOff" not in ts["T_SUPERSEDED"], ts["T_SUPERSEDED"]
        old_msg = next(m for m in store.state["messages"] if m["id"] == "m-old-run")
        assert old_msg["state"] == "stopped" and "live" not in old_msg
        assert "cutOff" not in ts["T_HELD"], ts["T_HELD"]
        assert "cutOff" not in ts["T_PROPOSED"], ts["T_PROPOSED"]
        assert "cutOff" not in ts["T_USTOP"], ts["T_USTOP"]

        with subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as holder:
            store.procs["HOLD_AGY"] = holder
            assert app.continue_cut_off() == ["T_ORPHAN"]
            assert "cutOff" not in ts["T_ORPHAN"]
            assert ts["T_ORPHAN"].get("slotWait")
            assert ts["T_ORPHAN"]["retry"]["lastFailure"] == "cloud-restart"
            assert ts["T_ORPHAN"]["retry"]["attempts"] == 1
    """, settings={"cloud_runs_max": {"antigravity": 1}})


def test_broke_off_and_auto_continue_respect_non_stop_hold_and_held(tmp_path: pathlib.Path) -> None:
    """Re-attached runs that break off and auto_continue never schedule retries for held or proposed threads."""
    data = tmp_path / "data"
    data.mkdir()
    _run_in_board(data, f"""
        import pathlib
        from board import runs, stops, store

        for tid, extra in (
            ("T_HOLD", {{"hold": {{"why": "paused", "by": "user", "at": store.now(), "stop": False}}}}),
            ("T_PROP", {{"held": True}}),
        ):
            log = store.config.LOGS / f"{{tid}}-r1.jsonl"
            log.write_text("", encoding="utf-8")
            t = {{"id": tid, "title": tid, "cwd": {str(tmp_path)!r}, "driver": "board",
                  "engine": "claude", "status": "working", "run": "running", "runId": "r1",
                  "pid": {DEAD_PID}, "log": str(log), "options": [], **extra}}
            stops.normalize_thread(t)
            m = {{"id": f"m-{{tid}}", "thread": tid, "text": "work", "state": "running", "at": store.now()}}
            store.state["threads"][tid] = t
            store.state["messages"].append(m)
            store.procs[tid] = type("P", (), {{"pid": {DEAD_PID}}})()
            runs._read_run(tid, m, {DEAD_PID}, log, runs.RunActivity(), runs.steer.ReplyWatch(), True)
            assert m["state"] == "failed" and m.get("brokeOff") is True
            assert "autoContinue" not in t, f"{{tid}} must not schedule autoContinue while held"
            assert t["status"] == "need", f"{{tid}} should stay need, got {{t['status']}}"

            # Explicit auto_continue call must also stop cleanly without enqueueing:
            before = len(store.state["messages"])
            runs.auto_continue(tid, m["id"], 1)
            assert len(store.state["messages"]) == before
    """)


def test_cloud_recovery_keeps_an_earlier_answer_without_matching_receipt_blocked(tmp_path: pathlib.Path) -> None:
    """An earlier answer, even with normalized closing lines, cannot identify the interrupted request."""
    data = tmp_path / "data"
    data.mkdir()
    _run_in_board(data, f"""
        import json
        from board import app, cloudobserve, cloudturns, store, textrules

        tid = "T905_DEDUP"
        raw_remote = "Fixed it. DONE: patched LEFT: none NEEDS YOU: nothing"
        stored_answer = textrules.split_closing(raw_remote)
        assert stored_answer != raw_remote  # confirms closing lines were split when stored

        t = {{"id": tid, "title": "dedup", "cwd": {str(tmp_path)!r}, "driver": "board",
              "cloud": True, "engine": "codex", "cloudProvider": "codex", "cloudSid": "sess-dedup",
              "run": "idle", "runId": "r2", "status": "need", "needs": cloudturns.WAIT, "cutOff": "m2"}}
        m1 = {{"id": "m1", "thread": tid, "text": "first", "state": "answered",
               "answer": stored_answer, "answeredAt": store.now()}}
        m2 = {{"id": "m2", "thread": tid, "text": "second", "state": "stopped",
               "answer": store.CUT_OFF_ANSWER, "answeredAt": store.now()}}
        store.state["threads"][tid] = t
        store.state["messages"].extend([m1, m2])
        store.flush()

        guard = cloudturns.guard(tid)
        guard.mkdir(parents=True)
        record = {{"thread": tid, "message": "m2", "run": "r2", "provider": "codex",
                   "session": "sess-dedup", "status": "unknown", "watcher_pid": {DEAD_PID}}}
        (guard / "request.json").write_text(json.dumps(record), encoding="utf-8")

        info = cloudturns.request_info(tid)
        assert info["can_abandon"], info
        history = {{
            "session": "sess-dedup",
            "history": [
                {{"turn": {{"id": "turn-1", "status": "completed"}}, "items": [
                    {{"turnId": "turn-1", "item": {{"type": "agentMessage", "phase": "final_answer", "text": raw_remote}}}},
                ]}},
            ],
        }}
        cloudobserve._apply_history(tid, info, record, history)
        assert not guard.exists(), "guard should be reconciled"
        assert not t.get("hold"), "must not force hold"
        assert t.get("cutOff") == "m2"
        assert m2["state"] == "stopped" and m2["answer"] == store.CUT_OFF_ANSWER, "must not duplicate m1's answer"
        assert cloudturns.has_guard(tid)
        assert cloudturns.reason(tid, t) == cloudturns.WAIT
        assert app._resume_ready(tid, t, "m2") is False
    """)


def test_acl_grants_access_recognizes_modify_equivalent_rights(tmp_path: pathlib.Path) -> None:
    """agents._acl_grants_access recognizes GA, W+R, WD+RD, and GW+GR modify-equivalent rights while failing closed on DENY/RX."""
    data = tmp_path / "data"
    data.mkdir()
    _run_in_board(data, """
        from board import agents

        sid = "S-1-5-21-1-2-3-1001"
        assert agents._acl_grants_access(r"C:\\repo NT AUTHORITY\\Authenticated Users:(OI)(CI)(GA)", sid, "alice")
        assert agents._acl_grants_access(r"C:\\repo NT AUTHORITY\\Authenticated Users:(OI)(CI)(R,W)", sid, "alice")
        assert agents._acl_grants_access(r"C:\\repo PC\\alice:(OI)(CI)(RD,WD)", sid, "alice")
        assert agents._acl_grants_access(r"C:\\repo BUILTIN\\Administrators:(OI)(CI)(GR,GW)", sid, "alice", admin_enabled=True)
        assert not agents._acl_grants_access(r"C:\\repo BUILTIN\\Administrators:(OI)(CI)(GR,GW)", sid, "alice", admin_enabled=False)
        assert not agents._acl_grants_access(r"C:\\repo NT AUTHORITY\\Authenticated Users:(OI)(CI)(RX)", sid, "alice")
        assert not agents._acl_grants_access(r"C:\\repo OWNER RIGHTS:(OI)(CI)(GA)", sid, "alice")
        assert not agents._acl_grants_access(
            "C:\\\\repo NT AUTHORITY\\\\Authenticated Users:(OI)(CI)(R,W)\\n"
            "        NT AUTHORITY\\\\Authenticated Users:(DENY)(W)",
            sid, "alice",
        )
    """)


def test_exhausted_cloud_restart_is_not_rearmed_on_next_boot(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    _run_in_board(data, """
        from board import limits, retries, store
        t = dict(id="T1", cloud=True, cloudProvider="claude", engine="claude", cwd=".",
                 status="need", run="idle", driver="board", title="restart")
        retries.record(t, "run", "silence", len(limits.RETRY_SECS_RUN))
        m = dict(id="m", thread="T1", text="work", state="stopped", answer=store.CUT_OFF_ANSWER)
        store.state.update(threads={"T1": t}, messages=[m], permissions=[])
        store.flush()
    """)
    for _ in range(2):
        _run_in_board(data, """
            from board import app, store
            app.reconcile_startup_state(store.state, set())
            assert not app.continue_cut_off()
            t = store.state["threads"]["T1"]
            assert not t.get("cutOff") and not t["needs"] and t["handoff"]["msg"] == "m"
            assert t["retry"]["lastFailure"] == "cloud-restart" and not t["retry"]["nextTry"]
            assert len(store.state["messages"]) == 1
            assert sum(e["decision"] == "handoff" for e in store.state["orchEvents"]["pending"]) == 1
            store.flush()
        """)
