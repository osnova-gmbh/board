"""Fail closed when native cloud exec cannot safely attach to an earlier submission.

The CLI resume command submits a NEW turn. A watcher exit is never a remote receipt.
The per-thread directory is also an interprocess admission guard, claimed before native exec.
"""
import hashlib
import json
import os
import pathlib
import re
import sqlite3
import time
import uuid
from typing import Any

from . import config, store

CHECK = re.compile(r"Check Cloud thread ([A-Za-z0-9-]+) \(message ([A-Za-z0-9-]+)\)")
WAIT = ("Cloud request unresolved: the remote turn may still be running. "
        "Native exec has no read-only status/attach command; submission is blocked until a verified remote result is available.")


def guard(tid: str) -> pathlib.Path:
    return config.DATA / "cloud-requests" / hashlib.sha256(tid.encode()).hexdigest()


def collected(path: pathlib.Path, message: str) -> pathlib.Path:
    return path.parent / "collected" / (path.name + "-" + hashlib.sha256(message.encode()).hexdigest() + ".json")


def reason(tid: str, thread: dict[str, Any], message: str = "") -> str:
    """Under store.lock in Board; no subprocess or network I/O. Include pre-upgrade failures."""
    from . import cloud
    if not thread.get("cloud") or cloud.provider(thread) != "codex":
        return ""
    if guard(tid).exists():
        return WAIT
    if message and seen(guard(tid), message):
        return "Cloud request already collected/retired or replay history unavailable: submission of this Board message is blocked."
    return WAIT if legacy_receipt(tid, thread) else ""


def abandoned_run(path: pathlib.Path, run: str) -> pathlib.Path:
    return path.parent / "abandoned" / (path.name + "-" + hashlib.sha256(run.encode()).hexdigest())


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
    """Snapshot of this exact guard, including a torn/missing request file; no request text is authority."""
    digest = hashlib.sha256()
    if path.exists():
        if _linked(path) or _linked(path.parent):
            raise ValueError("unsafe guard location")
        info = path.stat()
        digest.update(str((info.st_ino, info.st_mtime_ns, info.st_ctime_ns)).encode())
        for entry in sorted(path.iterdir()):
            if entry.is_symlink() or entry.is_dir():
                raise ValueError("unsafe guard contents")
            info = entry.stat()
            digest.update(str((entry.name, info.st_ino, info.st_mtime_ns, info.st_size)).encode())
            if entry.name == "request.json":
                digest.update(entry.read_bytes())
    return digest.hexdigest()


def request_info(tid: str) -> dict[str, Any]:
    """Read-only page description; its version is required to recover a damaged guard."""
    from . import cloud, runs
    t = store.state["threads"].get(tid) or {}
    path = guard(tid)
    out: dict[str, Any] = {"available": False, "can_abandon": False, "remote_status": "unknown"}
    if not t.get("cloud") or cloud.provider(t) != "codex":
        return out
    damaged = False
    try:
        if path.exists():
            out.update(available=True, version=guard_version(path))
            try:
                record = json.loads((path / "request.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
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
                out.update(available=True, version=guard_version(path))
    except (OSError, ValueError):
        out.update(available=True, error="guard contents cannot be safely inspected")
        return out
    out["damaged"] = damaged
    if not record or record.get("thread") != tid or record.get("provider") != "codex" or not record.get("run"):
        out["error"] = "no trusted native launch identity for this guard; it remains blocked"
        return out
    out["run"] = record["run"]
    pid = record.get("watcher_pid") or (t.get("pid") if t.get("runId") == record["run"] else None)
    if (tid in store.procs or t.get("run") == "running" or t.get("status") == "done" or t.get("held")
            or not isinstance(pid, int) or pid <= 0 or pid == os.getpid() or runs.pid_alive(pid)):
        out["error"] = "the local watcher must be verifiably gone; closed or proposed work cannot be changed here"
        return out
    out["can_abandon"] = True
    return out


def abandon(tid: str, expected_run: str, why: str, expected_version: str = "") -> str:
    """Authenticated page action only. Under store.lock; retire locally, hold, and never submit/cancel.

    Permanent message tombstones prevent replay. The archived receipt records unknown remote status.
    """
    from . import cloud, holds, runs
    t = store.state["threads"].get(tid)
    if not t or not t.get("cloud") or cloud.provider(t) != "codex":
        return "no native Codex cloud thread"
    if tid in store.procs or t.get("run") == "running" or t.get("status") == "done" or t.get("held"):
        return "the watcher must end first; held or closed work cannot be changed here"
    path = guard(tid)
    info = request_info(tid)
    if not info.get("can_abandon"):
        return str(info.get("error") or "no unresolved request")
    if (expected_version and expected_version != info.get("version")) or (info.get("damaged") and not expected_version):
        return "the guard changed or needs a fresh page confirmation"
    try:
        record = (launch_receipt(tid, t) if info.get("damaged") else
                  json.loads((path / "request.json").read_text(encoding="utf-8")) if path.exists() else legacy_receipt(tid, t))
    except (OSError, ValueError):
        return "the request changed while it was inspected"
    if info.get("damaged") and isinstance(record, dict):
        record["receipt_state"] = "damaged-reconstructed-from-native-launch"
    if (not isinstance(record, dict) or record.get("thread") != tid or record.get("provider") != "codex"
            or not expected_run or record.get("run") != expected_run):
        return "the unresolved request changed or has no matching receipt"
    pid = record.get("watcher_pid") or (t.get("pid") if t.get("runId") == expected_run else None)
    if not isinstance(pid, int) or pid <= 0 or pid == os.getpid() or runs.pid_alive(pid):
        return "the local watcher must be verifiably gone before local abandonment"
    if not why.strip() or len(why) > 500:
        return "provide a reason of 1 to 500 characters"
    archive = abandoned_run(path, expected_run)
    messages = [m for m in store.state["messages"] if m.get("thread") == tid]
    mids = {str(m["id"]) for m in messages if m.get("id")}
    if record.get("message"):
        mids.add(str(record["message"]))
    record.update(status="abandoned", remote_status="unknown", by="user", at=store.now(), reason=why, previous_hold=t.get("hold"),
                  blocked_messages=sorted(mids))
    if not path.exists():
        path.mkdir(parents=True)
        _write_json(path / "request.json", record)
    archive.mkdir(parents=True, exist_ok=True)
    if info.get("damaged"):
        original = path / "request.json"
        if original.exists():
            original.rename(archive / ("damaged-" + str(time.time_ns()) + ".json"))
        _write_json(original, record)
    # The audit and tombstones are durable BEFORE removing admission protection.
    _write_json(archive / "request.json", record)
    for mid in mids:
        destination = collected(path, mid)
        if not destination.exists():
            _write_json(destination, {"thread": tid, "message": mid, "run": expected_run,
                                      "provider": "codex", "status": "abandoned", "at": record["at"]})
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
    t["needs"] = "Request abandoned locally; remote status unknown. The thread remains on hold."
    return ""


def finish_abandon(tid: str, expected_run: str) -> str:
    """After Board has persisted the stop hold, release admission while retaining every receipt."""
    t = store.state["threads"].get(tid) or {}
    path, archive = guard(tid), abandoned_run(guard(tid), expected_run)
    if not (t.get("hold") or {}).get("stop") or tid in store.procs or t.get("run") == "running":
        return "the thread changed while abandonment was saved; admission remains blocked"
    try:
        record = json.loads((path / "request.json").read_text(encoding="utf-8"))
        audit = json.loads((archive / "request.json").read_text(encoding="utf-8"))
        if (not isinstance(record, dict) or not isinstance(audit, dict) or record.get("run") != expected_run
                or audit.get("run") != expected_run or audit.get("by") != "user"):
            return "the request changed while abandonment was saved; admission remains blocked"
        _write_json(archive / "released.json", {"run": expected_run, "at": store.now()})
        path.rename(archive / "guard")
    except (OSError, ValueError):
        return "abandonment could not finish; admission remains blocked"
    return ""


def _write_json(path: pathlib.Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as out:
        json.dump(record, out)
        out.flush()
        os.fsync(out.fileno())
    temporary.replace(path)


def claim(cfg: dict[str, Any]) -> pathlib.Path | None:
    """Atomic across relay processes. An empty/torn record still blocks, including after a crash."""
    if not cfg.get("request_guard"):
        return None  # older run configs and standalone relay callers
    path = pathlib.Path(cfg["request_guard"])
    path.parent.mkdir(parents=True, exist_ok=True)
    if seen(path, str(cfg.get("message") or "")):
        raise FileExistsError("this Board message has replay protection or unavailable history; submission blocked")
    path.mkdir()  # FileExistsError: another run owns this thread, even if its watcher died
    # Completion can race the first archive check and release the guard just before mkdir.
    if seen(path, str(cfg.get("message") or "")):
        path.rmdir()
        raise FileExistsError("this Board message has replay protection or unavailable history; submission blocked")
    record = {k: cfg.get(k, "") for k in ("thread", "message", "run", "session", "model", "environment")}
    record.update(provider="codex", status="unknown", watcher_pid=os.getpid())
    with (path / "request.json").open("w", encoding="utf-8") as out:
        json.dump(record, out)
        out.flush()
        os.fsync(out.fileno())
    return path


def receipt(path: pathlib.Path | None, **facts: Any) -> None:
    if path is None:
        return
    record_file = path / "request.json"
    record = json.loads(record_file.read_text(encoding="utf-8"))
    record.update(facts)
    temporary = path / "request.tmp"
    with temporary.open("w", encoding="utf-8") as out:
        json.dump(record, out)
        out.flush()
        os.fsync(out.fileno())
    temporary.replace(record_file)


def completed(path: pathlib.Path | None) -> None:
    if path is not None:
        # Called only by the owning relay after its matching native exec completed and exited.
        record = json.loads((path / "request.json").read_text(encoding="utf-8"))
        archive = collected(path, str(record["message"]))
        archive.parent.mkdir(parents=True, exist_ok=True)
        receipt(path, status="completed")
        (path / "request.json").replace(archive)
        path.rmdir()


FULL_RECEIPT_KEEP_S = 30 * 86400
COMPACT_BATCH = 500


def _index_file() -> pathlib.Path:
    return config.DATA / "cloud-requests" / "history.sqlite3"


def _linked(path: pathlib.Path) -> bool:
    try:
        return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)()) or bool(
            getattr(path.lstat(), "st_file_attributes", 0) & 0x400)
    except OSError:
        return True


def _verify_index(connection: sqlite3.Connection) -> None:
    fence = _index_file().with_suffix(".required")
    if not fence.exists():
        return
    try:
        expected = json.loads(fence.read_text(encoding="utf-8"))["identity"]
        found = connection.execute("SELECT value FROM metadata WHERE key='identity'").fetchone()
        if not expected or not found or found[0] != expected:
            raise ValueError("identity mismatch")
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise sqlite3.DatabaseError("cloud request replay index fence is invalid") from error


def _indexed(kind: str, key: str, *, uncertain: bool) -> bool:
    db = _index_file()
    if not db.exists():
        return uncertain if db.with_suffix(".required").exists() else False
    if _linked(db) or _linked(db.parent):
        return uncertain
    try:
        connection = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            _verify_index(connection)
            return connection.execute("SELECT 1 FROM receipts WHERE kind=? AND key=?", (kind, key)).fetchone() is not None
        finally:
            connection.close()
    except sqlite3.Error:
        return uncertain  # never forget replay protection on an unreadable index


def seen(path: pathlib.Path, message: str) -> bool:
    marker = collected(path, message)
    return marker.exists() or _indexed("message", marker.stem, uncertain=True)


def retired(path: pathlib.Path, run: str) -> bool:
    archive = abandoned_run(path, run)
    return (archive / "released.json").exists() or _indexed("run", archive.name, uncertain=False)


def compact(now: float | None = None) -> int:
    """Hourly bounded retention: old full receipts become durable compact replay/audit records.

    Minimal identity records do not expire: expiring them would authorize an old request twice.
    Active, unreleased, malformed or linked artifacts are never removed.
    """
    root = config.DATA / "cloud-requests"
    if not root.exists() or _linked(root):
        return 0
    cutoff = (time.time() if now is None else now) - FULL_RECEIPT_KEEP_S
    db = _index_file()
    if db.exists() and _linked(db):
        return 0
    fence = db.with_suffix(".required")
    if fence.exists() and not db.exists():
        raise sqlite3.DatabaseError("cloud request replay index is missing; restore it before cleanup")
    if fence.exists() and _linked(fence):
        return 0
    connection = sqlite3.connect(db, timeout=5)
    count = 0
    try:
        connection.execute("PRAGMA synchronous=FULL")
        _verify_index(connection)
        connection.execute("CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT)")
        row = connection.execute("SELECT value FROM metadata WHERE key='identity'").fetchone()
        identity = row[0] if row else uuid.uuid4().hex
        connection.execute("INSERT OR IGNORE INTO metadata VALUES ('identity', ?)", (identity,))
        connection.execute("CREATE TABLE IF NOT EXISTS receipts (kind TEXT, key TEXT, payload TEXT, PRIMARY KEY(kind,key))")
        connection.commit()
        if not fence.exists():
            _write_json(fence, {"identity": identity})
        folder = root / "collected"
        if folder.is_dir() and not _linked(folder):
            for path in folder.glob("*.json"):
                if count >= COMPACT_BATCH:
                    break
                try:
                    if _linked(path) or path.stat().st_mtime > cutoff:
                        continue
                    record = json.loads(path.read_text(encoding="utf-8"))
                    if (not isinstance(record, dict) or not record.get("thread") or not record.get("message")
                            or record.get("status") not in ("completed", "abandoned")
                            or collected(guard(str(record["thread"])), str(record["message"])) != path):
                        continue
                    minimal = {k: record[k] for k in ("thread", "message", "run", "status", "at") if k in record}
                    with connection:
                        connection.execute("INSERT OR IGNORE INTO receipts VALUES (?,?,?)", ("message", path.stem, json.dumps(minimal)))
                    path.unlink()  # only after the index transaction committed
                    count += 1
                except (OSError, ValueError):
                    continue
        folder = root / "abandoned"
        if folder.is_dir() and not _linked(folder):
            for archive in folder.iterdir():
                if count >= COMPACT_BATCH:
                    break
                try:
                    audit, released = archive / "request.json", archive / "released.json"
                    if (not archive.is_dir() or _linked(archive) or not released.is_file() or _linked(released)
                            or not audit.is_file() or _linked(audit) or max(audit.stat().st_mtime, released.stat().st_mtime) > cutoff):
                        continue
                    record = json.loads(audit.read_text(encoding="utf-8"))
                    if (not isinstance(record, dict) or record.get("by") != "user" or record.get("status") != "abandoned"
                            or not record.get("thread") or not record.get("run")
                            or abandoned_run(guard(str(record["thread"])), str(record["run"])) != archive
                            or guard(str(record["thread"])).exists()):
                        continue
                    release = json.loads(released.read_text(encoding="utf-8"))
                    if not isinstance(release, dict) or release.get("run") != record["run"] or not release.get("at"):
                        continue
                    payloads = []
                    safe = True
                    for entry in archive.iterdir():
                        if _linked(entry):
                            safe = False
                            break
                        if entry.is_dir():
                            if entry.name != "guard":
                                safe = False
                                break
                            for child in entry.iterdir():
                                if _linked(child) or not child.is_file() or child.name not in ("request.json", "request.tmp"):
                                    safe = False
                                    break
                                payloads.append(child)
                        elif entry.is_file() and (entry.name in ("request.json", "released.json") or re.fullmatch(r"damaged-[0-9]+\.json", entry.name)):
                            payloads.append(entry)
                        else:
                            safe = False
                            break
                    if not safe:
                        continue
                    minimal = {k: record[k] for k in ("thread", "run", "session", "provider", "by", "reason", "at", "remote_status", "status") if k in record}
                    with connection:
                        for mid in record.get("blocked_messages") or []:
                            marker = collected(guard(str(record["thread"])), str(mid))
                            connection.execute("INSERT OR IGNORE INTO receipts VALUES (?,?,?)", ("message", marker.stem, '{"status":"abandoned"}'))
                        connection.execute("INSERT OR IGNORE INTO receipts VALUES (?,?,?)", ("run", archive.name, json.dumps(minimal)))
                    for entry in payloads:
                        entry.unlink()
                    if (archive / "guard").exists():
                        (archive / "guard").rmdir()
                    archive.rmdir()
                    count += 1
                except (OSError, ValueError):
                    continue
    finally:
        connection.close()
    return count
