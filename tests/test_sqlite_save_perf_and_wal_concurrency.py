"""Incremental SQLite save fast-path, zero full-state deep copy, and WAL concurrency tests."""
import os
from pathlib import Path
import subprocess
import sys
import textwrap


def _run_board(data: Path, code: str) -> None:
    settings = data / "settings.json"
    if not settings.exists():
        settings.write_text('{"local_runs_max": 1}', encoding="utf-8")
    env = dict(os.environ, BOARD_DATA=str(data), BOARD_SETTINGS=str(settings), BOARD_CANARY="0")
    script = (
        "import sys; sys.path.insert(0, '.')\n"
        "from board import config, store\n"
        "from board.db import SqliteBoardStore\n"
        + textwrap.dedent(code)
    )
    subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        check=True,
        timeout=30,
    )


def test_incremental_save_fast_path_zero_full_deepcopy_and_orch_options(tmp_path):
    _run_board(tmp_path, """
        from contextlib import closing
        import sqlite3

        n_threads = 80
        n_msgs = 400
        for i in range(n_threads):
            tid = f"T{i:03d}"
            store.state["threads"][tid] = {
                "id": tid, "title": f"thread {i}", "status": "need", "run": "idle",
                "updated": "2026-12-16T12:00:00Z",
            }
        for j in range(n_msgs):
            tid = f"T{j % n_threads:03d}"
            store.state["messages"].append({
                "id": f"m{j:04d}", "thread": tid, "state": "answered",
                "text": f"prompt {j}", "answer": f"ans {j}", "summary": f"sum {j}",
                "at": "2026-12-16T12:00:00Z", "answeredAt": "2026-12-16T12:01:00Z",
            })
        store.state["threads"]["ORCH"] = {
            "id": "ORCH", "title": "ORCH", "status": "need", "run": "idle",
            "options": [{"label": "continue", "text": "go"}],
        }
        store.state["messages"].append({
            "id": "orch-m1", "thread": "ORCH", "state": "answered",
            "answer": "done", "summary": "summary",
            "at": "2026-12-16T12:00:00Z", "answeredAt": "2026-12-16T12:01:00Z",
        })
        store.flush()
        db_path = config.DATA / "board.db"
        with closing(sqlite3.connect(db_path)) as con:
            assert str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"

        # Remove migration backup to mirror steady-state boards without state.pre-sqlite.json.
        backup = config.DATA / "state.pre-sqlite.json"
        backup.unlink(missing_ok=True)
        store._database = None
        assert store.board_store().has_snapshot() is True

        # Cold-cache save checks has_snapshot() instead of read_state() and does not recreate backup or state.json.
        store.state["threads"]["T000"]["counter"] = 0
        store.save_and_push()
        assert not backup.exists()
        assert not config.STATE_FILE.exists()
        assert not store.pending_file().exists()

        # Hot thread-only updates reuse every unmodified thread dict and the entire SnapshotRows list.
        prev_threads = dict(store._committed["threads"])
        prev_msgs = store._committed["messages"]
        for i in range(1, 5):
            store.state["threads"]["T000"]["counter"] = i
            store.save_and_push()
        assert store._committed["messages"] is prev_msgs
        for tid, old_t in prev_threads.items():
            if tid != "T000":
                assert store._committed["threads"][tid] is old_t

        # Hot ORCH options updates persist cleanly via view-field projection without rewriting prior messages.
        for i in range(5):
            store.state["threads"]["ORCH"]["options"] = [{"label": f"opt-{i}", "text": f"text-{i}"}]
            store.save_and_push()
        for j in range(n_msgs):
            assert store._committed["messages"][j] is prev_msgs[j]

        # Hot message append + live update + transition to finished reuse every unmodified row.
        hot = {
            "id": "hot-live-1", "thread": "T001", "state": "running",
            "text": "work", "live": "step 1", "at": "2026-12-16T12:05:00Z",
        }
        store.state["messages"].append(hot)
        store.save_and_push()
        assert not store.is_committed_finished(hot)
        for j in range(n_msgs):
            assert store._committed["messages"][j] is prev_msgs[j]

        hot["live"] = "step 2"
        store.save_and_push()
        for j in range(n_msgs):
            assert store._committed["messages"][j] is prev_msgs[j]

        hot.update(state="answered", answer="finished ok", answeredAt="2026-12-16T12:06:00Z")
        store.save_and_push()
        assert store.is_committed_finished(hot)
        for j in range(n_msgs):
            assert store._committed["messages"][j] is prev_msgs[j]

        reloaded = store.board_store().read_state()
        assert reloaded is not None
        orch_msg = [m for m in reloaded["messages"] if m["id"] == "orch-m1"][0]
        assert orch_msg["options"] == [{"label": "opt-4", "text": "text-4"}]
        hot_reloaded = [m for m in reloaded["messages"] if m["id"] == "hot-live-1"][0]
        assert hot_reloaded["state"] == "answered"
        assert hot_reloaded["answer"] == "finished ok"
    """)


def test_wal_concurrency_across_guard_inbox_readers_and_snapshot_writers(tmp_path):
    _run_board(tmp_path, """
        from concurrent.futures import ThreadPoolExecutor
        import hashlib
        import threading

        def _h(value):
            return hashlib.sha256(value.encode("utf-8")).hexdigest()

        for i in range(12):
            tid = f"TW{i}"
            store.state["threads"][tid] = {"id": tid, "title": f"t {i}", "status": "need", "run": "idle"}
        store.flush()

        repo = store.board_store()
        barrier = threading.Barrier(14)

        def guard_worker(idx):
            barrier.wait()
            tid = f"CONC-{idx}"
            th = _h(tid)
            rh = _h(f"run-{idx}")
            mh = _h(f"msg-{idx}")
            local_repo = SqliteBoardStore(repo.path)
            local_repo.claim_cloud_guard(
                tid, th, f"run-{idx}", rh, f"msg-{idx}", mh,
                {"thread": tid, "run": f"run-{idx}", "message": f"msg-{idx}", "status": "unknown"},
            )
            local_repo.update_cloud_guard(th, {"turn": f"turn-{idx}"})
            guard = local_repo.get_active_cloud_guard(th)
            assert guard is not None
            assert guard["thread_id"] == tid
            assert guard["run_id"] == f"run-{idx}"
            assert guard["message_id"] == f"msg-{idx}"
            seq = local_repo.reserve(tid, f"peer:{idx}", "send", f"k-{idx}", {"text": "hi"}, 4, 32)
            assert isinstance(seq, int)
            local_repo.complete_cloud_guard(th)
            return local_repo.cloud_message_seen(th, mh)

        def reader_worker(idx):
            barrier.wait()
            local_repo = SqliteBoardStore(repo.path)
            for step in range(8):
                assert local_repo.has_snapshot() is True
                got = local_repo.get_thread(f"TW{idx}")
                assert got is not None and got[0]["id"] == f"TW{idx}"
                if step % 4 == 0:
                    snap = local_repo.read_state()
                    assert snap is not None and len(snap["threads"]) >= 12
            return True

        def snapshot_worker(idx):
            barrier.wait()
            for step in range(8):
                with store.lock:
                    store.state["threads"][f"TW{idx}"]["tick"] = step
                store.save_and_push()
            return True

        with ThreadPoolExecutor(14) as pool:
            guard_futs = [pool.submit(guard_worker, i) for i in range(8)]
            reader_futs = [pool.submit(reader_worker, i) for i in range(4)]
            snap_futs = [pool.submit(snapshot_worker, i) for i in range(2)]
            assert [f.result() for f in guard_futs] == [True] * 8
            assert [f.result() for f in reader_futs] == [True] * 4
            assert [f.result() for f in snap_futs] == [True] * 2

        final_state = repo.read_state()
        assert final_state is not None
        assert final_state["threads"]["TW0"]["tick"] == 7
        assert final_state["threads"]["TW1"]["tick"] == 7
    """)


def test_update_cloud_guard_preserves_columns_and_flush_isolates_conflicts(tmp_path):
    _run_board(tmp_path, """
        import hashlib

        tid = "T-GUARD"
        th = hashlib.sha256(tid.encode("utf-8")).hexdigest()
        rh = hashlib.sha256(b"run-preserve").hexdigest()
        mh = hashlib.sha256(b"msg-preserve").hexdigest()

        store.state["threads"][tid] = {"id": tid, "title": "guard", "status": "need", "run": "idle"}
        store.state["threads"]["T-HEALTHY"] = {"id": "T-HEALTHY", "title": "healthy", "status": "need", "run": "idle"}
        store.state["messages"].append({
            "id": "m-done", "thread": tid, "state": "answered",
            "text": "hi", "answer": "original", "at": "2026-12-16T12:00:00Z", "answeredAt": "2026-12-16T12:01:00Z",
        })
        store.flush()

        repo = store.board_store()
        # Claim guard with payload lacking thread/run/message keys, then update facts.
        repo.claim_cloud_guard(tid, th, "run-preserve", rh, "msg-preserve", mh, {"status": "unknown"})
        repo.update_cloud_guard(th, {"turn": "t-1"})
        guard = repo.get_active_cloud_guard(th)
        assert guard is not None
        assert guard["thread_id"] == tid
        assert guard["run_id"] == "run-preserve"
        assert guard["message_id"] == "msg-preserve"

        # Mutate a finished message illegally while updating a healthy thread; isolate_conflicts persists healthy work.
        store.state["messages"][0]["answer"] = "tampered"
        store.state["threads"]["T-HEALTHY"]["counter"] = 42
        store.flush(isolate_conflicts=True)

        reloaded = repo.read_state()
        assert reloaded is not None
        assert reloaded["threads"]["T-HEALTHY"]["counter"] == 42
        assert reloaded["messages"][0]["answer"] == "original"
        assert store.save_fault_view().get("kind") == "finished_message_conflict"
    """)
