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
    if not thread.get("cloud") or thread.get("cloudProvider", thread.get("engine")) != "codex":
        return ""
    if guard(tid).exists():
        return WAIT
    if message and collected(guard(tid), message).exists():
        return "Cloud request already collected: repeated execution of the same Board message is blocked."
    for msg in reversed(store.state["messages"]):
        if msg.get("thread") != tid or msg.get("state") not in ("failed", "stopped"):
            continue
        text = str(msg.get("answer") or "")
        if ("remote thread already has an active turn" in text or CHECK.search(text)
                or (thread.get("cloudSid") and (msg.get("remoteCancelConfirmed") is False
                    or ("launchSkills" in msg and (msg.get("brokeOff") or msg.get("stalled")))))):
            return WAIT
    return ""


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
    record.update(provider="codex", status="unknown")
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
