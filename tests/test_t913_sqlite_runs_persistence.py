"""Zero-mock SQLite runs migration, guard versioning, DB portability, cloud observation, and zero state.json writes."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import textwrap

ROOT = Path(__file__).resolve().parents[1]


def _run_board(data: Path, code: str) -> None:
    env = dict(os.environ, BOARD_DATA=str(data), BOARD_CANARY="0")
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import sys; sys.path.insert(0, '.')\n" + textwrap.dedent(code),
        ],
        cwd=ROOT,
        env=env,
        check=True,
    )


def _h(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def test_legacy_cloud_requests_files_and_index_migrate_atomically_on_load(tmp_path: Path) -> None:
    """All legacy data/cloud-requests/* files (guards, torn guards, collected, abandoned, history.sqlite3) migrate into board.db."""
    cr = tmp_path / "cloud-requests"

    # 1. Legacy active healthy guard on disk.
    g_active = cr / _h("T_ACT")
    g_active.mkdir(parents=True)
    (g_active / "request.json").write_text(json.dumps({
        "thread": "T_ACT", "message": "m_act", "run": "r_act", "provider": "codex",
        "session": "sess-act", "turn": "turn-act", "status": "unknown", "watcher_pid": 1073741831,
    }), encoding="utf-8")

    # 2. Legacy torn guard on disk.
    g_torn = cr / _h("T_TORN")
    g_torn.mkdir(parents=True)
    (g_torn / "request.json").write_text("{", encoding="utf-8")

    # 3. Legacy empty guard dir on disk.
    g_empty = cr / _h("T_EMPTY")
    g_empty.mkdir(parents=True)

    # 4. Legacy collected message receipt on disk.
    col = cr / "collected"
    col.mkdir(parents=True)
    (col / f"{_h('T_COL')}-{_h('m_col')}.json").write_text(json.dumps({
        "thread": "T_COL", "message": "m_col", "run": "r_col", "provider": "codex", "status": "completed",
    }), encoding="utf-8")

    # 5. Legacy abandoned run archive on disk (with released.json and blocked_messages).
    ab = cr / "abandoned" / f"{_h('T_AB')}-{_h('r_ab')}"
    (ab / "guard").mkdir(parents=True)
    (ab / "request.json").write_text(json.dumps({
        "thread": "T_AB", "message": "m_ab1", "run": "r_ab", "provider": "codex",
        "by": "user", "status": "abandoned", "remote_status": "unknown",
        "blocked_messages": ["m_ab1", "m_ab2"], "at": "2026-01-01T00:00:00Z",
    }), encoding="utf-8")
    (ab / "released.json").write_text(json.dumps({"run": "r_ab", "at": "2026-01-01T00:00:01Z"}), encoding="utf-8")
    (ab / "guard" / "request.json").write_text(json.dumps({"thread": "T_AB", "run": "r_ab"}), encoding="utf-8")

    # 6. Legacy history.sqlite3 + fence file.
    idx_db = cr / "history.sqlite3"
    fence = idx_db.with_suffix(".required")
    with closing(sqlite3.connect(idx_db)) as con, con:
        con.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT)")
        con.execute("INSERT INTO metadata VALUES ('identity', 'legacy-fence-id')")
        con.execute("CREATE TABLE receipts (kind TEXT, key TEXT, payload TEXT, PRIMARY KEY(kind,key))")
        con.execute("INSERT INTO receipts VALUES ('message', ?, ?)",
                    (f"{_h('T_IDX')}-{_h('m_idx')}", '{"status":"completed"}'))
        con.execute("INSERT INTO receipts VALUES ('run', ?, ?)",
                    (f"{_h('T_IDX')}-{_h('r_idx')}", '{"by":"user","status":"abandoned","remote_status":"unknown"}'))
    fence.write_text(json.dumps({"identity": "legacy-fence-id"}), encoding="utf-8")

    # Legacy state.json seed (no board.db yet).
    seed_threads = {
        tid: {"id": tid, "cloud": True, "cloudProvider": "codex", "run": "idle", "status": "need", "cwd": str(tmp_path)}
        for tid in ("T_ACT", "T_TORN", "T_EMPTY", "T_COL", "T_AB", "T_IDX")
    }
    seed_threads["T_ACT"]["runId"] = "r_act"
    (tmp_path / "state.json").write_text(json.dumps({"threads": seed_threads, "messages": []}), encoding="utf-8")

    # Importing board.store runs store.load() -> migrates legacy files into board.db automatically.
    _run_board(tmp_path, """
        from board import cloudturns, config, store
        assert not (config.DATA / "cloud-requests").exists()
        assert cloudturns.has_guard("T_ACT")
        assert cloudturns.get_guard("T_ACT")["turn"] == "turn-act"
        assert cloudturns.has_guard("T_TORN")
        assert cloudturns.request_info("T_TORN")["damaged"] is True
        assert cloudturns.has_guard("T_EMPTY")
        assert cloudturns.request_info("T_EMPTY")["damaged"] is True
        assert cloudturns.seen(cloudturns.guard("T_COL"), "m_col") is True
        assert cloudturns.retired(cloudturns.guard("T_AB"), "r_ab") is True
        assert cloudturns.seen(cloudturns.guard("T_AB"), "m_ab2") is True
        assert cloudturns.seen(cloudturns.guard("T_IDX"), "m_idx") is True
        assert cloudturns.retired(cloudturns.guard("T_IDX"), "r_idx") is True
        store.save_and_push()
    """)

    assert not (tmp_path / "cloud-requests").exists()
    # Second cold restart verifies everything survives inside board.db alone.
    _run_board(tmp_path, """
        from board import cloudturns
        assert cloudturns.get_guard("T_ACT")["session"] == "sess-act"
        assert cloudturns.seen(cloudturns.guard("T_COL"), "m_col") is True
        assert cloudturns.retired(cloudturns.guard("T_AB"), "r_ab") is True
        assert cloudturns.seen(cloudturns.guard("T_IDX"), "m_idx") is True
    """)


def test_guard_versioning_and_db_copy_paste_portability_and_cloud_observation(tmp_path: Path) -> None:
    """Guards, receipts, version tokens, and cloud observation survive DB copy-paste onto a new machine with zero disk files."""
    machine_a = tmp_path / "machine-a"
    machine_b = tmp_path / "machine-b"
    machine_a.mkdir()
    machine_b.mkdir()

    # Machine A: create state, claim guard, update receipts, check version transitions, flush without state.json.
    _run_board(machine_a, """
        from board import cloudturns, config, store
        tid = "T913"
        t = {"id": tid, "cloud": True, "cloudProvider": "codex", "cloudSid": "sess-913",
             "run": "idle", "runId": "r913", "status": "need", "cwd": str(config.DATA), "cutOff": "m913"}
        m = {"id": "m913", "thread": tid, "state": "stopped", "text": "migrate runs",
             "answeredAt": store.now(), "answer": store.CUT_OFF_ANSWER}
        store.state.update(threads={tid: t}, messages=[m], permissions=[])
        store.flush()
        assert not config.STATE_FILE.exists()

        g = cloudturns.guard(tid)
        v0 = cloudturns.guard_version(g)
        cloudturns.claim({"thread": tid, "message": "m913", "run": "r913", "session": "sess-913",
                          "request_guard": str(g)})
        v1 = cloudturns.guard_version(g)
        assert v1 != v0
        cloudturns.receipt(g, watcher_pid=1073741831, turn="turn-913")
        v2 = cloudturns.guard_version(g)
        assert v2 != v1
        assert not (config.DATA / "cloud-requests").exists()
        assert not config.STATE_FILE.exists()
    """)

    # Copy ONLY board.db (via SQLite backup API, simulating clean DB copy-paste onto another machine).
    src = sqlite3.connect(machine_a / "board.db")
    dst = sqlite3.connect(machine_b / "board.db")
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()

    assert not (machine_b / "state.json").exists()
    assert not (machine_b / "cloud-requests").exists()

    # Machine B: guard blocks submission, rejects stale version, collects verified remote turn, blocks replay, writes zero JSON files.
    _run_board(machine_b, """
        from board import cloudobserve, cloudturns, config, store
        tid = "T913"
        t = store.state["threads"][tid]
        assert cloudturns.has_guard(tid)
        assert "unresolved" in cloudturns.reason(tid, t)
        info = cloudturns.request_info(tid)
        assert info["can_abandon"] is True and info["run"] == "r913"
        rec = cloudturns.get_guard(tid)
        assert rec is not None and rec["turn"] == "turn-913"

        # Stale guard version must NOT complete or release the guard.
        history = {"session": "sess-913", "history": [{
            "turn": {"id": "turn-913", "status": "completed"},
            "items": [{"turnId": "turn-913", "item": {
                "type": "agentMessage", "phase": "final_answer", "text": "Observed on machine B",
            }}],
        }]}
        cloudobserve._apply_history(tid, {**info, "version": "stale-version"}, rec, history)
        assert cloudturns.has_guard(tid)

        # Matching guard version collects the result and retires the guard atomically inside board.db.
        cloudobserve._apply_history(tid, info, rec, history)
        assert not cloudturns.has_guard(tid)
        assert cloudturns.seen(cloudturns.guard(tid), "m913") is True
        assert "already collected" in cloudturns.reason(tid, t, "m913")
        assert cloudturns.reason(tid, t, "m914") == ""
        assert any(m.get("answer") == "Observed on machine B" for m in store.load()["messages"])
        assert not (config.DATA / "cloud-requests").exists()
        assert not config.STATE_FILE.exists()
        assert not store.pending_file().exists()
    """)


def test_normal_saves_write_zero_bytes_to_state_json_and_existing_v1_db_gains_runs_table(tmp_path: Path) -> None:
    """Opening a pre-T913 user_version=1 board.db adds runs idempotently without bumping user_version, and saves never touch state.json."""
    db_path = tmp_path / "board.db"
    # Build a legacy user_version=1 database without the runs table (matching pre-T913 #801 DBs).
    with sqlite3.connect(db_path) as con:
        con.executescript("""
            CREATE TABLE threads (id TEXT PRIMARY KEY, rev INTEGER NOT NULL, status TEXT, updated_at TEXT, owner_principal_id TEXT, body_json TEXT NOT NULL);
            CREATE TABLE messages (id TEXT PRIMARY KEY, thread_id TEXT REFERENCES threads(id), seq INTEGER NOT NULL, state TEXT, created_at TEXT, body_json TEXT NOT NULL);
            CREATE TABLE permissions (id TEXT PRIMARY KEY, thread_id TEXT REFERENCES threads(id), seq INTEGER NOT NULL, state TEXT, created_at TEXT, body_json TEXT NOT NULL);
            CREATE TABLE kv (key TEXT PRIMARY KEY, rev INTEGER NOT NULL, updated_at TEXT, value_json TEXT NOT NULL);
            CREATE TABLE principals (principal_id TEXT PRIMARY KEY, issuer TEXT NOT NULL, subject TEXT NOT NULL, kind TEXT, role TEXT, status TEXT, meta_json TEXT, revoked_at TEXT, UNIQUE(issuer, subject));
            CREATE TABLE capability_grants (grant_id TEXT PRIMARY KEY, principal_id TEXT REFERENCES principals(principal_id), capability TEXT, scope_json TEXT, revoked_at TEXT);
            CREATE TABLE inbox (seq INTEGER PRIMARY KEY, scope TEXT NOT NULL, principal_id TEXT NOT NULL, op TEXT NOT NULL, idempotency_key TEXT NOT NULL, request_hash TEXT NOT NULL, expires_at TEXT, retain_until TEXT, state TEXT NOT NULL, envelope_json TEXT NOT NULL, receipt_json TEXT NOT NULL, created_at TEXT, UNIQUE(scope, principal_id, op, idempotency_key));
            CREATE TABLE outbox (delivery_id TEXT PRIMARY KEY, target_board TEXT, thread_id TEXT, request_id TEXT, expected_rev INTEGER, intent_sha256 TEXT, envelope_json TEXT, outcome TEXT, attempts INTEGER, next_attempt_at TEXT, expires_at TEXT, receipt_json TEXT, updated_at TEXT);
            CREATE TABLE changes (seq INTEGER PRIMARY KEY, thread_id TEXT, rev INTEGER, kind TEXT, summary_json TEXT, created_at TEXT);
            CREATE TABLE remote_threads (board_id TEXT, thread_id TEXT, rev INTEGER, status TEXT, title TEXT, needs TEXT, waiting_cards INTEGER, spend_usd REAL, last_seq INTEGER, updated_at TEXT, summary_json TEXT, PRIMARY KEY(board_id, thread_id));
            CREATE TABLE audit_events (seq INTEGER PRIMARY KEY, event_id TEXT UNIQUE, thread_id TEXT, actor_principal_id TEXT, effective_principal_id TEXT, correlation_id TEXT, causation_id TEXT, kind TEXT, payload_json TEXT, record_hash TEXT, created_at TEXT);
            INSERT INTO threads VALUES ('T1', 1, 'need', '2026-01-01T00:00:00Z', NULL, '{"id":"T1","status":"need"}');
            INSERT INTO kv VALUES ('@snapshot', 1, '2026-01-01T00:00:00Z', '["threads","messages","permissions"]');
            PRAGMA user_version=1;
        """)
    sentinel = b'{"threads":{"T1":{"id":"T1","status":"legacy"}}}'
    state_json = tmp_path / "state.json"
    state_json.write_bytes(sentinel)
    before_stat = state_json.stat()

    _run_board(tmp_path, """
        import sqlite3
        from board import cloudturns, config, store
        assert store.state["threads"]["T1"]["status"] == "need"
        store.state["threads"]["T1"]["status"] = "done"
        store.save_and_push()
        store.flush(cache=True)
        store.flush(cache=False)
        cloudturns.claim({"thread": "T1", "message": "m1", "run": "r1", "request_guard": str(cloudturns.guard("T1"))})
        assert cloudturns.has_guard("T1")
        with sqlite3.connect(config.DATA / "board.db") as con:
            assert con.execute("PRAGMA user_version").fetchone()[0] == 2
            assert con.execute("SELECT COUNT(*) FROM runs WHERE kind='guard' AND state='active'").fetchone()[0] == 1
    """)

    after_stat = state_json.stat()
    assert state_json.read_bytes() == sentinel
    assert (after_stat.st_size, after_stat.st_mtime_ns) == (before_stat.st_size, before_stat.st_mtime_ns)
    assert not (tmp_path / "state.pending.json").exists()
    assert not (tmp_path / "state.tmp").exists()
    assert not (tmp_path / "cloud-requests").exists()
