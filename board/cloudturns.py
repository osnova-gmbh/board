"""Fail closed when native cloud exec cannot safely attach to an earlier submission.

The CLI resume command submits a NEW turn. A watcher exit is never a remote receipt.
Guards, receipts, replay tombstones and abandonment audits live atomically in board.db's
runs table. Legacy data/cloud-requests/ files are migrated cleanly on load/access.
"""
from datetime import UTC, datetime
import hashlib
import json
import os
import pathlib
import re
import sys
import time
from typing import Any, TypeGuard

from . import db as board_db
from .core import config
from . import engines
from .engines import cloudreceipts
from .engines.cloudreceipts import (  # (re-exported: the pure receipt-file helpers moved to engines/cloudreceipts.py)
    CHECK as CHECK,
    COMPACT_BATCH as COMPACT_BATCH,
    FULL_RECEIPT_KEEP_S as FULL_RECEIPT_KEEP_S,
    NO_SESSION as NO_SESSION,
    WAIT as WAIT,
    abandoned_run as abandoned_run,
    collected as collected,
)

_HEX64 = cloudreceipts.HEX64
_HASH_PAIR = cloudreceipts.HASH_PAIR
_hash = cloudreceipts.digest
_linked = cloudreceipts.linked


def guard(tid: str) -> pathlib.Path:
    """Logical per-thread guard identity (and legacy disk path for migration only)."""
    return cloudreceipts.guard_path(config.DATA, tid)


def _data_dir_for(path: pathlib.Path | None = None) -> pathlib.Path:
    if path is None:
        return config.STATE_FILE.parent
    if path.parent.name == "cloud-requests":
        data_dir = path.parent.parent
    elif path.name == "cloud-requests":
        data_dir = path.parent
    else:
        data_dir = path
    if data_dir == config.DATA:
        return config.STATE_FILE.parent
    return data_dir


def _store_for(path: pathlib.Path | None = None) -> board_db.SqliteBoardStore:
    store_mod = sys.modules.get("board.store")   # its state loaded (vars, not hasattr: a read would load it)
    if path is None:
        if store_mod is not None and "board_store" in vars(store_mod):
            repo = store_mod.board_store()
            if isinstance(repo, board_db.SqliteBoardStore):
                return repo
        return board_db.SqliteBoardStore(config.STATE_FILE.with_name("board.db"))
    data_dir = _data_dir_for(path)
    if data_dir == config.STATE_FILE.parent and store_mod is not None and "board_store" in vars(store_mod):
        repo = store_mod.board_store()
        if isinstance(repo, board_db.SqliteBoardStore):
            return repo
    return board_db.SqliteBoardStore(data_dir / "board.db")


def _index_file(data_dir: pathlib.Path | None = None) -> pathlib.Path:
    base = data_dir if data_dir is not None else config.DATA
    return base / "cloud-requests" / "history.sqlite3"


def _mtime_iso(path: pathlib.Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat().replace("+00:00", "Z")
    except OSError:
        return board_db.utc_stamp()


def _legacy_index_broken(data_dir: pathlib.Path) -> bool:
    db = _index_file(data_dir)
    fence = db.with_suffix(".required")
    if not os.path.lexists(fence):
        return False
    if _linked(fence) or _linked(db.parent):
        return True
    if not os.path.lexists(db) or _linked(db):
        return True
    try:
        board_db.SqliteBoardStore.read_legacy_cloud_receipt_index(db, fence)
        return False
    except Exception:
        return True


def migrate_legacy(data_dir: pathlib.Path | None = None, *, raise_on_corrupt_index: bool = False) -> int:
    """Migrate legacy data/cloud-requests/* files and history.sqlite3 into board.db's runs table.

    Legacy files are unlinked only after the SQLite transaction commits. Symlinks, unsafe
    directories, damaged archives and corrupted replay fences fail closed and are never silently discarded.
    """
    base = data_dir if data_dir is not None else config.STATE_FILE.parent
    root = base / "cloud-requests"
    if not root.exists() or _linked(root):
        return 0
    repository = board_db.SqliteBoardStore(base / "board.db")
    migrated = 0

    # 1. Legacy compacted replay index (history.sqlite3 + history.sqlite3.required).
    index_db = root / "history.sqlite3"
    fence = index_db.with_suffix(".required")
    if (index_db.exists() or fence.exists()) and not (index_db.exists() and _linked(index_db)) and not (fence.exists() and _linked(fence)):
        try:
            index_rows = board_db.SqliteBoardStore.read_legacy_cloud_receipt_index(index_db, fence)
        except Exception:
            if raise_on_corrupt_index:
                raise
            index_rows = None
        if index_rows is not None:
            batch: list[dict[str, Any]] = []
            for kind, key, payload in index_rows:
                th = key.split("-", 1)[0]
                try:
                    parsed = json.loads(payload)
                except ValueError:
                    parsed = {}
                rec = parsed if isinstance(parsed, dict) else {}
                stamp = str(rec.get("at") or _mtime_iso(index_db))
                if kind == "message":
                    batch.append({
                        "id": f"msg:{key}", "thread_id": str(rec.get("thread") or ""), "thread_hash": th,
                        "run_id": str(rec.get("run") or ""), "message_id": str(rec.get("message") or ""),
                        "kind": "message", "state": str(rec.get("status") or "completed"),
                        "provider": str(rec.get("provider") or engines.CODEX),
                        "created_at": stamp, "updated_at": stamp, "released_at": stamp,
                        "payload_json": payload, "compacted": 1,
                    })
                elif kind == "run":
                    batch.append({
                        "id": f"run:{key}", "thread_id": str(rec.get("thread") or ""), "thread_hash": th,
                        "run_id": str(rec.get("run") or ""), "message_id": str(rec.get("message") or ""),
                        "kind": "run", "state": str(rec.get("status") or "abandoned"),
                        "provider": str(rec.get("provider") or engines.CODEX),
                        "created_at": stamp, "updated_at": stamp, "released_at": stamp,
                        "payload_json": payload, "compacted": 1,
                    })
            if batch:
                repository.import_legacy_cloud_runs(batch)
                migrated += len(batch)
            for sidecar in (index_db, fence, index_db.with_name("history.sqlite3-wal"),
                            index_db.with_name("history.sqlite3-shm"), index_db.with_name("history.sqlite3-journal")):
                sidecar.unlink(missing_ok=True)

    # 2. Legacy collected/*.json permanent message replay receipts.
    collected_dir = root / "collected"
    if collected_dir.is_dir() and not _linked(collected_dir):
        col_files: list[pathlib.Path] = []
        col_rows: list[dict[str, Any]] = []
        damaged_col_rows: list[dict[str, Any]] = []
        for entry in sorted(collected_dir.glob("*.json")):
            if _linked(entry):
                continue
            stamp = _mtime_iso(entry)
            pair = _HASH_PAIR.fullmatch(entry.stem)
            th = pair.group(1) if pair else entry.stem.split("-", 1)[0]
            col_rec: Any = None
            try:
                raw = entry.read_text(encoding="utf-8", errors="replace")
                col_rec = json.loads(raw)
            except (OSError, ValueError):
                col_rec = None
            if not isinstance(col_rec, dict):
                if pair and not repository.cloud_message_seen(th, pair.group(2)):
                    damaged_col_rows.append({
                        "id": f"msg:{th}-{pair.group(2)}", "thread_id": "", "thread_hash": th,
                        "run_id": "", "message_id": "", "kind": "message", "state": "damaged",
                        "provider": engines.CODEX, "created_at": stamp, "updated_at": stamp,
                        "released_at": stamp, "payload_json": board_db.canonical({"damaged_collected": True}),
                    })
                continue
            col_files.append(entry)
            col_rows.append({
                "id": f"msg:{entry.stem}", "thread_id": str(col_rec.get("thread") or ""), "thread_hash": th,
                "run_id": str(col_rec.get("run") or ""), "message_id": str(col_rec.get("message") or ""),
                "kind": "message", "state": str(col_rec.get("status") or "completed"),
                "provider": str(col_rec.get("provider") or engines.CODEX),
                "created_at": stamp, "updated_at": stamp,
                "released_at": str(col_rec.get("at") or stamp), "payload_json": board_db.canonical(col_rec),
            })
        if damaged_col_rows:
            safe_damaged = repository.import_legacy_cloud_runs(damaged_col_rows)
            migrated += sum(1 for ok in safe_damaged if ok)
        if col_rows:
            safe = repository.import_legacy_cloud_runs(col_rows)
            for entry, ok in zip(col_files, safe, strict=True):
                if ok:
                    entry.unlink(missing_ok=True)
                    migrated += 1

    # 3. Legacy abandoned/* archives (both released, in-progress abandoning, and damaged).
    abandoned_dir = root / "abandoned"
    if abandoned_dir.is_dir() and not _linked(abandoned_dir):
        for archive in sorted(abandoned_dir.iterdir()):
            if not archive.is_dir() or _linked(archive):
                continue
            pair = _HASH_PAIR.fullmatch(archive.name)
            th = pair.group(1) if pair else archive.name.split("-", 1)[0]
            rh = pair.group(2) if pair else ""
            run_key = f"{th}-{rh}" if pair else archive.name
            audit_file = archive / "request.json"
            released_file = archive / "released.json"
            archive_rec: dict[str, Any] = {}
            rel: dict[str, Any] = {}
            audit_damaged = False
            released_damaged = False
            if os.path.lexists(audit_file):
                if _linked(audit_file) or not audit_file.is_file():
                    audit_damaged = True
                else:
                    try:
                        parsed = json.loads(audit_file.read_text(encoding="utf-8"))
                        if isinstance(parsed, dict):
                            archive_rec = parsed
                        else:
                            audit_damaged = True
                    except (OSError, ValueError):
                        audit_damaged = True
            if os.path.lexists(released_file):
                if _linked(released_file) or not released_file.is_file():
                    released_damaged = True
                else:
                    try:
                        parsed_rel = json.loads(released_file.read_text(encoding="utf-8"))
                        if isinstance(parsed_rel, dict):
                            rel = parsed_rel
                        else:
                            released_damaged = True
                    except (OSError, ValueError):
                        released_damaged = True
            is_damaged = audit_damaged or released_damaged
            if not archive_rec and not rel:
                if not pair:
                    continue
                if repository.get_cloud_run_record(th, rh) is not None:
                    continue
                stamp = _mtime_iso(archive)
                safe = repository.import_legacy_cloud_runs([{
                    "id": f"run:{run_key}", "thread_id": "", "thread_hash": th,
                    "run_id": "", "message_id": "", "kind": "run", "state": "damaged",
                    "provider": engines.CODEX, "created_at": stamp, "updated_at": stamp,
                    "released_at": None,
                    "payload_json": board_db.canonical({"damaged_archive": True, "archive": archive.name}),
                }])
                if safe and safe[0]:
                    migrated += 1
                continue
            stamp = _mtime_iso(released_file if released_file.is_file() else (audit_file if audit_file.is_file() else archive))
            if released_damaged:
                released_at: str | None = None
                state = "damaged"
            else:
                released_at = str(rel.get("at") or stamp) if rel else None
                state = str(archive_rec.get("status") or ("abandoned" if released_at else "abandoning"))
                if released_at and state == "abandoning":
                    state = "abandoned"
            if is_damaged and pair:
                existing = repository.get_cloud_run_record(th, rh)
                if existing is not None and (released_at is None or existing["released_at"] is not None):
                    continue
            merged: dict[str, Any] = {**rel, **archive_rec} if archive_rec else dict(rel)
            if audit_damaged:
                merged["damaged_audit"] = True
            if released_damaged:
                merged["damaged_released"] = True
            run_id = str(merged.get("run") or "")
            tid = str(merged.get("thread") or "")
            rows_to_add: list[dict[str, Any]] = [{
                "id": f"run:{run_key}", "thread_id": tid, "thread_hash": th,
                "run_id": run_id, "message_id": str(merged.get("message") or ""),
                "kind": "run", "state": state, "provider": str(merged.get("provider") or engines.CODEX),
                "created_at": stamp, "updated_at": stamp, "released_at": released_at,
                "payload_json": board_db.canonical(merged),
            }]
            for mid in merged.get("blocked_messages") or []:
                mid_s = str(mid)
                rows_to_add.append({
                    "id": f"msg:{th}-{_hash(mid_s)}", "thread_id": tid, "thread_hash": th,
                    "run_id": run_id, "message_id": mid_s, "kind": "message", "state": "abandoned",
                    "provider": str(merged.get("provider") or engines.CODEX),
                    "created_at": stamp, "updated_at": stamp, "released_at": released_at or stamp,
                    "payload_json": board_db.canonical({"thread": tid, "message": mid_s, "run": run_id,
                                                        "provider": engines.CODEX, "status": "abandoned",
                                                        "at": merged.get("at") or stamp}),
                })
            safe = repository.import_legacy_cloud_runs(rows_to_add)
            if not safe or not safe[0]:
                continue
            migrated += 1
            if is_damaged:
                continue
            payloads: list[pathlib.Path] = []
            can_clean = True
            if can_clean:
                for entry in archive.iterdir():
                    if _linked(entry):
                        can_clean = False
                        break
                    if entry.is_dir():
                        if entry.name != "guard":
                            can_clean = False
                            break
                        for child in entry.iterdir():
                            if _linked(child) or not child.is_file() or child.name not in ("request.json", "request.tmp"):
                                can_clean = False
                                break
                            payloads.append(child)
                    elif entry.is_file() and (entry.name in ("request.json", "released.json")
                                              or re.fullmatch(r"damaged-[0-9]+\.json", entry.name)):
                        payloads.append(entry)
                    else:
                        can_clean = False
                        break
            if can_clean:
                migrated += 1
                for p in payloads:
                    p.unlink(missing_ok=True)
                try:
                    if (archive / "guard").exists():
                        (archive / "guard").rmdir()
                    archive.rmdir()
                except OSError:
                    pass

    # 4. Legacy active guard directories: data/cloud-requests/<64-hex>/.
    for entry in sorted(root.iterdir()):
        if not _HEX64.fullmatch(entry.name) or not entry.is_dir() or _linked(entry):
            continue
        children = list(entry.iterdir())
        if any(_linked(c) or c.is_dir() for c in children):
            continue  # unsafe guard contents: leave in place so guard_version fails closed
        req_file = entry / "request.json"
        rel_file = entry / "released.json"
        stamp = _mtime_iso(req_file if req_file.is_file() else entry)
        tid = ""
        run_id = ""
        message_id = ""
        provider = engines.CODEX
        parsed_req: dict[str, Any] | None = None
        if req_file.is_file():
            try:
                raw = req_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and parsed:
                parsed_req = parsed
                tid = str(parsed.get("thread") or "")
                run_id = str(parsed.get("run") or "")
                message_id = str(parsed.get("message") or "")
                provider = str(parsed.get("provider") or engines.CODEX)
                payload_json = board_db.canonical(parsed)
            else:
                payload_json = raw
        else:
            payload_json = ""
        # Legacy delivery.dismiss/resolve wrote released.json inside the guard dir right before rename.
        if rel_file.is_file() and not _linked(rel_file):
            rel_rec: dict[str, Any] | None = None
            try:
                parsed_rel = json.loads(rel_file.read_text(encoding="utf-8"))
                if isinstance(parsed_rel, dict):
                    rel_rec = parsed_rel
            except (OSError, ValueError):
                rel_rec = None
            if rel_rec and isinstance(rel_rec.get("at"), str) and rel_rec["at"].strip():
                rel_run = str(rel_rec.get("run") or "")
                rel_reason = str(rel_rec.get("reason") or "")
                matches_release = (
                    rel_reason == "user-done"
                    or (bool(rel_run) and (not run_id or rel_run == run_id))
                )
                if matches_release:
                    eff_run = run_id or rel_run or "done"
                    rel_state = "dismissed" if rel_reason == "user-done" else "released"
                    rel_at = str(rel_rec["at"])
                    merged_rel = {**(parsed_req or {}), **rel_rec, "run": eff_run, "status": rel_state}
                    rel_row = {
                        "id": f"run:{entry.name}-{_hash(eff_run)}", "thread_id": tid, "thread_hash": entry.name,
                        "run_id": eff_run, "message_id": message_id, "kind": "run", "state": rel_state,
                        "provider": provider, "created_at": stamp, "updated_at": rel_at, "released_at": rel_at,
                        "payload_json": board_db.canonical(merged_rel),
                    }
                    safe_rel = repository.import_legacy_cloud_runs([rel_row])
                    if safe_rel and safe_rel[0] and all(
                        c.is_file() and c.name in ("request.json", "request.tmp", "released.json") for c in children
                    ):
                        migrated += 1
                        for c in children:
                            c.unlink(missing_ok=True)
                        try:
                            entry.rmdir()
                        except OSError:
                            pass
                    continue
        row = {
            "id": f"guard-legacy:{entry.name}:{_hash(payload_json)[:16]}", "thread_id": tid, "thread_hash": entry.name,
            "run_id": run_id, "message_id": message_id, "kind": "guard", "state": "active",
            "provider": provider, "created_at": stamp, "updated_at": stamp, "released_at": None,
            "payload_json": payload_json,
        }
        safe = repository.import_legacy_cloud_runs([row])
        if safe and safe[0]:
            if all(c.is_file() and c.name in ("request.json", "request.tmp") for c in children):
                migrated += 1
                for c in children:
                    c.unlink(missing_ok=True)
                try:
                    entry.rmdir()
                except OSError:
                    pass

    # 5. Clean up empty legacy folders.
    for folder in (collected_dir, abandoned_dir, root):
        try:
            if folder.is_dir() and not _linked(folder):
                folder.rmdir()
        except OSError:
            pass
    return migrated


def _ensure_migrated(path: pathlib.Path | None = None) -> None:
    data_dir = _data_dir_for(path)
    if (data_dir / "cloud-requests").exists():
        migrate_legacy(data_dir)


def has_guard(tid_or_path: str | pathlib.Path) -> bool:
    """True when the thread currently holds an active cloud-request guard in board.db."""
    path = tid_or_path if isinstance(tid_or_path, pathlib.Path) else guard(tid_or_path)
    _ensure_migrated(path)
    if os.path.lexists(path) or (os.path.lexists(path.parent) and _linked(path.parent)):
        return True  # unsafe/unmigrated legacy guard fails closed
    return _store_for(path).has_active_cloud_guard(path.name)


def get_guard(tid_or_path: str | pathlib.Path) -> dict[str, Any] | None:
    """Return the parsed active cloud-request guard record from board.db, or None if absent/damaged."""
    path = tid_or_path if isinstance(tid_or_path, pathlib.Path) else guard(tid_or_path)
    _ensure_migrated(path)
    row = _store_for(path).get_active_cloud_guard(path.name)
    if not row:
        return None
    try:
        record = json.loads(row["payload_json"])
    except ValueError:
        return None
    return record if isinstance(record, dict) and record else None


def collected_receipt(tid: str, message: str) -> dict[str, Any] | None:
    """Safely read a collected message receipt matching tid and message from board.db or legacy files."""
    if not message:
        return None
    path = guard(tid)
    _ensure_migrated(path)
    record = _store_for(path).get_cloud_message_receipt(path.name, _hash(message))
    if not isinstance(record, dict):
        marker = collected(path, message)
        if not marker.is_file() or _linked(marker) or _linked(marker.parent):
            return None
        try:
            record = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    if not isinstance(record, dict) or record.get("thread") != tid or str(record.get("message") or "") != message:
        return None
    return record


def reason(tid: str, thread: dict[str, Any], message: str = "") -> str:
    """Under store.lock in Board; no subprocess or network I/O. Include pre-upgrade failures."""
    from . import cloud
    if not thread.get("cloud") or cloud.provider(thread) != engines.CODEX:
        return ""
    path = guard(tid)
    if has_guard(path):
        record = get_guard(path)
        if record and not record.get("session") and not thread.get("cloudSid"):
            return NO_SESSION
        return WAIT
    if message and seen(path, message):
        return "Cloud request already collected/retired or replay history unavailable: submission of this Board message is blocked."
    return WAIT if legacy_receipt(tid, thread) else ""


def restart_reason(tid: str, thread: dict[str, Any], cut: str) -> str:
    """A verified empty turn permits a new message, never replay of the original."""
    if cut and thread.get("runId") and thread.get("observedRun") == thread["runId"]:
        record = collected_receipt(tid, cut)
        if record and record.get("run") == thread["runId"] and record.get("status") == "completed":
            return reason(tid, thread)
    return reason(tid, thread, cut)


def launch_receipt(tid: str, thread: dict[str, Any]) -> dict[str, Any] | None:
    """Only a native launch configuration and its own Board log establish a pre-guard run.

    Never interpret agent answers, user messages, or errors quoted inside agent messages as receipts.
    An incomplete stream for an authenticated native launch is unknown even without an error string.
    """
    run = str(thread.get("runId") or "")
    if not all(re.fullmatch(r"[A-Za-z0-9_-]{1,80}", part) for part in (tid, run)):
        return None
    folder = config.DATA / "runs" / f"{tid}-{run}"
    log = config.LOGS / f"{tid}-{run}.jsonl"
    if str(thread.get("log") or "") != str(log):
        return None
    try:
        cfg = json.loads((folder / "run.json").read_text(encoding="utf-8"))
        if (not isinstance(cfg, dict) or not cfg.get(engines.CODEX) or not isinstance(cfg.get("standalone"), bool)
                or not isinstance(cfg.get("session"), str) or not isinstance(cfg.get("environment"), str)
                or "steer_dir" in cfg or cfg.get("thread", tid) != tid
                or cfg.get("run", run) != run or str(cfg.get("stop_file")) != str(folder / "stop")):
            return None
    except (OSError, ValueError):
        return None
    record = {k: cfg.get(k, "") for k in ("message", "session", "model", "environment", "request_guard")}
    return {**record, "thread": tid, "run": run, "provider": engines.CODEX, "status": "unknown", "source": "native-launch"}


def legacy_receipt(tid: str, thread: dict[str, Any]) -> dict[str, Any] | None:
    record = launch_receipt(tid, thread)
    if record and thread.get("observedRun") == record["run"]:
        return None
    if not record or retired(guard(tid), record["run"]):
        return None
    complete, failed = False, False
    try:
        lines = pathlib.Path(thread["log"]).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        lines = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        complete |= event.get("type") == "turn.completed"
        failed |= event.get("type") in ("error", "turn.failed") or (event.get("type") == "result" and event.get("is_error") is True)
    return None if complete and not failed else record


def guard_version(path: pathlib.Path) -> str:
    """Snapshot of this exact guard, including a torn/missing payload; no request text is authority."""
    _ensure_migrated(path)
    if os.path.lexists(path.parent) and _linked(path.parent):
        raise ValueError("unsafe guard location")
    if os.path.lexists(path):
        if _linked(path):
            raise ValueError("unsafe guard location")
        for entry in sorted(path.iterdir()):
            if _linked(entry) or entry.is_dir():
                raise ValueError("unsafe guard contents")
    row = _store_for(path).get_active_cloud_guard(path.name)
    digest = hashlib.sha256()
    if row is not None:
        digest.update(board_db.canonical([row["id"], row["rev"], row["state"], row["payload_json"]]).encode())
    return digest.hexdigest()


def _is_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _watcher_identity(record: dict[str, Any], t: dict[str, Any], expected_run: str) -> tuple[Any, int | None]:
    raw_pid = record.get("watcher_pid")
    if _is_int(raw_pid) and raw_pid > 0:
        raw_started = record.get("watcher_started")
        if not _is_int(raw_started) and t.get("runId") == expected_run and _is_int(t.get("pid")) and t.get("pid") == raw_pid:
            raw_started = t.get("pidStarted")
        return raw_pid, raw_started if _is_int(raw_started) else None
    if raw_pid is None and t.get("runId") == expected_run:
        raw_started = t.get("pidStarted")
        return t.get("pid"), raw_started if _is_int(raw_started) else None
    return raw_pid, None


def _watcher_alive(pid: Any, started: int | None) -> bool:
    """True unless the recorded watcher process is verifiably gone (including PID reuse via start timestamp)."""
    from . import peers, runs
    if not _is_int(pid) or pid <= 0:
        return True
    started_ts = started if _is_int(started) else None
    if pid == os.getpid():
        if started_ts is not None:
            actual = peers.started(pid)
            if actual is not None and actual != started_ts:
                return False
        return True
    if started_ts is not None:
        try:
            return bool(runs.pid_alive(pid, started=started_ts))
        except TypeError:
            actual = peers.started(pid)
            if actual is not None and actual != started_ts:
                return False
    return bool(runs.pid_alive(pid))


def request_info(tid: str) -> dict[str, Any]:
    """Read-only page description; its version is required to recover a damaged guard."""
    from . import cloud, store
    t = store.state["threads"].get(tid) or {}
    path = guard(tid)
    out: dict[str, Any] = {"available": False, "can_abandon": False, "remote_status": "unknown"}
    if not t.get("cloud") or cloud.provider(t) != engines.CODEX:
        return out
    damaged = False
    try:
        version = guard_version(path)
        row = _store_for(path).get_active_cloud_guard(path.name)
        if row is not None:
            out.update(available=True, version=version, created_at=row["created_at"])
            try:
                record = json.loads(row["payload_json"])
            except ValueError:
                record, damaged = None, True
            if not isinstance(record, dict) or not record:
                record, damaged = None, True
            if damaged:
                record = launch_receipt(tid, t)
                if record and record.get("request_guard") != str(path):
                    record = None
        else:
            record = legacy_receipt(tid, t)
            if record:
                out.update(available=True, version=version)
    except (OSError, ValueError) as exc:
        out.update(available=True, error="guard contents cannot be safely inspected")
        out["retryable"] = isinstance(exc, OSError) and any(
            text in str(exc).lower() for text in ("database is locked", "database table is locked", "database is busy"))
        return out
    out["damaged"] = damaged
    if not record or record.get("thread") != tid or record.get("provider") != engines.CODEX or not record.get("run"):
        out["error"] = "no trusted native launch identity for this guard; it remains blocked"
        return out
    out["run"] = record["run"]
    pid, started = _watcher_identity(record, t, str(record["run"]))
    if (tid in store.procs or t.get("run") == "running" or t.get("status") == "done"
            or _watcher_alive(pid, started)):
        out["error"] = "the local watcher must be verifiably gone; closed or proposed work cannot be changed here"
        return out
    out["can_abandon"] = True
    return out


def may_abandon(by: Any) -> bool:
    """Only the user (the page) or a verified supervisor relay may retire a cloud request (board/db.py
    finish_abandon_cloud_guard checks the same)."""
    return by == "user" or str(by or "").startswith("supervisor:")


def abandon(tid: str, expected_run: str, why: str, expected_version: str = "", by: str = "user") -> str:
    """The page's action, or a verified relay's in its own name (by "supervisor:<via>", board/web.py RELAY_ACTIONS).
    Under store.lock; retire locally, hold, and never submit/cancel.

    Permanent message tombstones prevent replay. The archived receipt records unknown remote status.
    """
    from . import cloud, store
    t = store.state["threads"].get(tid)
    if not t or not t.get("cloud") or cloud.provider(t) != engines.CODEX:
        return "no native Codex cloud thread"
    if tid in store.procs or t.get("run") == "running" or t.get("status") == "done":
        return "the watcher must end first; held or closed work cannot be changed here"
    path = guard(tid)
    info = request_info(tid)
    if not info.get("can_abandon"):
        return str(info.get("error") or "no unresolved request")
    if (expected_version and expected_version != info.get("version")) or (info.get("damaged") and not expected_version):
        return "the guard changed or needs a fresh page confirmation"
    try:
        row = _store_for(path).get_active_cloud_guard(path.name)
        record = (launch_receipt(tid, t) if info.get("damaged") else
                  json.loads(row["payload_json"]) if row is not None else legacy_receipt(tid, t))
    except (OSError, ValueError):
        return "the request changed while it was inspected"
    if info.get("damaged") and isinstance(record, dict):
        record["receipt_state"] = "damaged-reconstructed-from-native-launch"
    if (not isinstance(record, dict) or record.get("thread") != tid or record.get("provider") != engines.CODEX
            or not expected_run or record.get("run") != expected_run):
        return "the unresolved request changed or has no matching receipt"
    if record.get("status") == "refused-active":
        return "the instruction is queued for delivery, not an uncertain submission"
    pid, started = _watcher_identity(record, t, expected_run)
    if _watcher_alive(pid, started):
        return "the local watcher must be verifiably gone before local abandonment"
    if not why.strip() or len(why) > 500:
        return "provide a reason of 1 to 500 characters"
    messages = [m for m in store.state["messages"] if m.get("thread") == tid]
    mids = {str(m["id"]) for m in messages if m.get("id")}
    if record.get("message"):
        mids.add(str(record["message"]))
    if by != "user" and not by.startswith("supervisor:"):
        return "only the page or a verified relay can manually abandon a cloud request"
    try:
        staged = _store_for(path).staged_cloud_abandons(path.name, _hash(expected_run))
    except (OSError, ValueError):
        return "the request changed while it was inspected"
    if staged:
        # An earlier abandonment of this run was saved but stopped before its guard was released (a failed save,
        # a restart): its audit (who, why, the hold before it) and its tombstones stand. The repeat completes it, and
        # fences the thread's messages that came since as well.
        first = staged[0]["record"]
        mids |= set(map(str, first.get("blocked_messages") or []))
        audit = dict(first, blocked_messages=sorted(mids))
        if not may_abandon(first.get("by")):
            # staged by a party that may not retire a request (the decision engine did, before that was taken
            # back): it could never finish on that party's word. This request is the authority now; the audit keeps
            # who staged it, and why
            audit.update(by=by, staged_by=first.get("by"), authorized_at=store.now())
        _store_for(path).stage_abandon_cloud_guard(
            tid, path.name, expected_run, _hash(expected_run), audit, sorted(mids))
        _hold_abandoned(tid, t, audit, mids)
        store.log_decision({"thread": tid, "decision": "cloud-request-abandon-resumed", "source": by, "by": by,
                            "run": expected_run, "remote_status": "unknown",
                            **({"staged_by": audit["staged_by"]} if "staged_by" in audit else {})})
        return ""
    record.update(status="abandoned", remote_status="unknown", by=by, at=store.now(), reason=why,
                  previous_hold=t.get("hold"), blocked_messages=sorted(mids))
    # The audit and tombstones are durable in board.db BEFORE releasing admission protection.
    _store_for(path).stage_abandon_cloud_guard(
        tid, path.name, expected_run, _hash(expected_run), record, sorted(mids), damaged=bool(info.get("damaged")))
    store.log_decision({"thread": tid, "decision": "cloud-request-abandoned", "source": by, "by": by,
                        "run": expected_run, "session": record.get("session"), "remote_status": "unknown", "reason": why})
    _hold_abandoned(tid, t, record, mids)
    return ""


def _hold_abandoned(tid: str, t: dict[str, Any], record: dict[str, Any], mids: set[str]) -> None:
    """The board's half of an abandonment: a stop hold in the abandoning party's name and the thread's waiting
    messages stopped (only those the abandonment names). Under store.lock."""
    from . import holds, store
    by = str(record.get("by") or "user")
    if not t.get("hold") or t["hold"].get("by") != "user":
        holds.put(tid, t, "native cloud request abandoned locally; remote status unknown", by, stop=True)
    else:
        t["hold"] = dict(t["hold"], stop=True)
    for msg in store.state["messages"]:
        if msg.get("thread") == tid and str(msg.get("id")) in mids and msg.get("state") in ("queued", "pending", "steering"):
            msg.update(state="stopped", remoteAbandoned=True)
    t.pop("limit", None)
    t.pop("autoContinue", None)
    t.pop("cutOff", None)
    t["needs"] = "Request abandoned locally; remote status unknown. The thread remains on hold."


def finish_abandon(tid: str, expected_run: str) -> str:
    """After Board has persisted the stop hold, release admission while retaining every receipt."""
    from . import store
    t = store.state["threads"].get(tid) or {}
    path = guard(tid)
    if not (t.get("hold") or {}).get("stop") or tid in store.procs or t.get("run") == "running":
        return "the thread changed while abandonment was saved; admission remains blocked"
    _ensure_migrated(path)
    try:
        return _store_for(path).finish_abandon_cloud_guard(path.name, expected_run, _hash(expected_run))
    except (OSError, ValueError):
        return "abandonment could not finish; admission remains blocked"


def resume_abandons() -> list[str]:
    """At start: finish every abandonment that was saved in board.db but stopped before its guard was released (the
    save of its stop hold failed, or the board ended in between). The hold is put again and saved first, as the page's
    request does. Only the guard of the abandoned run itself is released: a thread whose active guard belongs to
    another (newer) run, or that runs again, is left as it is, and so is one staged by a party that may not retire a
    request (it waits for the page's or a supervisor's repeat). Not under store.lock."""
    from . import cloud, store
    try:
        staged = _store_for().staged_cloud_abandons()
    except (OSError, ValueError):
        return []
    done = []
    for row in staged:
        record = row["record"]
        tid, run = str(record.get("thread") or ""), str(row["run_id"] or "")
        path = guard(tid)
        if not tid or not run or path.name != row["thread_hash"] or record.get("run") != run:
            continue
        if not may_abandon(record.get("by")):
            continue                                     # staged on a word that cannot retire it: waits for a person
        try:
            active = get_guard(path)
        except (OSError, ValueError):
            continue
        if not active or active.get("run") != run:
            continue                                     # released already, or a newer run's guard: never touched
        with store.lock:
            t = store.state["threads"].get(tid)
            if (not t or not t.get("cloud") or cloud.provider(t) != engines.CODEX or tid in store.procs
                    or t.get("run") == "running"):
                continue
            _hold_abandoned(tid, t, record, set(map(str, record.get("blocked_messages") or [])))
        store.save_and_push()
        store.flush()
        with store.lock:
            why = finish_abandon(tid, run)
        if not why:
            done.append(tid)
            store.log_decision({"thread": tid, "decision": "cloud-request-abandon-resumed", "source": "board",
                                "by": record.get("by"), "run": run, "remote_status": "unknown"})
    return done


def release_guard(
    tid: str,
    run_id: str,
    *,
    state: str,
    reason: str,
    audit_extra: dict[str, Any] | None = None,
    expected_run: str | None = None,
    expected_version: str | None = None,
) -> bool:
    """Atomically release an active cloud guard in board.db and record its retired run receipt."""
    path = guard(tid)
    _ensure_migrated(path)
    return _store_for(path).release_cloud_guard(
        tid, path.name, run_id, _hash(run_id),
        state=state, reason=reason, audit_extra=audit_extra,
        expected_run=expected_run, expected_version=expected_version)


def reconcile_pre_receipt(tid: str, expected_run: str, turn_id: str = "", expected_version: str = "") -> bool:
    """Retire a pre-receipt guard after --board-observe confirmed every remote turn is completed (not inProgress),
    without forcing the thread into hold."""
    path = guard(tid)
    _ensure_migrated(path)
    audit_extra: dict[str, Any] = {"remote_status": "completed", "by": "observer"}
    if turn_id:
        audit_extra["turn"] = turn_id
    try:
        return _store_for(path).release_cloud_guard(
            tid, path.name, expected_run, _hash(expected_run),
            state="reconciled", reason="pre-receipt-completed",
            audit_extra=audit_extra, require_pre_receipt=True,
            expected_run=expected_run, expected_version=expected_version or None)
    except (OSError, ValueError):
        return False


def claim(cfg: dict[str, Any]) -> pathlib.Path | None:
    """Atomic across relay processes in board.db. A damaged or active record still blocks after a crash."""
    from . import peers
    if not cfg.get("request_guard"):
        return None  # older run configs and standalone relay callers
    path = pathlib.Path(cfg["request_guard"])
    data_dir = _data_dir_for(path)
    _ensure_migrated(path)
    tid = str(cfg.get("thread") or "")
    run_id = str(cfg.get("run") or "")
    message_id = str(cfg.get("message") or "")
    root = path.parent
    if os.path.lexists(path) or (os.path.lexists(root) and _linked(root)):
        raise FileExistsError("unsafe legacy guard blocks submission")
    collected_dir = root / "collected"
    abandoned_dir = root / "abandoned"
    if ((os.path.lexists(collected_dir) and _linked(collected_dir))
            or (os.path.lexists(abandoned_dir) and _linked(abandoned_dir))
            or _legacy_index_broken(data_dir)
            or (message_id and os.path.lexists(collected(path, message_id)))
            or (run_id and (os.path.lexists(abandoned_run(path, run_id)) or retired(path, run_id)))):
        raise FileExistsError("this Board message has replay protection or unavailable history; submission blocked")
    record: dict[str, Any] = {k: cfg.get(k, "") for k in ("thread", "message", "run", "session", "model", "environment")}
    watcher_started = peers.started(os.getpid())
    record.update(provider=engines.CODEX, status="unknown", watcher_pid=os.getpid())
    if watcher_started is not None:
        record["watcher_started"] = watcher_started
    _store_for(path).claim_cloud_guard(tid, path.name, run_id, _hash(run_id), message_id, _hash(message_id), record)
    return path


def receipt(path: pathlib.Path | None, **facts: Any) -> None:
    if path is None:
        return
    _ensure_migrated(path)
    _store_for(path).update_cloud_guard(path.name, facts)


def mark_cancelled(tid: str, *, by: str = "user", run_id: str = "") -> bool:
    """Record explicit user/supervisor cancellation on an active Codex cloud guard in board.db.

    The guard itself remains intact (so no duplicate remote turn can be submitted blindly), while
    recording `cancel_requested=True`, `cancelled_by`, and `cancelled_at` so observers and recovery
    loops never silently restart a cancelled remote turn.
    """
    path = guard(tid)
    _ensure_migrated(path)
    try:
        active = get_guard(path)
    except (OSError, ValueError):
        return False
    if not active:
        return False
    if run_id and active.get("run") and str(active.get("run")) != run_id:
        return False
    receipt(path, cancel_requested=True, cancelled_by=by, cancelled_at=board_db.utc_stamp())
    return True


def completed(
    path: pathlib.Path | None,
    *,
    expected_run: str | None = None,
    expected_version: str | None = None,
) -> None:
    if path is None:
        return
    # Called only by the owning relay after its matching native exec completed and exited.
    _ensure_migrated(path)
    _store_for(path).complete_cloud_guard(
        path.name, expected_run=expected_run, expected_version=expected_version)


def seen(path: pathlib.Path, message: str) -> bool:
    data_dir = _data_dir_for(path)
    _ensure_migrated(path)
    if _store_for(path).cloud_message_seen(path.name, _hash(message)):
        return True
    root = path.parent
    marker = collected(path, message)
    return (os.path.lexists(marker)
            or (os.path.lexists(root) and _linked(root))
            or (os.path.lexists(marker.parent) and _linked(marker.parent))
            or _legacy_index_broken(data_dir))


def retired(path: pathlib.Path, run: str) -> bool:
    if not run:
        return False
    _ensure_migrated(path)
    if _store_for(path).cloud_run_retired(path.name, _hash(run)):
        return True
    archive = abandoned_run(path, run)
    rel = archive / "released.json"
    if (not rel.is_file() or _linked(rel) or _linked(archive)
            or _linked(archive.parent) or _linked(path.parent)):
        return False
    try:
        parsed = json.loads(rel.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(parsed, dict)


def compact(now: float | None = None) -> int:
    """Hourly bounded retention: migrate any legacy disk receipts and compact old full payloads in board.db.

    Minimal identity records do not expire: expiring them would authorize an old request twice.
    Active, unreleased, malformed or linked artifacts are never removed.
    """
    data_dir = _data_dir_for()
    migrated = migrate_legacy(data_dir, raise_on_corrupt_index=True)
    cutoff = (time.time() if now is None else now) - FULL_RECEIPT_KEEP_S
    cutoff_iso = datetime.fromtimestamp(cutoff, tz=UTC).isoformat().replace("+00:00", "Z")
    compacted = _store_for().compact_cloud_runs(cutoff_iso, batch=COMPACT_BATCH)
    return migrated + compacted
