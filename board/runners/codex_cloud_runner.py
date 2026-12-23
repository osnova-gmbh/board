"""Relay native `codex exec --cloud --json` using the user's ChatGPT subscription.

No HTTP API, API-key authentication, or local execution fallback. stdin carries the prompt; cloud thread IDs are
published as board.cloud instead of thread.started so they never replace the local Codex conversation ID.
Stopping requests SIGINT where supported; otherwise it stops the watcher, as with the existing Claude cloud runner.
"""
import io
import json
import os
import pathlib
import queue
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))  # started with -I: the board's folder, above board/runners/
from board.engines.base import json_line, kill_child_tree
# Importing delivery loads the server store and takes a SQLite write lock before submission.
from board import cloudturns

PROVIDER = "codex"


def emit(event: dict[str, Any]) -> None:
    print(json_line(event), flush=True)


def arguments(cfg: dict[str, Any]) -> list[str]:
    args = [str(cfg[PROVIDER]), *([] if cfg.get("standalone") else ["exec"]), "--cloud", "--json", "--skip-git-repo-check"]
    if not cfg.get("session") and cfg.get("model"):
        args += ["--model", str(cfg["model"])]
    # Native Cloud exec rejects local reasoning overrides, including in older saved run plans.
    if cfg.get("session"):
        args += ["resume", str(cfg["session"])]
    elif cfg.get("environment"):
        args += ["--env", str(cfg["environment"])]
    return [*args, "-"]


# Codex runs each command as `/bin/bash -lc '<command>'` (or zsh/sh, -c). Only that exact wrapper is opened; anything
# else stays as reported, and the board's checks read it as they find it.
WRAPPER = re.compile(r"(?:/usr)?(?:/bin/)?(?:ba|z)?sh")


def inner_command(command: Any) -> Any:
    """The command a plain shell wrapper runs, else the command unchanged."""
    if isinstance(command, list) and all(isinstance(w, str) for w in command):
        words = command
    elif isinstance(command, str):
        try:
            words = shlex.split(command)
        except ValueError:
            return command
    else:
        return command
    if len(words) == 3 and WRAPPER.fullmatch(words[0]) and words[1] in ("-lc", "-c") and words[2].strip():
        return words[2]
    return command if isinstance(command, str) else shlex.join(words)


def command_item(event: dict[str, Any]) -> dict[str, Any]:
    """A command the remote agent ran, as the board records commands: the command itself (its shell wrapper kept as
    shell_command) and no cwd of its own. The remote workspace's path does not exist on this PC; like a Claude cloud
    session's commands, the command belongs to the thread's folder (the run's launch row), which names the repository."""
    item = event.get("item")
    if event.get("type") not in ("item.started", "item.completed") or not isinstance(item, dict) \
            or item.get("type") != "command_execution":
        return event
    item = dict(item)
    shown = item.get("command")
    inner = inner_command(shown)
    if inner != shown:
        item["shell_command"] = shown
        item["command"] = inner
    if "cwd" in item:
        item["remote_cwd"] = item.pop("cwd")
    return {**event, "item": item}


def event_of(raw: str, cfg: dict[str, Any]) -> dict[str, Any] | None:
    try:
        event = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(event, dict):
        return None
    if event.get("type") in ("error", "turn.failed"):
        error = event.get("error") or event.get("message") or "Codex cloud request failed"
        reason = error.get("message") if isinstance(error, dict) else error
        return {"type": "result", "is_error": True, "result": "the run ended with an error: " + str(reason)}
    if event.get("type") == "thread.started":
        sid = event.get("thread_id")
        if not isinstance(sid, str) or not sid:
            return None
        if cfg.get("session") and sid != cfg["session"]:
            return {"type": "result", "is_error": True,
                    "result": "the run ended with an error: native cloud returned another thread; result collection blocked",
                    "cloud_identity_mismatch": True}
        return {"type": "board.cloud", "provider": PROVIDER, "session": sid, "url": "", "trigger": "",
                "model": cfg.get("model") or "", "env": cfg.get("environment") or "", "tool_events": False}
    event = command_item(event)
    if event.get("type") == "turn.completed" and not event.get("model"):
        event = {**event, "model": str((event.get("usage") or {}).get("model") or cfg.get("model") or "")}
    return event


def _lines(stream: Any, lines: queue.Queue[str | None]) -> None:
    try:
        for line in stream:
            lines.put(line)
    finally:
        lines.put(None)


def _interrupt(child: subprocess.Popen[str]) -> None:
    if child.poll() is not None:
        return
    if sys.platform != "win32":
        try:
            os.killpg(child.pid, signal.SIGINT)
            child.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            pass
    kill_child_tree(child)
    child.wait(timeout=5)


def _relay(child: subprocess.Popen[str], cfg: dict[str, Any]) -> tuple[bool, bool]:
    lines: queue.Queue[str | None] = queue.Queue()
    threading.Thread(target=_lines, args=(child.stdout, lines), daemon=True).start()
    ended, reported_error = False, False
    stream_cfg = dict(cfg)
    resumed = bool(cfg.get("session"))
    cfg["native_event"] = False
    cfg["turn_submitted"] = False
    cfg["reported_errors"] = []
    while True:
        if pathlib.Path(cfg["stop_file"]).exists():
            _interrupt(child)
            emit({"type": "board.cloud-stopped", "provider": PROVIDER, "remote_cancel_confirmed": False})
            return True, False
        try:
            raw = lines.get(timeout=0.25)
        except queue.Empty:
            continue                     # a living watcher is not proof that the remote agent is making progress
        if raw is None:
            return ended, reported_error
        event = event_of(raw, stream_cfg)
        if event:
            cfg["native_event"] = True
            etype = event.get("type")
            if etype in ("board.submitting", "board.submitted", "turn.started", "turn.completed"):
                cfg["turn_submitted"] = True
            if etype == "turn.completed":
                sid = str(stream_cfg.get("session") or cfg.get("session") or "")
                if sid:
                    event = {**event, "session": sid}
                if resumed:
                    event = {**event, "cumulative": True}
            path = pathlib.Path(cfg["request_guard"]) if cfg.get("request_guard") else None
            if etype == "board.cloud":
                stream_cfg["session"] = event["session"]
                cloudturns.receipt(path, session=event["session"])
            if etype in ("board.submitting", "board.submitted"):
                if not stream_cfg.get("session") or stream_cfg["session"] != event.get("session"):
                    return False, True
                field = "turn" if etype == "board.submitted" else "client_message"
                cloudturns.receipt(path, **{field: event.get(field)})
                continue
            if event.get("is_error"):
                err_txt = str(event.get("result") or "")
                cfg["reported_errors"].append(err_txt)
                match = cloudturns.CHECK.search(err_txt)
                if match:
                    cloudturns.receipt(path, session=match[1], client_message=match[2])
            emit(event)
            if event.get("cloud_identity_mismatch"):
                return False, True
            if etype == "turn.started":
                emit({"type": "board.remote-request", "pending": True})
            if etype == "turn.completed":
                emit({"type": "board.remote-request", "pending": False})
                emit({"type": "board.finished"})
            ended = ended or etype == "turn.completed"
            reported_error = reported_error or (etype == "result" and bool(event.get("is_error")))


def _is_active_turn_refusal(text: str) -> bool:
    return bool(text) and ("remote thread already has an active turn" in text.lower())


def run(cfg: dict[str, Any]) -> int:
    if pathlib.Path(cfg["stop_file"]).exists():
        emit({"type": "board.cloud-stopped", "provider": PROVIDER, "remote_cancel_confirmed": False})
        return 0
    try:
        # Only retry the atomic reservation. Never retry a spawned cloud command.
        for attempt in range(4):
            try:
                request = cloudturns.claim(cfg)
                break
            except OSError as exc:
                if attempt == 3 or not _busy(exc):
                    raise
                emit({"type": "board.claim-wait", "attempt": attempt + 1})
                time.sleep(0.25 * (attempt + 1))
                if pathlib.Path(cfg["stop_file"]).exists():
                    emit({"type": "board.cloud-stopped", "provider": PROVIDER, "remote_cancel_confirmed": False})
                    return 0
    except FileExistsError:
        path = pathlib.Path(cfg["request_guard"])
        note = ("Cloud request already collected or retired: repeated execution of the same Board message is blocked."
                if cloudturns.seen(path, str(cfg.get("message") or "")) else cloudturns.WAIT)
        emit({"type": "result", "is_error": True, "result": "the run ended with an error: " + note})
        return 1
    env = dict(os.environ, BOARD_NATIVE_RECEIPTS="1")
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "CLAUDE_CODE_CHILD_SESSION", "CLAUDECODE"):
        env.pop(key, None)               # cloud must use the existing subscription, never a paid API fallback
    error_file = pathlib.Path(cfg["stop_file"]).parent / "cloud-stderr.log"
    error_file.parent.mkdir(parents=True, exist_ok=True)
    with error_file.open("w", encoding="utf-8") as errors:
        child = subprocess.Popen(arguments(cfg), cwd=str(cfg["cwd"]), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=errors, text=True, encoding="utf-8", errors="replace", env=env,
                                 start_new_session=os.name != "nt", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            if child.stdin is None:
                raise OSError("Codex has no input stream")
            if isinstance(child.stdin, io.TextIOWrapper):
                child.stdin.reconfigure(newline="")   # Windows must not rewrite the user's LF bytes to CRLF
            try:
                child.stdin.write(str(cfg["text"]).encode("utf-8", "replace").decode())
                child.stdin.close()
            except BrokenPipeError:
                pass
            ended, reported_error = _relay(child, cfg)
            result = child.wait(timeout=10)
        finally:
            if child.poll() is None:
                _interrupt(child)
            if child.stdout is not None:
                child.stdout.close()
    if pathlib.Path(cfg["stop_file"]).exists():
        return 0
    if result or not ended or reported_error:
        reason = error_file.read_text(encoding="utf-8", errors="replace")[-1500:].strip()
        if not ended and cfg.get("session") and not cfg.get("turn_submitted"):
            if any(_is_active_turn_refusal(txt) for txt in (reason, *cfg.get("reported_errors", ()))):
                cloudturns.receipt(request, status="refused-active")
        match = cloudturns.CHECK.search(reason)
        if match:
            cloudturns.receipt(request, session=match[1], client_message=match[2])
        if reported_error:
            return result or 1               # preserve the actual structured failure instead of replacing it with EOF
        emit({"type": "result", "is_error": True,
              "result": "the run ended with an error: " + (reason or f"Codex cloud exited {result} without completing")})
        return result or 1
    # The remote turn completed and its answer is relayed: only the local record is left. A board.db write lock
    # (Board saving) must not turn paid, finished work into a failed run; the record is retried as the claim is,
    # never the cloud command. If it still cannot be written the guard stays active and blocks any replay.
    for attempt in range(4):
        try:
            cloudturns.completed(request)
            return 0
        except OSError as exc:
            if attempt == 3 or not _busy(exc):
                raise
            emit({"type": "board.complete-wait", "attempt": attempt + 1})
            time.sleep(0.25 * (attempt + 1))
    return 0


def _busy(exc: OSError) -> bool:
    """board.db was busy or locked by another writer (board/db.py wraps SQLite's error in an OSError)."""
    cause = exc.__cause__
    return (isinstance(cause, sqlite3.OperationalError)
            and getattr(cause, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))


def main() -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    try:
        cfg = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
        return run(cfg)
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as error:
        emit({"type": "result", "is_error": True, "result": f"the run ended with an error: {error}"})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
