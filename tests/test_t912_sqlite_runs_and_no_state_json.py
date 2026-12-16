"""Zero-mock tests for SQLite runs table migration, guard versioning, observation, copy-paste and dropping state.json writes."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import textwrap

ROOT = Path(__file__).resolve().parents[1]


def run_board(data: Path, code: str, *, check: bool = True) -> subprocess.CompletedProcess[str]:
    settings = data / "settings.json"
    if not settings.exists():
        settings.write_text('{"local_runs_max": 1}', encoding="utf-8")
    env = dict(os.environ, BOARD_DATA=str(data), BOARD_SETTINGS=str(settings), BOARD_CANARY="0")
    script = (
        "import sys; sys.path.insert(0, '.')\n"
        "from board import cloudobserve, cloudturns, config, delivery, store\n"
        "from board.db import SqliteBoardStore\n"
        + textwrap.dedent(code)
    )
    return subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=check,
    )


def _h(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def test_zero_state_json_writes_and_legacy_input_only(tmp_path):
    legacy_state = {
        "threads": {"T1": {"id": "T1", "title": "migrated", "status": "need", "run": "idle"}},
        "messages": [{"id": "m1", "thread": "T1", "state": "answered", "text": "hi", "answer": "hello"}],
        "permissions": [],
    }
    legacy_bytes = json.dumps(legacy_state).encode("utf-8")
    state_json = tmp_path / "state.json"
    state_json.write_bytes(legacy_bytes)

    run_board(tmp_path, """
        assert store.state["threads"]["T1"]["title"] == "migrated"
        store.state["threads"]["T1"]["title"] = "updated-in-sqlite"
        store.save_and_push()
        store.flush()
        assert not store.pending_file().exists()
        assert not config.STATE_FILE.with_suffix(".tmp").exists()
        assert store.save_problem() == ""
    """)
    # Legacy state.json was never rewritten (0 bytes written to state.json).
    assert state_json.read_bytes() == legacy_bytes

    # Restart loads the updated state from board.db, ignoring untouched legacy state.json.
    run_board(tmp_path, """
        assert store.state["threads"]["T1"]["title"] == "updated-in-sqlite"
        assert store.state["messages"][0]["answer"] == "hello"
    """)

    # Fresh data directory without state.json never creates state.json on save_and_push / flush.
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    run_board(fresh, """
        store.state["threads"]["T2"] = {"id": "T2", "title": "fresh", "status": "need", "run": "idle"}
        store.save_and_push()
        store.flush()
        assert not config.STATE_FILE.exists()
        assert not store.pending_file().exists()
        assert store.load()["threads"]["T2"]["title"] == "fresh"
    """)
    assert not (fresh / "state.json").exists()
    assert not (fresh / "state.pending.json").exists()

    # Explicit export CLI still exports full JSON on demand.
    exported = fresh / "explicit-export.json"
    result = subprocess.run(
        [sys.executable, "-m", "board.db", "export", str(fresh / "board.db"), str(exported)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.returncode == 0
    assert json.loads(exported.read_text(encoding="utf-8"))["threads"]["T2"]["title"] == "fresh"


def test_legacy_cloud_requests_and_history_sqlite_migrate_on_load(tmp_path):
    cr = tmp_path / "cloud-requests"
    # 1. Valid active guard for T1
    t1_dir = cr / _h("T1")
    t1_dir.mkdir(parents=True)
    t1_rec = {
        "thread": "T1", "message": "m1", "run": "r1", "session": "sid-1",
        "model": "gpt", "environment": "env-1", "provider": "codex",
        "status": "unknown", "watcher_pid": 1073741831, "turn": "turn-1",
    }
    (t1_dir / "request.json").write_text(json.dumps(t1_rec), encoding="utf-8")

    # 2. Torn damaged guard for T2
    t2_dir = cr / _h("T2")
    t2_dir.mkdir(parents=True)
    (t2_dir / "request.json").write_text("{", encoding="utf-8")

    # 3. Empty damaged guard directory for T3
    t3_dir = cr / _h("T3")
    t3_dir.mkdir(parents=True)

    # 4. Collected message replay marker for T4 / m4
    collected_dir = cr / "collected"
    collected_dir.mkdir(parents=True)
    (collected_dir / f"{_h('T4')}-{_h('m4')}.json").write_text(
        json.dumps({"thread": "T4", "message": "m4", "run": "r4", "status": "completed", "at": "2026-01-01T00:00:00Z"}),
        encoding="utf-8",
    )

    # 5. Released abandoned run archive for T5 / r5
    abandoned_dir = cr / "abandoned" / f"{_h('T5')}-{_h('r5')}"
    (abandoned_dir / "guard").mkdir(parents=True)
    (abandoned_dir / "request.json").write_text(
        json.dumps({
            "thread": "T5", "message": "m5", "run": "r5", "provider": "codex",
            "status": "abandoned", "remote_status": "unknown", "by": "user",
            "at": "2026-01-02T00:00:00Z", "blocked_messages": ["m5", "m5b"],
        }),
        encoding="utf-8",
    )
    (abandoned_dir / "released.json").write_text(
        json.dumps({"run": "r5", "at": "2026-01-02T00:00:01Z"}), encoding="utf-8"
    )
    (abandoned_dir / "guard" / "request.json").write_text(
        json.dumps({"thread": "T5", "run": "r5", "message": "m5"}), encoding="utf-8"
    )

    # 6. Legacy history.sqlite3 + history.required fence for T6
    hist_db = cr / "history.sqlite3"
    with sqlite3.connect(hist_db) as con:
        con.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT)")
        con.execute("INSERT INTO metadata VALUES ('identity', 'legacy-fence-1')")
        con.execute("CREATE TABLE receipts (kind TEXT, key TEXT, payload TEXT, PRIMARY KEY(kind,key))")
        con.execute(
            "INSERT INTO receipts VALUES ('message', ?, ?)",
            (f"{_h('T6')}-{_h('m6')}", json.dumps({"thread": "T6", "message": "m6", "status": "completed"})),
        )
        con.execute(
            "INSERT INTO receipts VALUES ('run', ?, ?)",
            (f"{_h('T6')}-{_h('r6')}", json.dumps({"thread": "T6", "run": "r6", "by": "user", "status": "abandoned"})),
        )
    (cr / "history.required").write_text(json.dumps({"identity": "legacy-fence-1"}), encoding="utf-8")

    # Seed legacy state.json with threads so request_info / reason can inspect them.
    seed = {
        "threads": {
            tid: {"id": tid, "cloud": True, "cloudProvider": "codex", "run": "idle", "status": "need", "cwd": str(tmp_path)}
            for tid in ("T1", "T2", "T3", "T4", "T5", "T6")
        },
        "messages": [],
        "permissions": [],
    }
    (tmp_path / "state.json").write_text(json.dumps(seed), encoding="utf-8")

    run_board(tmp_path, """
        # On load, every legacy file was migrated into board.db's runs table and cleaned off disk.
        assert not (config.DATA / "cloud-requests").exists()

        assert cloudturns.has_guard("T1")
        assert cloudturns.get_guard("T1")["turn"] == "turn-1"
        assert "unresolved" in cloudturns.reason("T1", store.state["threads"]["T1"])

        info2 = cloudturns.request_info("T2")
        assert info2["available"] and info2["damaged"] and not info2["can_abandon"]
        info3 = cloudturns.request_info("T3")
        assert info3["available"] and info3["damaged"] and not info3["can_abandon"]

        assert cloudturns.seen("T4", "m4")
        assert "blocked" in cloudturns.reason("T4", store.state["threads"]["T4"], "m4")

        assert cloudturns.retired("T5", "r5")
        assert cloudturns.seen("T5", "m5") and cloudturns.seen("T5", "m5b")
        ab5 = cloudturns.get_abandoned("T5", "r5")
        assert ab5["by"] == "user" and ab5["guard"]["run"] == "r5" and ab5["released"]["run"] == "r5"

        assert cloudturns.seen("T6", "m6")
        assert cloudturns.retired("T6", "r6")
    """)


def test_v1_database_without_runs_table_upgrades_in_place_keeping_user_version_1(tmp_path):
    db_path = tmp_path / "board.db"
    # Build a legacy Phase 1 database (11 tables, user_version=1, no runs table).
    with sqlite3.connect(db_path) as con:
        con.executescript("""
            CREATE TABLE threads (id TEXT PRIMARY KEY, rev INTEGER NOT NULL, status TEXT, updated_at TEXT,
                                  owner_principal_id TEXT, body_json TEXT NOT NULL);
            CREATE TABLE messages (id TEXT PRIMARY KEY, thread_id TEXT REFERENCES threads(id), seq INTEGER NOT NULL,
                                   state TEXT, created_at TEXT, body_json TEXT NOT NULL);
            CREATE TABLE permissions (id TEXT PRIMARY KEY, thread_id TEXT REFERENCES threads(id), seq INTEGER NOT NULL,
                                      state TEXT, created_at TEXT, body_json TEXT NOT NULL);
            CREATE TABLE kv (key TEXT PRIMARY KEY, rev INTEGER NOT NULL, updated_at TEXT, value_json TEXT NOT NULL);
            CREATE TABLE principals (principal_id TEXT PRIMARY KEY, issuer TEXT NOT NULL, subject TEXT NOT NULL,
                                     kind TEXT, role TEXT, status TEXT, meta_json TEXT, revoked_at TEXT, UNIQUE(issuer, subject));
            CREATE TABLE capability_grants (grant_id TEXT PRIMARY KEY, principal_id TEXT REFERENCES principals(principal_id),
                                            capability TEXT, scope_json TEXT, revoked_at TEXT);
            CREATE TABLE inbox (seq INTEGER PRIMARY KEY, scope TEXT NOT NULL, principal_id TEXT NOT NULL, op TEXT NOT NULL,
                                idempotency_key TEXT NOT NULL, request_hash TEXT NOT NULL, expires_at TEXT, retain_until TEXT,
                                state TEXT NOT NULL, envelope_json TEXT NOT NULL, receipt_json TEXT NOT NULL, created_at TEXT,
                                UNIQUE(scope, principal_id, op, idempotency_key));
            CREATE TABLE outbox (delivery_id TEXT PRIMARY KEY, target_board TEXT, thread_id TEXT, request_id TEXT,
                                 expected_rev INTEGER, intent_sha256 TEXT, envelope_json TEXT, outcome TEXT,
                                 attempts INTEGER, next_attempt_at TEXT, expires_at TEXT, receipt_json TEXT, updated_at TEXT);
            CREATE TABLE changes (seq INTEGER PRIMARY KEY, thread_id TEXT, rev INTEGER, kind TEXT, summary_json TEXT, created_at TEXT);
            CREATE TABLE remote_threads (board_id TEXT, thread_id TEXT, rev INTEGER, status TEXT, title TEXT, needs TEXT,
                                         waiting_cards INTEGER, spend_usd REAL, last_seq INTEGER, updated_at TEXT, summary_json TEXT,
                                         PRIMARY KEY(board_id, thread_id));
            CREATE TABLE audit_events (seq INTEGER PRIMARY KEY, event_id TEXT UNIQUE, thread_id TEXT, actor_principal_id TEXT,
                                       effective_principal_id TEXT, correlation_id TEXT, causation_id TEXT, kind TEXT,
                                       payload_json TEXT, record_hash TEXT, created_at TEXT);
            PRAGMA user_version=1;
        """)
    run_board(tmp_path, """
        import sqlite3
        repo = SqliteBoardStore(config.DATA / "board.db")
        assert repo.get_run_guard("abc") is None
        with sqlite3.connect(repo.path) as con:
            assert con.execute("PRAGMA user_version").fetchone()[0] == 1
            tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert "runs" in tables
            indexes = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='runs'")}
            assert {"runs_kind_thread", "runs_thread_run", "runs_kind_status"}.issubset(indexes)
    """)


def test_guards_survive_crash_restart_and_db_copy_paste_with_zero_disk_files(tmp_path):
    machine_a = tmp_path / "machine-a"
    machine_b = tmp_path / "machine-b"
    machine_a.mkdir()
    machine_b.mkdir()

    # 1. Process A creates state, claims guard, updates receipt, and crashes via os._exit.
    crashed = run_board(machine_a, """
        import os
        t = {"id": "T912", "cloud": True, "cloudProvider": "codex", "run": "idle", "runId": "r1",
             "status": "need", "cwd": str(config.DATA), "cutOff": "m1"}
        m = {"id": "m1", "thread": "T912", "state": "stopped", "text": "ship it",
             "answer": store.CUT_OFF_ANSWER, "answeredAt": store.now()}
        store.state.update(threads={"T912": t}, messages=[m])
        store.flush()
        cfg = {"thread": "T912", "message": "m1", "run": "r1", "session": "sid-a",
               "model": "m", "environment": "env", "request_guard": str(cloudturns.guard("T912"))}
        handle = cloudturns.claim(cfg)
        v1 = cloudturns.guard_version("T912")
        cloudturns.receipt(handle, turn="turn-a", watcher_pid=1073741831)
        v2 = cloudturns.guard_version("T912")
        assert v1 != v2
        assert not (config.DATA / "cloud-requests").exists()
        assert not config.STATE_FILE.exists()
        os._exit(73)
    """, check=False)
    assert crashed.returncode == 73, crashed.stderr
    assert not (machine_a / "cloud-requests").exists()
    assert not (machine_a / "state.json").exists()

    # 2. Copy board.db (and any WAL sidecar if present) onto another machine directory.
    for name in ("board.db", "board.db-wal", "board.db-shm"):
        src = machine_a / name
        if src.exists():
            shutil.copy2(src, machine_b / name)

    # 3. Fresh interpreter on machine B sees the guard, blocks duplicate submission, observes terminal result,
    #    commits answer + replay tombstone, and still writes zero state.json / request.json files.
    run_board(machine_b, """
        t = store.state["threads"]["T912"]
        assert cloudturns.has_guard("T912")
        assert "unresolved" in cloudturns.reason("T912", t, "m1")
        info = cloudturns.request_info("T912")
        assert info["can_abandon"] and not info["damaged"] and info["run"] == "r1"
        rec = cloudturns.get_guard("T912")
        assert rec["session"] == "sid-a" and rec["turn"] == "turn-a"

        # Stale version cannot release the guard via _apply_history.
        stale_info = {**info, "version": "0" * 64}
        page = {"turn": {"id": "turn-a", "status": "completed"}, "items": [
            {"turnId": "turn-a", "item": {"type": "agentMessage", "phase": "final_answer", "text": "All done"}}]}
        history = {"session": "sid-a", "history": [page]}
        cloudobserve._apply_history("T912", stale_info, rec, history)
        assert cloudturns.has_guard("T912")

        # Matching version collects result, releases guard, and records permanent replay tombstone.
        cloudobserve._apply_history("T912", info, rec, history)
        assert not cloudturns.has_guard("T912")
        assert cloudturns.seen("T912", "m1")
        assert "already collected" in cloudturns.reason("T912", t, "m1")
        assert cloudturns.reason("T912", t, "m2") == ""

        # Duplicate claim for m1 is rejected; fresh message m2 can claim and complete.
        cfg_dup = {"thread": "T912", "message": "m1", "run": "r2", "session": "sid-a",
                   "request_guard": str(cloudturns.guard("T912"))}
        try:
            cloudturns.claim(cfg_dup)
        except FileExistsError:
            pass
        else:
            raise AssertionError("duplicate message claim accepted")

        h2 = cloudturns.claim({**cfg_dup, "message": "m2", "run": "r2"})
        cloudturns.completed(h2)
        assert not cloudturns.has_guard("T912")
        assert cloudturns.seen("T912", "m2")
        assert not (config.DATA / "cloud-requests").exists()
        assert not config.STATE_FILE.exists()
    """)
    assert not (machine_b / "cloud-requests").exists()
    assert not (machine_b / "state.json").exists()


def test_delivery_dismiss_retires_sqlite_guard_without_disk_writes(tmp_path):
    run_board(tmp_path, """
        t = {"id": "T70", "cloud": True, "cloudProvider": "codex", "run": "idle", "runId": "r70",
             "status": "working", "needs": delivery.WAIT}
        m = {"id": "m70", "thread": "T70", "state": "queued", "text": "follow up", "remoteWait": 1.0}
        store.state.update(threads={"T70": t}, messages=[m])
        cfg = {"thread": "T70", "message": "m70", "run": "r70", "session": "sid-70",
               "request_guard": str(cloudturns.guard("T70"))}
        cloudturns.claim(cfg)
        assert cloudturns.has_guard("T70")
        with store.lock:
            delivery.dismiss("T70")
        assert not cloudturns.has_guard("T70")
        assert cloudturns.retired("T70", "r70")
        assert m["state"] == "stopped" and m["dropped"] is True
        assert not (config.DATA / "cloud-requests").exists()
        assert not config.STATE_FILE.exists()
        store.flush()
    """)
    run_board(tmp_path, """
        assert not cloudturns.has_guard("T70")
        assert cloudturns.retired("T70", "r70")
    """)
