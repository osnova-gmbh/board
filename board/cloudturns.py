"""Fail closed when native cloud exec cannot safely attach to an earlier submission.

The CLI resume command submits a NEW turn. A watcher exit is never a remote receipt.
The per-thread directory is also an interprocess admission guard, claimed before native exec.
"""
import hashlib
import json
import os
import pathlib
import re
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
    if message and collected(guard(tid), message).exists():
        return "Cloud request already collected or retired: repeated execution of the same Board message is blocked."
    return WAIT if legacy_receipt(tid, thread) else ""


def abandoned_run(path: pathlib.Path, run: str) -> pathlib.Path:
    return path.parent / "abandoned" / (path.name + "-" + hashlib.sha256(run.encode()).hexdigest())


def legacy_receipt(tid: str, thread: dict[str, Any]) -> dict[str, Any] | None:
    """Only a native launch configuration and its own Board log establish a pre-guard run.

    Never interpret agent answers, user messages, or errors quoted inside agent messages as receipts.
    An incomplete stream for an authenticated native launch is unknown even without an error string.
    """
    run = str(thread.get("runId") or "")
    if not all(re.fullmatch(r"[A-Za-z0-9_-]{1,80}", part) for part in (tid, run)):
        return None
    if (abandoned_run(guard(tid), run) / "released.json").exists():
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
        complete, failed = False, False
        try:
            lines = log.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            lines = []  # the native launch receipt exists; a missing stream is not completion
        for line in lines:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            complete |= event.get("type") == "turn.completed"
            failed |= event.get("type") in ("error", "turn.failed") or (event.get("type") == "result" and event.get("is_error") is True)
        if complete and not failed:
            return None
    except (OSError, ValueError):
        return None
    record = {k: cfg.get(k, "") for k in ("message", "session", "model", "environment")}
    return {**record, "thread": tid, "run": run, "provider": "codex", "status": "unknown", "source": "legacy-launch"}


def abandon(tid: str, expected_run: str, why: str) -> str:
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
    try:
        record = json.loads((path / "request.json").read_text(encoding="utf-8")) if path.exists() else legacy_receipt(tid, t)
    except (OSError, ValueError):
        return "unreadable request receipt: automatic release is unsafe"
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
    if collected(path, str(cfg.get("message") or "")).exists():
        raise FileExistsError("this Board message already completed; repeated submission blocked")
    path.mkdir()  # FileExistsError: another run owns this thread, even if its watcher died
    # Completion can race the first archive check and release the guard just before mkdir.
    if collected(path, str(cfg.get("message") or "")).exists():
        path.rmdir()
        raise FileExistsError("this Board message already completed; repeated submission blocked")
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
