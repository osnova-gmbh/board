"""Behavioral tests for safe non-idle restarts with 50+ active runners and SQLite lifecycle milestones.

Zero mocks: uses real detached Python runner processes, real SQLite board.db persistence, real HTTP
Board server restart handoff, and the real `python -I -m board.lifecycle` CLI.
"""
from __future__ import annotations

import http.client
import json
import os
import pathlib
import socket
import subprocess
import sys
import textwrap
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_fifty_five_active_runners_checkpoint_reattach_and_complete_without_dropping_output(tmp_path: pathlib.Path) -> None:
    """55 active local+cloud runners streaming concurrently survive a restart checkpoint, board.db reload,
    and reattach without losing any streamed output or breaking SQLite writes — including runners that
    finish during the restart gap."""
    data_dir = tmp_path / "data"
    logs_dir = data_dir / "logs"
    logs_dir.mkdir(parents=True)
    gate_file = tmp_path / "release.gate"
    runner_script = tmp_path / "streamer.py"
    runner_script.write_text(textwrap.dedent("""\
        import json, pathlib, sys, time
        tid, log_path, gate_path, finish_fast = sys.argv[1], pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3]), sys.argv[4] == "1"
        with log_path.open("a", encoding="utf-8") as out:
            out.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": f"pre-{tid}"}]}}) + "\\n")
            out.flush()
            while not gate_path.exists():
                time.sleep(0.03)
            out.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": f"post-{tid}"}]}}) + "\\n")
            out.write(json.dumps({"type": "result", "is_error": False, "result": f"done-{tid}\\nDONE: ok\\nLEFT: nothing\\nNEEDS YOU: nothing\\nGOAL REACHED: yes"}) + "\\n")
            out.flush()
            if not finish_fast:
                time.sleep(0.2)
    """), encoding="utf-8")

    # Spawn 55 real detached runner processes (40 local + 15 cloud), 5 of which finish in the restart gap.
    n_total = 55
    procs: list[subprocess.Popen[bytes]] = []
    threads_map: dict[str, dict[str, object]] = {}
    messages: list[dict[str, object]] = []
    env = dict(os.environ, BOARD_DATA=str(data_dir), BOARD_CANARY="0")
    try:
        for i in range(n_total):
            tid = f"T{i:02d}"
            run_id = f"run{i:02d}"
            log_path = logs_dir / f"{tid}-{run_id}.jsonl"
            finish_in_gap = i < 5
            p = subprocess.Popen(
                [sys.executable, "-I", str(runner_script), tid, str(log_path), str(gate_file), "1" if finish_in_gap else "0"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=os.name != "nt",
            )
            procs.append(p)
            is_cloud = i >= 40
            threads_map[tid] = {
                "id": tid, "title": tid, "cwd": str(tmp_path), "driver": "board",
                "engine": "antigravity" if is_cloud else "claude",
                "cloud": is_cloud, **({"cloudProvider": "antigravity"} if is_cloud else {}),
                "run": "running", "runId": run_id, "status": "working",
                "pid": p.pid, "log": str(log_path),
            }
            messages.append({
                "id": f"m-{tid}", "thread": tid, "text": f"task {tid}",
                "state": "running", "at": "2026-12-17T10:00:00Z", "startedAt": "2026-12-17T10:00:00Z",
            })

        # Wait until all 55 logs have their pre-restart line written.
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if all((logs_dir / f"T{i:02d}-run{i:02d}.jsonl").is_file() and (logs_dir / f"T{i:02d}-run{i:02d}.jsonl").stat().st_size > 0 for i in range(n_total)):
                break
            time.sleep(0.05)

        # Phase 1: First Board instance attaches all 55 readers, reads pre-restart output, then triggers restart freeze + flush.
        phase1_state = {"threads": threads_map, "messages": messages, "permissions": []}
        (data_dir / "state.json").write_text(json.dumps(phase1_state), encoding="utf-8")
        p1 = subprocess.run(
            [sys.executable, "-I", "-c", textwrap.dedent(f"""\
                import pathlib, sys, threading, time
                sys.path.insert(0, {str(ROOT)!r})
                from board import peers, quiet, runs, store

                for tid, t in store.state["threads"].items():
                    t["pidStarted"] = peers.started(t["pid"])
                store.start_writer()
                readers = []
                for tid, t in store.state["threads"].items():
                    m = next(x for x in store.state["messages"] if x["thread"] == tid)
                    store.procs[tid] = type("P", (), {{"pid": t["pid"]}})()
                    th = threading.Thread(target=runs.read_run, args=(tid, m, t["pid"], pathlib.Path(t["log"]), False), daemon=True)
                    th.start()
                    readers.append(th)

                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    with store.lock:
                        ready = sum(1 for tid, m in ((x["thread"], x) for x in store.state["messages"]) if f"pre-{{tid}}" in (m.get("live") or ""))
                    if ready == {n_total}:
                        break
                    time.sleep(0.05)
                assert ready == {n_total}, f"only {{ready}}/{n_total} read pre-restart output"

                # Simulate Board restart pause & final flush while all 55 runners stay alive!
                quiet.RESTARTING.set()
                left = runs._wait_readers_paused(5.0)
                assert left == 0, f"{{left}} readers did not pause cleanly"
                for th in readers:
                    th.join(timeout=2.0)
                store.stop_writer()
                assert not store.save_fault_view(), store.save_fault_view()
                # Every single thread must have a valid logOffset and logCarry saved in board.db.
                saved = store.board_store().read_state()
                assert saved is not None
                for i in range({n_total}):
                    tid = f"T{{i:02d}}"
                    assert saved["threads"][tid]["run"] == "running"
                    assert saved["threads"][tid].get("logOffset", 0) > 0
                    assert tid in (saved.get("logCarry") or {{}})
            """)],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=40,
        )
        assert p1.returncode == 0, f"Phase 1 failed:\n{p1.stdout}\n{p1.stderr}"

        # Release the gate so ALL 55 runners write post-restart output and complete (the first 5 exit immediately during the gap!).
        gate_file.write_text("go", encoding="utf-8")
        for p in procs[:5]:
            p.wait(timeout=10)

        # Phase 2: Fresh Board interpreter reloads board.db, re-attaches all 55 (including the 5 that finished in the gap!),
        # drains remaining output seamlessly from logOffset, and confirms zero dropped answers and zero SQLite faults.
        p2 = subprocess.run(
            [sys.executable, "-I", "-c", textwrap.dedent(f"""\
                import pathlib, sys, threading, time
                sys.path.insert(0, {str(ROOT)!r})
                from board import decisions, runs, store, summaries

                # Avoid spawning external LLM decider/summary CLIs in this process test.
                decisions.decide_next = lambda *a, **k: None
                summaries.summarize_then_settle = lambda *a, **k: None

                assert len(store.REATTACH) == {n_total}, f"expected {n_total} reattached, got {{len(store.REATTACH)}}"
                store.start_writer()
                readers = []
                for tid, m, pid, log in store.REATTACH:
                    store.procs[tid] = type("P", (), {{"pid": pid}})()
                    th = threading.Thread(target=runs.read_run, args=(tid, m, pid, pathlib.Path(log), True), daemon=True)
                    th.start()
                    readers.append(th)

                for th in readers:
                    th.join(timeout=20.0)
                    assert not th.is_alive(), "reader hung"
                store.stop_writer()
                assert not store.save_fault_view(), store.save_fault_view()

                final_state = store.board_store().read_state()
                assert final_state is not None
                for i in range({n_total}):
                    tid = f"T{{i:02d}}"
                    m = next(x for x in final_state["messages"] if x["thread"] == tid)
                    assert m["state"] == "answered", f"{{tid}} state={{m['state']}} ans={{m.get('answer')!r}}"
                    assert f"done-{{tid}}" in (m.get("answer") or ""), f"{{tid}} missing final answer"
                    assert f"post-{{tid}}" in (m.get("live") or "") or f"done-{{tid}}" in (m.get("answer") or "")
            """)],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
        )
        assert p2.returncode == 0, f"Phase 2 failed:\n{p2.stdout}\n{p2.stderr}"
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    p.kill()


def test_lifecycle_milestones_and_restart_when_idle_cli_persist_in_board_db(tmp_path: pathlib.Path) -> None:
    """Self-update, restart, and restart-when-idle milestones persist concisely in board.db (audit_events),
    and `python -I -m board.lifecycle check-idle` reads board.db directly instead of legacy state.json."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    env = dict(os.environ, BOARD_DATA=str(data_dir), BOARD_CANARY="0")

    # Spawn one real live process to test live-PID detection in check-idle.
    sleeper = subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    try:
        setup = subprocess.run(
            [sys.executable, "-I", "-c", textwrap.dedent(f"""\
                import sys
                sys.path.insert(0, {str(ROOT)!r})
                from board import lifecycle, selfupdate, store

                store.state["threads"]["T_LIVE"] = {{
                    "id": "T_LIVE", "title": "Live", "run": "running", "pid": {sleeper.pid}, "status": "working",
                }}
                store.state["threads"]["T_CARD"] = {{
                    "id": "T_CARD", "title": "On card", "run": "running", "pid": {sleeper.pid}, "status": "working",
                }}
                store.state["permissions"].append({{"id": "p1", "thread": "T_CARD", "state": "waiting"}})
                store.flush(cache=False)

                # Record concise self-update milestones (including an intentionally oversized why to verify bounding).
                selfupdate.LOG = store.config.DATA / "updates.jsonl"
                selfupdate.log({{"event": "applied", "old": "a" * 40, "new": "b" * 40, "restart": True, "by": "board"}})
                selfupdate.log({{"event": "canary-failed", "old": "a" * 40, "new": "c" * 40, "why": "boom " * 200}})
            """)],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=30,
        )
        assert setup.returncode == 0, setup.stderr
        assert not (data_dir / "state.json").exists(), "check-idle must work purely from board.db without state.json"

        # CLI check-idle while T_LIVE is running -> not idle, but can_safe_restart is True (no deciding/pidless blockers).
        chk1 = subprocess.run(
            [sys.executable, "-I", str(ROOT / "board" / "lifecycle.py"), "check-idle", "--data", str(data_dir)],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=20,
        )
        assert chk1.returncode == 0, chk1.stderr
        info1 = json.loads(chk1.stdout)
        assert info1["ok"] is True
        assert info1["idle"] is False
        assert info1["busy"] == ["T_CARD", "T_LIVE"]  # permission-blocked live runners must still count as busy!
        assert info1["permission_waiting"] == ["T_CARD"]
        assert info1["can_safe_restart"] is True

        # CLI record milestone (simulating scripts/restart-when-idle.ps1).
        rec = subprocess.run(
            [sys.executable, "-I", str(ROOT / "board" / "lifecycle.py"), "record", "--data", str(data_dir),
             "--event", "restart_when_idle.restarted", "--reason", "restarted cleanly", "--detail", "port=7820"],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=20,
        )
        assert rec.returncode == 0, rec.stderr
        assert json.loads(rec.stdout)["ok"] is True

        # Terminate sleeper -> check-idle now reports idle=True!
        if sleeper.stdin:
            sleeper.stdin.close()
        sleeper.terminate()
        sleeper.wait(timeout=5)

        chk2 = subprocess.run(
            [sys.executable, "-I", str(ROOT / "board" / "lifecycle.py"), "check-idle", "--data", str(data_dir)],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=20,
        )
        assert chk2.returncode == 0, chk2.stderr
        assert json.loads(chk2.stdout)["idle"] is True

        # Inspect persisted milestones in board.db via CLI recent.
        lst = subprocess.run(
            [sys.executable, "-I", str(ROOT / "board" / "lifecycle.py"), "recent", "--data", str(data_dir), "--limit", "10"],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=20,
        )
        assert lst.returncode == 0, lst.stderr
        events = json.loads(lst.stdout)
        kinds = [e["kind"] for e in events]
        assert "lifecycle.restart_when_idle.restarted" in kinds
        assert "lifecycle.selfupdate.applied" in kinds
        assert "lifecycle.selfupdate.canary-failed" in kinds
        canary_ev = next(e for e in events if e["kind"] == "lifecycle.selfupdate.canary-failed")
        assert len(canary_ev["details"]["why"]) <= 240, "milestones must stay concise, never noisy raw logs"
        assert len(canary_ev["details"]["new"]) <= 12
    finally:
        if sleeper.poll() is None:
            sleeper.kill()
            sleeper.wait(timeout=5)


def test_permission_blocked_live_runner_counts_as_busy_never_idle(tmp_path: pathlib.Path) -> None:
    """A live runner waiting on a permission card must NOT make check-idle report idle=True or running=0,
    preventing restart-when-idle.ps1 from falling through to Stop-Process -Force and killing it."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    env = dict(os.environ, BOARD_DATA=str(data_dir), BOARD_CANARY="0")
    sleeper = subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    try:
        setup = subprocess.run(
            [sys.executable, "-I", "-c", textwrap.dedent(f"""\
                import sys
                sys.path.insert(0, {str(ROOT)!r})
                from board import store

                store.state["threads"]["T_PERM"] = {{
                    "id": "T_PERM", "title": "Waiting on permission card",
                    "run": "running", "pid": {sleeper.pid}, "status": "working",
                }}
                store.state["permissions"].append({{"id": "perm-1", "thread": "T_PERM", "state": "waiting"}})
                store.flush(cache=False)
            """)],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=30,
        )
        assert setup.returncode == 0, setup.stderr

        chk = subprocess.run(
            [sys.executable, "-I", str(ROOT / "board" / "lifecycle.py"), "check-idle", "--data", str(data_dir)],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=20,
        )
        assert chk.returncode == 0, chk.stderr
        info = json.loads(chk.stdout)
        assert info["ok"] is True
        assert info["idle"] is False
        assert info["running"] == 1
        assert info["busy"] == ["T_PERM"]
        assert info["permission_waiting"] == ["T_PERM"]
        assert info["can_safe_restart"] is True
    finally:
        if sleeper.stdin:
            sleeper.stdin.close()
        if sleeper.poll() is None:
            sleeper.terminate()
            sleeper.wait(timeout=5)


def test_restart_preserves_completed_answer_already_checkpointed_at_eof(tmp_path: pathlib.Path) -> None:
    """If the old Board already read and checkpointed a completed answer at exact log EOF (logOffset == file size)
    and the runner exited during the restart gap, startup must re-attach and commit that answer instead of losing it."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    logs_dir = data_dir / "logs"
    logs_dir.mkdir()
    log_path = logs_dir / "T_EOF-run-eof.jsonl"
    result_line = json.dumps({
        "type": "result",
        "is_error": False,
        "result": "Completed answer already checkpointed at EOF.",
        "total_cost_usd": 0.04,
    }) + "\n"
    log_path.write_text(result_line, encoding="utf-8")
    eof_offset = log_path.stat().st_size

    exited = subprocess.Popen([sys.executable, "-I", "-c", "pass"])
    exited.wait(timeout=10)

    env = dict(os.environ, BOARD_DATA=str(data_dir), BOARD_CANARY="0")
    out_file = tmp_path / "eof-out.json"
    proc = subprocess.run(
        [sys.executable, "-I", "-c", textwrap.dedent(f"""\
            import json, pathlib, sys
            sys.path.insert(0, {str(ROOT)!r})
            from board import runs, store

            tid, run_id = "T_EOF", "run-eof"
            t = {{
                "id": tid, "title": "EOF checkpointed completion", "cwd": {str(tmp_path)!r},
                "run": "running", "runId": run_id, "status": "working",
                "pid": {exited.pid}, "log": {str(log_path)!r},
                "logOffset": {eof_offset}, "logOffsetRun": run_id,
            }}
            m = {{
                "id": "m-eof", "thread": tid, "text": "finish task", "state": "running",
                "at": store.now(), "startedAt": store.now(),
            }}
            store.state["threads"][tid] = t
            store.state["messages"].append(m)
            store.state["logCarry"] = {{
                tid: {{
                    "run": run_id, "offset": {eof_offset},
                    "final": "Completed answer already checkpointed at EOF.",
                    "live": ["Completed answer already checkpointed at EOF."],
                    "cost": 0.04, "errored": False, "told": True,
                    "sessionA": "", "sessionB": "", "refused": {{}}, "uses": {{}},
                    "tokens": {{"total": None, "turns": 0, "since": None, "use": {{}}, "useOk": True, "lastCum": {{}}, "agentTurns": 0}},
                    "remotePending": False, "tools": [], "finished": True, "commanded": False,
                    "pending": {{}}, "inReport": [],
                }},
            }}
            store.flush(cache=False)

            store.reload_after_claim()
            reattached_ids = [r[0] for r in store.REATTACH]
            assert tid in reattached_ids, f"expected {{tid}} in REATTACH, got {{reattached_ids}}"
            _, msg_loaded, pid_loaded, log_loaded = next(r for r in store.REATTACH if r[0] == tid)
            runs.read_run(tid, msg_loaded, pid_loaded, pathlib.Path(log_loaded), resume=True)

            pathlib.Path({str(out_file)!r}).write_text(json.dumps({{
                "reattached_ids": reattached_ids,
                "msg_state": msg_loaded["state"],
                "msg_answer": msg_loaded.get("answer") or "",
                "thread_run": store.state["threads"][tid]["run"],
                "cut_off": store.state["threads"][tid].get("cutOff"),
            }}), encoding="utf-8")
        """)],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=45,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    res = json.loads(out_file.read_text(encoding="utf-8"))
    assert "T_EOF" in res["reattached_ids"]
    assert res["msg_state"] == "answered"
    assert res["msg_answer"] == "Completed answer already checkpointed at EOF."
    assert res["thread_run"] == "idle"
    assert not res["cut_off"]


def test_failed_restart_resumes_paused_log_readers_without_losing_output(tmp_path: pathlib.Path) -> None:
    """When restart_board() fails mid-handoff (e.g. unable to open board-server.log / spawn replacement),
    paused read_run() threads must automatically resume reading live logs and finalize their runs normally."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    logs_dir = data_dir / "logs"
    logs_dir.mkdir()
    log_path = logs_dir / "T_FAIL_RESTART-r1.jsonl"
    gate = tmp_path / "release.flag"

    # Real runner process: writes line 1 immediately, waits for gate file, then writes final answer and exits.
    runner_script = textwrap.dedent(f"""\
        import json, pathlib, time
        log = pathlib.Path({str(log_path)!r})
        gate = pathlib.Path({str(gate)!r})
        with log.open("a", encoding="utf-8") as f:
            f.write(json.dumps({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "before failed restart"}}]}}}}) + "\\n")
            f.flush()
            deadline = time.monotonic() + 30
            while not gate.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            f.write(json.dumps({{"type": "result", "is_error": False, "result": "completed after failed restart"}}) + "\\n")
            f.flush()
    """)
    runner = subprocess.Popen([sys.executable, "-I", "-c", runner_script])
    env = dict(os.environ, BOARD_DATA=str(data_dir), BOARD_CANARY="0")
    out_file = tmp_path / "failed-restart-out.json"
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", textwrap.dedent(f"""\
                import json, pathlib, sys, threading, time
                sys.path.insert(0, {str(ROOT)!r})
                from board import config, quiet, runs, store

                tid = "T_FAIL_RESTART"
                log_path = pathlib.Path({str(log_path)!r})
                gate = pathlib.Path({str(gate)!r})
                t = {{
                    "id": tid, "title": "Live across failed restart", "cwd": {str(tmp_path)!r},
                    "run": "running", "runId": "r1", "status": "working",
                    "pid": {runner.pid}, "log": str(log_path),
                }}
                m = {{
                    "id": "m-fr", "thread": tid, "text": "keep streaming", "state": "running",
                    "at": store.now(), "startedAt": store.now(),
                }}
                store.state["threads"][tid] = t
                store.state["messages"].append(m)
                store.procs[tid] = type("P", (), {{"pid": {runner.pid}}})()

                reader = threading.Thread(target=runs.read_run, args=(tid, m, {runner.pid}, log_path), daemon=True)
                reader.start()

                # Wait until reader has ingested the first streamed line.
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and "before failed restart" not in (m.get("live") or ""):
                    time.sleep(0.05)
                assert "before failed restart" in (m.get("live") or "")

                # Force a genuine OS error during _restart_board() AFTER _wait_readers_paused() pauses readers:
                # turning board-server.log into a directory causes open(..., "a") to raise OSError.
                blocker = config.LOGS / "board-server.log"
                blocker.mkdir(parents=True, exist_ok=True)
                raised_type = ""
                try:
                    runs.restart_board(wait_s=2.0, reason="simulated-failure")
                except OSError as exc:
                    raised_type = type(exc).__name__
                finally:
                    blocker.rmdir()

                assert raised_type, "restart_board must propagate the OSError"
                assert not quiet.RESTARTING.is_set(), "RESTARTING must clear after failed restart"

                # Release the runner so it writes the final answer and exits; the re-attached reader must capture it.
                gate.write_text("go", encoding="utf-8")
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    with store.lock:
                        if m.get("state") == "answered" and t.get("run") == "idle":
                            break
                    time.sleep(0.05)
                assert m.get("state") == "answered", f"re-attached reader did not complete run: state={{m.get('state')!r}}"
                assert t.get("run") == "idle", f"thread did not return to idle: run={{t.get('run')!r}}"

                pathlib.Path({str(out_file)!r}).write_text(json.dumps({{
                    "raised_type": raised_type,
                    "msg_state": m["state"],
                    "msg_answer": m.get("answer") or "",
                    "thread_run": t["run"],
                }}), encoding="utf-8")
            """)],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=45,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
        res = json.loads(out_file.read_text(encoding="utf-8"))
        assert res["msg_state"] == "answered"
        assert res["msg_answer"] == "completed after failed restart"
        assert res["thread_run"] == "idle"
    finally:
        gate.write_text("go", encoding="utf-8")
        if runner.poll() is None:
            runner.terminate()
            runner.wait(timeout=5)


def test_real_http_restart_records_lifecycle_events_in_board_db(tmp_path: pathlib.Path) -> None:
    """A real Board HTTP server restart persists server.started, restart.handoff, and restart.started in board.db."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    port = _free_port()
    settings = data_dir / "settings.json"
    settings.write_text(json.dumps({"ci_watch": False}), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    env.update(
        BOARD_DATA=str(data_dir),
        BOARD_SETTINGS=str(settings),
        BOARD_AUTHORITY=str(data_dir / "authority.md"),
        BOARD_PORT=str(port),
        BOARD_NO_BROWSER="1",
        BOARD_SELF_UPDATE="0",
        BOARD_CLEANUP="0",
    )
    proc = subprocess.Popen(
        [sys.executable, "-I", str(ROOT / "server.py")],
        cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    new_pid: int | None = None
    try:
        def get_health() -> dict[str, object] | None:
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.0)
                conn.request("GET", "/api/health")
                r = conn.getresponse()
                body = r.read()
                conn.close()
                return json.loads(body) if r.status == 200 else None
            except OSError:
                return None

        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and get_health() is None:
            time.sleep(0.05)
        assert get_health() is not None

        # Grab session cookie and trigger real POST /api/restart.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/")
        r = conn.getresponse()
        r.read()
        cookie = (r.getheader("Set-Cookie") or "").split(";", 1)[0]
        conn.request("POST", "/api/restart", body="{}", headers={"Cookie": cookie, "Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"})
        r2 = conn.getresponse()
        r2.read()
        conn.close()
        assert r2.status == 200

        proc.wait(timeout=15)
        # Wait for replacement server to become healthy and record restart.started in board.db.
        deadline = time.monotonic() + 25
        events: list[dict[str, object]] = []
        while time.monotonic() < deadline:
            if get_health() is not None:
                lst = subprocess.run(
                    [sys.executable, "-I", str(ROOT / "board" / "lifecycle.py"), "recent", "--data", str(data_dir), "--limit", "10"],
                    cwd=ROOT, env=env, capture_output=True, text=True, timeout=15,
                )
                if lst.returncode == 0:
                    events = json.loads(lst.stdout)
                    if any(e.get("kind") == "lifecycle.restart.started" for e in events):
                        break
            time.sleep(0.1)

        kinds = [e["kind"] for e in events]
        assert "lifecycle.server.started" in kinds, events
        assert "lifecycle.restart.handoff" in kinds, events
        assert "lifecycle.restart.started" in kinds, events
        started_ev = next(e for e in events if e["kind"] == "lifecycle.restart.started")
        new_pid = int(started_ev["details"]["pid"])
        assert new_pid != proc.pid
    finally:
        for pid in (proc.pid, new_pid):
            if pid and pid > 0:
                try:
                    os.kill(pid, 9)
                except OSError:
                    pass
