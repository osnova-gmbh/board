"""Zero-mock SQLite runs migration, guard versioning, DB portability, cloud observation, and zero state.json writes."""
import contextlib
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
    with contextlib.closing(sqlite3.connect(idx_db)) as con, con:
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
        tid = "T_PORT"
        t = {"id": tid, "cloud": True, "cloudProvider": "codex", "cloudSid": "sess-port",
             "run": "idle", "runId": "r-port", "status": "need", "cwd": str(config.DATA), "cutOff": "m-port"}
        m = {"id": "m-port", "thread": tid, "state": "stopped", "text": "migrate runs",
             "answeredAt": store.now(), "answer": store.CUT_OFF_ANSWER}
        store.state.update(threads={tid: t}, messages=[m], permissions=[])
        store.flush()
        assert not config.STATE_FILE.exists()

        g = cloudturns.guard(tid)
        v0 = cloudturns.guard_version(g)
        cloudturns.claim({"thread": tid, "message": "m-port", "run": "r-port", "session": "sess-port",
                          "request_guard": str(g)})
        v1 = cloudturns.guard_version(g)
        assert v1 != v0
        cloudturns.receipt(g, watcher_pid=1073741831, turn="turn-port")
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
        tid = "T_PORT"
        t = store.state["threads"][tid]
        assert cloudturns.has_guard(tid)
        assert "unresolved" in cloudturns.reason(tid, t)
        info = cloudturns.request_info(tid)
        assert info["can_abandon"] is True and info["run"] == "r-port"
        rec = cloudturns.get_guard(tid)
        assert rec is not None and rec["turn"] == "turn-port"

        # Stale guard version must NOT complete or release the guard.
        history = {"session": "sess-port", "history": [{
            "turn": {"id": "turn-port", "status": "completed"},
            "items": [{"turnId": "turn-port", "item": {
                "type": "agentMessage", "phase": "final_answer", "text": "Observed on machine B",
            }}],
        }]}
        cloudobserve._apply_history(tid, {**info, "version": "stale-version"}, rec, history)
        assert cloudturns.has_guard(tid)

        # Matching guard version collects the result and retires the guard atomically inside board.db.
        cloudobserve._apply_history(tid, info, rec, history)
        assert not cloudturns.has_guard(tid)
        assert cloudturns.seen(cloudturns.guard(tid), "m-port") is True
        assert "already collected" in cloudturns.reason(tid, t, "m-port")
        assert cloudturns.reason(tid, t, "m-port-2") == ""
        assert any(m.get("answer") == "Observed on machine B" for m in store.load()["messages"])
        assert not (config.DATA / "cloud-requests").exists()
        assert not config.STATE_FILE.exists()
        assert not store.pending_file().exists()
    """)


def test_normal_saves_write_zero_bytes_to_state_json_and_existing_v1_db_gains_runs_table(tmp_path: Path) -> None:
    """Opening a legacy user_version=1 board.db adds runs idempotently, and saves never touch state.json."""
    db_path = tmp_path / "board.db"
    # Build a legacy user_version=1 database without the runs table.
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


def test_malformed_legacy_abandoned_audit_json_still_blocks_retired_runs(tmp_path: Path) -> None:
    """Malformed legacy abandoned/request.json alongside released.json still retires the run in board.db and blocks claim()."""
    machine_a = tmp_path / "machine-a"
    machine_b = tmp_path / "machine-b"
    machine_a.mkdir()
    machine_b.mkdir()

    # Case 1: malformed request.json + valid released.json.
    ab1 = machine_a / "cloud-requests" / "abandoned" / f"{_h('T_MAL1')}-{_h('r_mal1')}"
    ab1.mkdir(parents=True)
    (ab1 / "request.json").write_text("{corrupt-audit", encoding="utf-8")
    (ab1 / "released.json").write_text(json.dumps({"run": "r_mal1", "at": "2026-01-02T00:00:00Z"}), encoding="utf-8")

    # Case 2: malformed request.json + malformed released.json.
    ab2 = machine_a / "cloud-requests" / "abandoned" / f"{_h('T_MAL2')}-{_h('r_mal2')}"
    ab2.mkdir(parents=True)
    (ab2 / "request.json").write_text("{corrupt-audit", encoding="utf-8")
    (ab2 / "released.json").write_text("{corrupt-released", encoding="utf-8")

    _run_board(machine_a, """
        from board import cloudturns
        for tid, rid, mid in (("T_MAL1", "r_mal1", "m_mal1"), ("T_MAL2", "r_mal2", "m_mal2")):
            g = cloudturns.guard(tid)
            assert cloudturns.retired(g, rid) is True
            try:
                cloudturns.claim({"thread": tid, "message": mid, "run": rid, "request_guard": str(g)})
                raise AssertionError(f"retired run {rid} should have been blocked")
            except FileExistsError:
                pass
    """)

    # Malformed artifacts stay on disk (never silently discarded), while SQLite also carries the durable tombstones.
    assert (ab1 / "request.json").exists()
    assert (ab2 / "released.json").exists()

    # Copy ONLY board.db to machine_b without cloud-requests/: both retired runs remain blocked.
    src = sqlite3.connect(machine_a / "board.db")
    dst = sqlite3.connect(machine_b / "board.db")
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()

    _run_board(machine_b, """
        from board import cloudturns
        for tid, rid, mid in (("T_MAL1", "r_mal1", "m_mal1"), ("T_MAL2", "r_mal2", "m_mal2")):
            g = cloudturns.guard(tid)
            assert cloudturns.retired(g, rid) is True
            try:
                cloudturns.claim({"thread": tid, "message": mid, "run": rid, "request_guard": str(g)})
                raise AssertionError(f"copied DB should block retired run {rid}")
            except FileExistsError:
                pass
    """)


def test_stale_releases_cannot_release_newer_guards(tmp_path: Path) -> None:
    """Stale release_guard, release_dismissed_guard, and delivery.resolve calls targeting older runs/versions are rejected."""
    _run_board(tmp_path, """
        from board import cloudturns, config, delivery, store
        tid = "T_STALE"
        t = {"id": tid, "cloud": True, "cloudProvider": "codex", "cloudSid": "sess-s",
             "run": "idle", "runId": "r2", "status": "working", "cwd": str(config.DATA)}
        m = {"id": "m2", "thread": tid, "state": "queued", "text": "next turn", "remoteWait": 1.0}
        store.state.update(threads={tid: t}, messages=[m], permissions=[])
        store.flush()

        g = cloudturns.guard(tid)
        cloudturns.claim({"thread": tid, "message": "m2", "run": "r2", "session": "sess-s", "request_guard": str(g)})
        v_initial = cloudturns.guard_version(g)
        cloudturns.receipt(g, status="refused-active", watcher_pid=1073741831)
        v_current = cloudturns.guard_version(g)
        assert v_current != v_initial

        # 1. Stale release_guard targeting older run r1 must be rejected and leave r2 active and unretired.
        assert cloudturns.release_guard(tid, "r1", state="released", reason="stale") is False
        assert cloudturns.has_guard(tid) is True
        assert cloudturns.get_guard(tid)["run"] == "r2"
        assert cloudturns.retired(g, "r2") is False
        assert cloudturns.retired(g, "r1") is False

        # 2. Stale release_guard targeting r2 with outdated guard version must be rejected.
        assert cloudturns.release_guard(
            tid, "r2", state="released", reason="stale-ver",
            expected_run="r2", expected_version=v_initial,
        ) is False
        assert cloudturns.has_guard(tid) is True

        # 3. Stale release_dismissed_guard when thread is no longer done or has moved to r2 must be rejected.
        assert delivery.release_dismissed_guard(tid, "r1", require_done=True) is False
        assert delivery.release_dismissed_guard(tid, "r2", require_done=True) is False
        assert cloudturns.has_guard(tid) is True

        # 4. delivery.resolve with stale guard version must NOT release r2 or clear remoteWait.
        rec = cloudturns.get_guard(tid)
        with store.lock:
            delivery.resolve(
                tid, {"run": "r2", "version": v_initial}, rec,
                {"session": "sess-s", "history": [{"turn": {"id": "t-done", "status": "completed"}}]}, None,
            )
        assert cloudturns.has_guard(tid) is True
        assert m.get("remoteWait") == 1.0

        # 5. Matching run and version releases cleanly.
        with store.lock:
            delivery.resolve(
                tid, {"run": "r2", "version": v_current}, rec,
                {"session": "sess-s", "history": [{"turn": {"id": "t-done", "status": "completed"}}]}, None,
            )
        assert cloudturns.has_guard(tid) is False
        assert cloudturns.retired(g, "r2") is True
        assert "remoteWait" not in m
    """)


def test_completed_or_released_guards_are_never_reimported_when_released_json_remains(tmp_path: Path) -> None:
    """Leftover released.json in guard or abandoned dirs never reimports completed or released guards as active."""
    cr = tmp_path / "cloud-requests"

    # Case A: legacy guard dir with valid released.json (interrupted legacy dismiss/resolve before rename).
    g_rel = cr / _h("T_REL_LEFT")
    g_rel.mkdir(parents=True)
    (g_rel / "request.json").write_text(json.dumps({
        "thread": "T_REL_LEFT", "message": "m_rel", "run": "r_rel", "provider": "codex", "status": "refused-active",
    }), encoding="utf-8")
    (g_rel / "released.json").write_text(json.dumps({"run": "r_rel", "at": "2026-01-03T00:00:00Z"}), encoding="utf-8")

    # Case B: legacy guard dir with malformed released.json that stays on disk after guard is completed in board.db.
    g_comp = cr / _h("T_COMP_LEFT")
    g_comp.mkdir(parents=True)
    (g_comp / "request.json").write_text(json.dumps({
        "thread": "T_COMP_LEFT", "message": "m_comp", "run": "r_comp", "provider": "codex", "status": "unknown",
    }), encoding="utf-8")
    (g_comp / "released.json").write_text("{malformed", encoding="utf-8")

    # Case C: abandoned/<th-rh>/released.json remains (malformed request.json) alongside leftover guard dir for same run.
    ab_left = cr / "abandoned" / f"{_h('T_AB_LEFT')}-{_h('r_ab_left')}"
    ab_left.mkdir(parents=True)
    (ab_left / "request.json").write_text("{malformed", encoding="utf-8")
    (ab_left / "released.json").write_text(json.dumps({"run": "r_ab_left", "at": "2026-01-03T00:00:00Z"}), encoding="utf-8")
    g_ab_left = cr / _h("T_AB_LEFT")
    g_ab_left.mkdir(parents=True)
    (g_ab_left / "request.json").write_text(json.dumps({
        "thread": "T_AB_LEFT", "message": "m_ab_left", "run": "r_ab_left", "provider": "codex", "status": "unknown",
    }), encoding="utf-8")

    _run_board(tmp_path, """
        import sqlite3
        from board import cloudturns, config

        # Case A migrated directly as a retired run, never an active guard.
        assert cloudturns.has_guard("T_REL_LEFT") is False
        assert cloudturns.get_guard("T_REL_LEFT") is None
        assert cloudturns.retired(cloudturns.guard("T_REL_LEFT"), "r_rel") is True

        # Case C did not import an active guard for an already-retired run.
        assert cloudturns.has_guard("T_AB_LEFT") is False
        assert cloudturns.get_guard("T_AB_LEFT") is None
        assert cloudturns.retired(cloudturns.guard("T_AB_LEFT"), "r_ab_left") is True

        # Case B initially imported into board.db because malformed released.json failed closed;
        # once completed, repeated migrate_legacy() calls must NEVER reimport it as an active guard.
        assert cloudturns.get_guard("T_COMP_LEFT")["run"] == "r_comp"
        cloudturns.completed(cloudturns.guard("T_COMP_LEFT"))
        assert cloudturns.seen(cloudturns.guard("T_COMP_LEFT"), "m_comp") is True
        cloudturns.migrate_legacy(config.DATA)
        cloudturns.migrate_legacy(config.DATA)
        assert cloudturns.get_guard("T_COMP_LEFT") is None
        with sqlite3.connect(config.DATA / "board.db") as con:
            active_rows = con.execute(
                "SELECT id FROM runs WHERE kind='guard' AND state='active'"
            ).fetchall()
            assert active_rows == [], active_rows
    """)


def test_receipt_compaction_advances_past_500_rows_without_stalling(tmp_path: Path) -> None:
    """Compacting more than COMPACT_BATCH (500) old receipts drains all eligible rows across batches without stalling."""
    _run_board(tmp_path, """
        import hashlib, json, sqlite3
        from board import cloudturns, config, db

        repo = db.SqliteBoardStore(config.DATA / "board.db")
        old_ts = "2025-01-01T00:00:00Z"
        th = hashlib.sha256(b"T_COMPACT").hexdigest()
        total_eligible = 620

        with sqlite3.connect(config.DATA / "board.db") as con:
            # Seed 5 malformed/non-object old rows that must never crash or stall compaction.
            for idx in range(5):
                con.execute(
                    "INSERT INTO runs (id, thread_id, thread_hash, run_id, message_id, kind, state, provider, "
                    "rev, created_at, updated_at, released_at, payload_json) "
                    "VALUES (?, 'T_COMPACT', ?, ?, '', 'run', 'abandoned', 'codex', 1, ?, ?, ?, ?)",
                    (f"run:{th}-bad-{idx}", th, f"bad-{idx}", old_ts, old_ts, old_ts, "{bad" if idx < 3 else "[1,2]"),
                )
            for idx in range(total_eligible):
                mid = f"m-{idx:04d}"
                mh = hashlib.sha256(mid.encode()).hexdigest()
                payload = json.dumps({
                    "thread": "T_COMPACT", "message": mid, "run": f"r-{idx:04d}",
                    "status": "completed", "at": old_ts, "large_blob": "x" * 200,
                })
                con.execute(
                    "INSERT INTO runs (id, thread_id, thread_hash, run_id, message_id, kind, state, provider, "
                    "rev, created_at, updated_at, released_at, payload_json) "
                    "VALUES (?, 'T_COMPACT', ?, ?, ?, 'message', 'completed', 'codex', 1, ?, ?, ?, ?)",
                    (f"msg:{th}-{mh}", th, f"r-{idx:04d}", mid, old_ts, old_ts, old_ts, payload),
                )
            con.commit()

        # First batch compacts exactly 500; second batch compacts the remaining 120; third returns 0.
        first = cloudturns.compact()
        second = cloudturns.compact()
        third = cloudturns.compact()
        assert first == 500, first
        assert second == 120, second
        assert third == 0, third

        # Verify all 620 rows are compacted while retaining replay protection, and malformed rows remain untouched.
        g = cloudturns.guard("T_COMPACT")
        assert cloudturns.seen(g, "m-0000") is True
        assert cloudturns.seen(g, "m-0619") is True
        with sqlite3.connect(config.DATA / "board.db") as con:
            uncompacted = con.execute(
                "SELECT COUNT(*) FROM runs WHERE kind='message' AND payload_json LIKE '%large_blob%'"
            ).fetchone()[0]
            assert uncompacted == 0
            bad_rows = con.execute(
                "SELECT COUNT(*) FROM runs WHERE id LIKE ?", (f"run:{th}-bad-%",)
            ).fetchone()[0]
            assert bad_rows == 5
    """)
