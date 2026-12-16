"""Fail closed when native cloud exec cannot safely attach to an earlier submission.

The CLI resume command submits a NEW turn. A watcher exit is never a remote receipt.
The per-thread row in board.db's runs table is an interprocess admission guard, claimed before native exec.
"""
from datetime import UTC, datetime
import hashlib
import json
import os
import pathlib
import re
import time
from typing import Any

from . import config, db as board_db, store

CHECK = re.compile(r"Check Cloud thread ([A-Za-z0-9-]+) \(message ([A-Za-z0-9-]+)\)")
WAIT = ("Cloud request unresolved: the remote turn may still be running. "
        "Submission is blocked until a supported observer verifies a matching remote result.")
FULL_RECEIPT_KEEP_S = 30 * 86400
COMPACT_BATCH = 500


def guard(tid: str) -> pathlib.Path:
    """Canonical legacy identifier path for a thread's cloud guard; no longer created on disk."""
    return config.DATA / "cloud-requests" / hashlib.sha256(tid.encode()).hexdigest()


def collected(path: pathlib.Path, message: str) -> pathlib.Path:
    return path.parent / "collected" / (path.name + "-" + hashlib.sha256(message.encode()).hexdigest() + ".json")


def abandoned_run(path: pathlib.Path, run: str) -> pathlib.Path:
    return path.parent / "abandoned" / (path.name + "-" + hashlib.sha256(run.encode()).hexdigest())


def _thread_key(target: str | pathlib.Path) -> str:
    if isinstance(target, pathlib.Path):
        return target.name
    return hashlib.sha256(target.encode()).hexdigest()


def _root_for(target: str | pathlib.Path | None = None) -> pathlib.Path:
    if isinstance(target, pathlib.Path) and target.parent.name == "cloud-requests":
        return target.parent
    return config.STATE_FILE.with_name("cloud-requests")


def _repo(target: str | pathlib.Path | None = None, *, migrate: bool = True) -> board_db.SqliteBoardStore:
    if isinstance(target, pathlib.Path) and target.parent.name == "cloud-requests" and target.parent.parent != config.DATA:
        repo = board_db.SqliteBoardStore(target.parent.parent / "board.db")
        root = target.parent
    else:
        candidate = store.board_store()
        if isinstance(candidate, board_db.SqliteBoardStore):
            repo = candidate
        else:
            repo = board_db.SqliteBoardStore(config.STATE_FILE.with_name("board.db"))
        root = repo.path.with_name("cloud-requests")
    if migrate:
        if root.exists():
            repo.migrate_cloud_requests(root)
        data_root = config.DATA / "cloud-requests"
        if data_root != root and data_root.exists():
            repo.migrate_cloud_requests(data_root)
    return repo


def _legacy_guard_dir(target: str | pathlib.Path) -> pathlib.Path:
    return _root_for(target) / _thread_key(target)


def has_guard(target: str | pathlib.Path) -> bool:
    repo = _repo(target)
    tkey = _thread_key(target)
    if repo.get_run_guard(tkey) is not None:
        return True
    return _legacy_guard_dir(target).exists()


def get_guard(target: str | pathlib.Path) -> dict[str, Any] | None:
    repo = _repo(target)
    row = repo.get_run_guard(_thread_key(target))
    if row is None or row.get("status") == "damaged":
        return None
    try:
        record = json.loads(row["payload_json"])
    except (TypeError, ValueError):
        return None
    return record if isinstance(record, dict) and record else None


def get_abandoned(target: str | pathlib.Path, run: str) -> dict[str, Any] | None:
    repo = _repo(target)
    row = repo.get_abandoned_run(_thread_key(target), run)
    if row is None:
        return None
    try:
        record = json.loads(row["payload_json"])
    except (TypeError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def reason(tid: str, thread: dict[str, Any], message: str = "") -> str:
    """Under store.lock in Board; no subprocess or network I/O. Include pre-upgrade failures."""
    from . import cloud
    if not thread.get("cloud") or cloud.provider(thread) != "codex":
        return ""
    if has_guard(tid):
        return WAIT
    if message and seen(tid, message):
        return "Cloud request already collected/retired or replay history unavailable: submission of this Board message is blocked."
    return WAIT if legacy_receipt(tid, thread) else ""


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
        if (not isinstance(cfg, dict) or not cfg.get("codex") or not isinstance(cfg.get("standalone"), bool)
                or not isinstance(cfg.get("session"), str) or not isinstance(cfg.get("environment"), str)
                or "steer_dir" in cfg or cfg.get("thread", tid) != tid
                or cfg.get("run", run) != run or str(cfg.get("stop_file")) != str(folder / "stop")):
            return None
    except (OSError, ValueError):
        return None
    record = {k: cfg.get(k, "") for k in ("message", "session", "model", "environment", "request_guard")}
    return {**record, "thread": tid, "run": run, "provider": "codex", "status": "unknown", "source": "native-launch"}


def legacy_receipt(tid: str, thread: dict[str, Any]) -> dict[str, Any] | None:
    record = launch_receipt(tid, thread)
    if record and thread.get("observedRun") == record["run"]:
        return None
    if not record or retired(tid, record["run"]):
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


def guard_version(target: str | pathlib.Path) -> str:
    """Snapshot of this exact guard, including a torn/missing payload; no request text is authority."""
    repo = _repo(target)
    if _legacy_guard_dir(target).exists():
        raise ValueError("unsafe guard contents")
    return repo.get_run_guard_version(_thread_key(target))


def _watcher_identity(record: dict[str, Any], t: dict[str, Any], expected_run: str) -> tuple[Any, int | None]:
    raw_pid = record.get("watcher_pid")
    if raw_pid:
        raw_started = record.get("watcher_started")
        if not isinstance(raw_started, int) and t.get("runId") == expected_run and t.get("pid") == raw_pid:
            raw_started = t.get("pidStarted")
        return raw_pid, raw_started if isinstance(raw_started, int) else None
    if t.get("runId") == expected_run:
        raw_started = t.get("pidStarted")
        return t.get("pid"), raw_started if isinstance(raw_started, int) else None
    return None, None


def _watcher_alive(pid: Any, started: int | None) -> bool:
    """True unless the recorded watcher process is verifiably gone (including PID reuse via start timestamp)."""
    from . import peers, runs
    if not isinstance(pid, int) or pid <= 0:
        return True
    if pid == os.getpid():
        if started is not None:
            actual = peers.started(pid)
            if actual is not None and actual != started:
                return False
        return True
    if started is not None:
        try:
            return bool(runs.pid_alive(pid, started=started))
        except TypeError:
            actual = peers.started(pid)
            if actual is not None and actual != started:
                return False
    return bool(runs.pid_alive(pid))


def request_info(tid: str) -> dict[str, Any]:
    """Read-only page description; its version is required to recover a damaged guard."""
    from . import cloud
    t = store.state["threads"].get(tid) or {}
    path = guard(tid)
    out: dict[str, Any] = {"available": False, "can_abandon": False, "remote_status": "unknown"}
    if not t.get("cloud") or cloud.provider(t) != "codex":
        return out
    damaged = False
    try:
        repo = _repo()
        tkey = _thread_key(tid)
        if _legacy_guard_dir(tid).exists():
            raise ValueError("unsafe guard contents")
        row = repo.get_run_guard(tkey)
        if row is not None:
            out.update(available=True, version=repo.get_run_guard_version(tkey))
            if row.get("status") == "damaged":
                record, damaged = None, True
            else:
                try:
                    record = json.loads(row["payload_json"])
                except (TypeError, ValueError):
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
                out.update(available=True, version=repo.get_run_guard_version(tkey))
    except (OSError, ValueError):
        out.update(available=True, error="guard contents cannot be safely inspected")
        return out
    out["damaged"] = damaged
    if not record or record.get("thread") != tid or record.get("provider") != "codex" or not record.get("run"):
        out["error"] = "no trusted native launch identity for this guard; it remains blocked"
        return out
    out["run"] = record["run"]
    pid, started = _watcher_identity(record, t, str(record["run"]))
    if (tid in store.procs or t.get("run") == "running" or t.get("status") == "done" or t.get("held")
            or _watcher_alive(pid, started)):
        out["error"] = "the local watcher must be verifiably gone; closed or proposed work cannot be changed here"
        return out
    out["can_abandon"] = True
    return out


def abandon(tid: str, expected_run: str, why: str, expected_version: str = "") -> str:
    """Authenticated page action only. Under store.lock; retire locally, hold, and never submit/cancel.

    Permanent message tombstones prevent replay. The archived receipt records unknown remote status.
    """
    from . import cloud, holds
    t = store.state["threads"].get(tid)
    if not t or not t.get("cloud") or cloud.provider(t) != "codex":
        return "no native Codex cloud thread"
    if tid in store.procs or t.get("run") == "running" or t.get("status") == "done" or t.get("held"):
        return "the watcher must end first; held or closed work cannot be changed here"
    info = request_info(tid)
    if not info.get("can_abandon"):
        return str(info.get("error") or "no unresolved request")
    if (expected_version and expected_version != info.get("version")) or (info.get("damaged") and not expected_version):
        return "the guard changed or needs a fresh page confirmation"
    repo = _repo()
    tkey = _thread_key(tid)
    if info.get("damaged"):
        record = launch_receipt(tid, t)
    else:
        row = repo.get_run_guard(tkey)
        if row is not None:
            try:
                record = json.loads(row["payload_json"])
            except (TypeError, ValueError):
                return "the request changed while it was inspected"
        else:
            record = legacy_receipt(tid, t)
    if info.get("damaged") and isinstance(record, dict):
        record["receipt_state"] = "damaged-reconstructed-from-native-launch"
    if (not isinstance(record, dict) or record.get("thread") != tid or record.get("provider") != "codex"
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
    record = dict(record)
    record.update(status="abandoned", remote_status="unknown", by="user", at=store.now(), reason=why, previous_hold=t.get("hold"),
                  blocked_messages=sorted(mids))
    # The audit and tombstones are durable in SQLite BEFORE removing admission protection.
    repo.stage_abandon_run(tkey, expected_run, record, sorted(mids), damaged=bool(info.get("damaged")))
    store.log_decision({"thread": tid, "decision": "cloud-request-abandoned", "source": "user",
                        "run": expected_run, "session": record.get("session"), "remote_status": "unknown", "reason": why})
    if not t.get("hold") or t["hold"].get("by") != "user":
        holds.put(tid, t, "native cloud request abandoned locally; remote status unknown", "user", stop=True)
    else:
        t["hold"] = dict(t["hold"], stop=True)
    for msg in messages:
        if msg.get("state") in ("queued", "pending", "steering"):
            msg.update(state="stopped", remoteAbandoned=True)
    t.pop("limit", None)
    t.pop("autoContinue", None)
    t.pop("cutOff", None)
    t["needs"] = "Request abandoned locally; remote status unknown. The thread remains on hold."
    return ""


def finish_abandon(tid: str, expected_run: str) -> str:
    """After Board has persisted the stop hold, release admission while retaining every receipt."""
    t = store.state["threads"].get(tid) or {}
    if not (t.get("hold") or {}).get("stop") or tid in store.procs or t.get("run") == "running":
        return "the thread changed while abandonment was saved; admission remains blocked"
    try:
        released = _repo().finish_abandon_run(_thread_key(tid), expected_run, store.now())
    except (OSError, ValueError):
        return "abandonment could not finish; admission remains blocked"
    if not released:
        return "the request changed while abandonment was saved; admission remains blocked"
    return ""


def reconcile_pre_receipt(tid: str, expected_run: str, turn_id: str = "") -> bool:
    """Retire a pre-receipt guard after --board-observe confirmed every remote turn is completed (not inProgress),
    without forcing the thread into hold."""
    try:
        return _repo().reconcile_pre_receipt_run(_thread_key(tid), expected_run, turn_id, store.now())
    except (OSError, ValueError):
        return False


def retire_guard(target: str | pathlib.Path, run_id: str, release_meta: dict[str, Any]) -> bool:
    """Release an active guard directly into the abandoned/released audit history."""
    return _repo(target).retire_run_guard(_thread_key(target), run_id, release_meta)


def claim(cfg: dict[str, Any]) -> pathlib.Path | None:
    """Atomic across relay processes inside SQLite. A damaged record still blocks, including after a crash."""
    from . import peers
    if not cfg.get("request_guard"):
        return None  # older run configs and standalone relay callers
    path = pathlib.Path(cfg["request_guard"])
    repo = _repo(path)
    root = _root_for(path)
    if root.exists() and board_db.SqliteBoardStore.legacy_cloud_index_uncertain(root):
        raise FileExistsError("this Board message has replay protection or unavailable history; submission blocked")
    tkey = _thread_key(path)
    if (root / tkey).exists():
        raise FileExistsError("another run owns this thread")
    record = {k: cfg.get(k, "") for k in ("thread", "message", "run", "session", "model", "environment")}
    watcher_started = peers.started(os.getpid())
    record.update(provider="codex", status="unknown", watcher_pid=os.getpid())
    if watcher_started is not None:
        record["watcher_started"] = watcher_started
    repo.claim_run_guard(tkey, str(cfg.get("run") or ""), str(cfg.get("message") or ""), record)
    return path


def receipt(path: pathlib.Path | str | None, **facts: Any) -> None:
    if path is None:
        return
    _repo(path).update_run_guard(_thread_key(path), facts)


def completed(path: pathlib.Path | str | None) -> None:
    if path is not None:
        # Called only by the owning relay after its matching native exec completed and exited.
        _repo(path).complete_run_guard(_thread_key(path), store.now())


def seen(target: str | pathlib.Path, message: str) -> bool:
    repo = _repo(target)
    tkey = _thread_key(target)
    if repo.run_message_seen(tkey, message):
        return True
    root = _root_for(target)
    if root.exists() and board_db.SqliteBoardStore.legacy_cloud_index_uncertain(root):
        return True
    return False


def retired(target: str | pathlib.Path, run: str) -> bool:
    return _repo(target).run_is_retired(_thread_key(target), run)


def compact(now: float | None = None) -> int:
    """Hourly bounded retention: old full receipts become durable compact replay/audit records in board.db.

    Minimal identity records do not expire: expiring them would authorize an old request twice.
    Active, unreleased, malformed or linked artifacts are never removed.
    """
    repo = _repo(migrate=False)
    migrated = 0
    for root in {repo.path.with_name("cloud-requests"), config.DATA / "cloud-requests"}:
        if root.exists():
            migrated += repo.migrate_cloud_requests(root)
            if root.exists():
                board_db.SqliteBoardStore.verify_legacy_cloud_index(root)
    cutoff_epoch = (time.time() if now is None else now) - FULL_RECEIPT_KEEP_S
    cutoff_iso = datetime.fromtimestamp(cutoff_epoch, UTC).isoformat().replace("+00:00", "Z")
    compacted = repo.compact_runs(cutoff_iso, COMPACT_BATCH)
    return migrated + compacted
