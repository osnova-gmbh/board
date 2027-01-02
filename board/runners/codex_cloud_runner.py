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
from board.engines import cloudreceipts
# Importing delivery loads the server store and takes a SQLite write lock before submission.
from board import cloudturns, fence, peers

PROVIDER = "codex"
# Codex Cloud keeps a turn open, sending nothing more, while its agent waits for the user's answer to a question it
# asked (request_user_input_async): `exec --json` shows only the question as the turn's final answer, and no turn end.
ANSWER_WAIT_S = float(os.environ.get("BOARD_CODEX_CLOUD_ANSWER_WAIT_S") or 90)


def emit(event: dict[str, Any]) -> None:
    print(json_line(event), flush=True)


def _supports_effort(prefix: list[str], cwd: str | None, env: dict[str, str] | None) -> bool:
    """Check the selected client's flags before it can submit a turn."""
    try:
        help_result = subprocess.run([*prefix, "--cloud", "--help"], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                     capture_output=True, encoding="utf-8", errors="replace", timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return help_result.returncode == 0 and bool(re.search(r"(?m)^[ \t]*--effort(?:[ \t=]|$)", help_result.stdout))


def arguments(cfg: dict[str, Any], *, env: dict[str, str] | None = None) -> list[str]:
    prefix = [str(cfg[PROVIDER]), *([] if cfg.get("standalone") else ["exec"])]
    args = [*prefix, "--cloud", "--json", "--skip-git-repo-check"]
    if not cfg.get("session") and cfg.get("model"):
        args += ["--model", str(cfg["model"])]
    if cfg.get("effort") and _supports_effort(prefix, cfg.get("cwd"), env):
        args += ["--effort", str(cfg["effort"])]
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
    if event.get("type") == "board.cloud":
        return None  # only thread.started can establish a native session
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


def _stop_tree(child: subprocess.Popen[str]) -> None:
    """End the provider and every descendant; on Windows through the job it was started in."""
    if not (sys.platform == "win32" and peers.terminate_job(child.pid)):
        kill_child_tree(child)


def _interrupt(child: subprocess.Popen[str]) -> None:
    if child.poll() is not None:
        return
    if sys.platform != "win32":
        try:
            os.killpg(child.pid, signal.SIGINT)
            child.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            pass
    _stop_tree(child)
    child.wait(timeout=5)


def _interaction(event: dict[str, Any], session: str, turn: str) -> str | None:
    """Only native control events are authoritative. Never search chat, commands or tool output."""
    kind = event.get("type")
    data = event
    if kind is None:
        params = event.get("params")
        if not isinstance(params, dict):
            return None
        data = params
        kind = event.get("method")
    if kind in ("thread.status.changed", "turn.updated", "thread/status/changed"):
        status = data.get("status")
        if not isinstance(status, dict) or status.get("type") != "active":
            return None
        flags = status.get("activeFlags")
        if not isinstance(flags, list) or not any(f in ("waitingOnApproval", "waitingOnUserInput") for f in flags):
            return None
    elif kind not in ("input_required", "waiting_for_user", "approval_request", "turn.paused",
                      "request_user_input", "approval_required", "confirmation_required",
                      "item/tool/requestUserInput", "item/commandExecution/requestApproval",
                      "item/fileChange/requestApproval", "item/permissions/requestApproval"):
        return None
    for obj in (event, data):
        if any(obj[key] != session for key in ("thread_id", "threadId", "session", "thread") if key in obj):
            return None
        if turn and any(obj[key] != turn for key in ("turn_id", "turnId") if key in obj):
            return None
    question = data.get("question") or data.get("prompt") or data.get("message") or data.get("reason")
    questions = data.get("questions")
    if not question and isinstance(questions, list):
        question = " ".join(q["question"] for q in questions if isinstance(q, dict) and isinstance(q.get("question"), str))
    if not isinstance(question, str):
        return ""
    return _question(question)


def _question(text: str) -> str:
    text = fence.clean(text[:2000], fence.new_marker())
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())[:500]


def _final_answer(event: dict[str, Any]) -> str | None:
    """The text of the agent's final answer in this event, else None."""
    item = event.get("item")
    if (event.get("type") != "item.completed" or not isinstance(item, dict) or item.get("type") != "agent_message"
            or item.get("phase") != "final_answer" or not isinstance(item.get("text"), str)):
        return None
    return _question(item["text"])


def _waiting(child: subprocess.Popen[str], cfg: dict[str, Any], question: str, resumed: bool) -> tuple[bool, bool]:
    # A resumed session that already waits before this run's turn went out never got this message:
    # it is refused like an active turn, not retired as delivered.
    cfg["interaction" if cfg["turn_submitted"] or not resumed else "interaction_unsent"] = question
    # No interrupt: SIGINT could cancel the remote turn the user is asked to answer.
    _stop_tree(child)
    child.wait(timeout=5)
    return False, False


def _pause(request: pathlib.Path | None, cfg: dict[str, Any], session: str, question: str) -> int:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", session):
        raise ValueError("invalid cloud thread identity")
    if request is not None:
        run_id = str(cfg["run"])
        # A board.db write lock (Board saving) is retried as the claim is; a mismatch is never retried.
        for attempt in range(4):
            try:
                released = cloudturns.release_guard(cfg["thread"], run_id, state="paused", reason="interactive-input",
                                                    expected_run=run_id,
                                                    expected_version=cloudturns.guard_version(request))
                break
            except OSError as exc:
                if attempt == 3 or not _busy(exc):
                    raise
                emit({"type": "board.pause-wait", "attempt": attempt + 1})
                time.sleep(0.25 * (attempt + 1))
        if not released:
            raise OSError("the paused cloud request no longer matches this run")
    note = f"Codex Cloud paused. Open thread {session} in an interactive client to answer or approve the request."
    if question:
        note += " Question: " + question
    emit({"type": "board.remote-request", "pending": False})
    emit({"type": "result", "subtype": "cloud_input_required", "is_error": True, "result": note})
    return 1


def _relay(child: subprocess.Popen[str], cfg: dict[str, Any]) -> tuple[bool, bool]:
    lines: queue.Queue[str | None] = queue.Queue()
    threading.Thread(target=_lines, args=(child.stdout, lines), daemon=True).start()
    ended, reported_error = False, False
    stream_cfg = dict(cfg)
    resumed = bool(cfg.get("session"))
    cfg["native_session"] = cfg.get("session") or ""
    cfg["interaction"] = None
    turn = ""
    cfg["native_event"] = False
    cfg["turn_submitted"] = False
    cfg["reported_errors"] = []
    answer: str | None = None            # the current turn's final answer, while no turn end has followed it
    heard = time.monotonic()
    while True:
        if pathlib.Path(cfg["stop_file"]).exists():
            _interrupt(child)
            emit({"type": "board.cloud-stopped", "provider": PROVIDER, "remote_cancel_confirmed": False})
            return True, False
        unanswered = answer is not None and not ended and not reported_error and bool(cfg["native_session"])
        try:
            raw = lines.get(timeout=0.25)
        except queue.Empty:
            # A living watcher is not proof that the remote agent is making progress. A final answer that no turn
            # end follows is the remote agent waiting for the user's answer.
            if unanswered and time.monotonic() - heard >= ANSWER_WAIT_S:
                return _waiting(child, cfg, answer or "", resumed)
            continue
        if raw is None:
            if unanswered:               # the stream closed after the question, the turn still open
                return _waiting(child, cfg, answer or "", resumed)
            return ended, reported_error
        heard = time.monotonic()
        event = event_of(raw, stream_cfg)
        if event:
            cfg["native_event"] = True
            etype = event.get("type")
            if etype == "turn.started":
                turn = str(event.get("turn_id") or event.get("turnId") or event.get("id") or turn)
                answer = None
            elif str(etype).startswith("item."):
                answer = _final_answer(event)
            if not ended and not reported_error and cfg["native_session"]:
                question = _interaction(event, cfg["native_session"], turn)
                if question is not None:
                    return _waiting(child, cfg, question, resumed)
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
                cfg["native_session"] = stream_cfg["session"] = event["session"]
                cloudturns.receipt(path, session=event["session"])
            if etype in ("board.submitting", "board.submitted"):
                if not stream_cfg.get("session") or stream_cfg["session"] != event.get("session"):
                    return False, True
                field = "turn" if etype == "board.submitted" else "client_message"
                if field == "turn":
                    turn = str(event.get(field) or "")
                cloudturns.receipt(path, **{field: event.get(field)})
                continue
            if event.get("is_error"):
                err_txt = str(event.get("result") or "")
                cfg["reported_errors"].append(err_txt)
                ids = cloudreceipts.check_ids(err_txt)
                if ids:
                    cloudturns.receipt(path, session=ids[0], client_message=ids[1])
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
    stop_file = pathlib.Path(cfg["stop_file"])
    if stop_file.exists():
        emit({"type": "board.cloud-stopped", "provider": PROVIDER, "remote_cancel_confirmed": False})
        return 0
    env = dict(os.environ, BOARD_NATIVE_RECEIPTS="1")
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "CLAUDE_CODE_CHILD_SESSION", "CLAUDECODE"):
        env.pop(key, None)               # cloud must use the existing subscription, never a paid API fallback
    for key in ("RUST_BACKTRACE", "RUST_LIB_BACKTRACE"):
        env.pop(key, None)               # keep the CLI's own diagnostic the last line of its error output
    args = arguments(cfg, env=env)
    if stop_file.exists():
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
                if stop_file.exists():
                    emit({"type": "board.cloud-stopped", "provider": PROVIDER, "remote_cancel_confirmed": False})
                    return 0
    except FileExistsError:
        path = pathlib.Path(cfg["request_guard"])
        note = ("Cloud request already collected or retired: repeated execution of the same Board message is blocked."
                if cloudturns.seen(path, str(cfg.get("message") or "")) else cloudreceipts.WAIT)
        emit({"type": "result", "is_error": True, "result": "the run ended with an error: " + note})
        return 1
    error_file = stop_file.parent / "cloud-stderr.log"
    error_file.parent.mkdir(parents=True, exist_ok=True)
    with error_file.open("w", encoding="utf-8") as errors:
        child = subprocess.Popen(args, cwd=str(cfg["cwd"]), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=errors, text=True, encoding="utf-8", errors="replace", env=env,
                                 start_new_session=os.name != "nt", creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0) | 0x4) if os.name == "nt" else 0)
        peers.contain(child, str(cfg.get("thread") or "cloud"))   # 0x4: CREATE_SUSPENDED; contain resumes it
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
    if stop_file.exists():
        return 0
    if result or not ended or reported_error:
        session = cfg["native_session"]
        stderr = error_file.read_text(encoding="utf-8", errors="replace")
        diagnostic = (f"Cloud thread {session} is waiting for approval or user input. "
                      "Open it in an interactive client to continue.")
        # Only the CLI's own final error line counts (warnings may come before it); never a line quoted in output.
        last = next((ln.strip() for ln in reversed(stderr.splitlines()) if ln.strip()), "")
        waiting = bool(session) and not ended and not reported_error and (
            cfg["interaction"] is not None or cfg.get("interaction_unsent") is not None
            or (result == 1 and last in (diagnostic, "Error: " + diagnostic)))
        unsent = waiting and bool(cfg.get("session")) and not cfg.get("turn_submitted")
        if waiting and not unsent:
            return _pause(request, cfg, session, cfg["interaction"] or "")
        reason = stderr[-1500:].strip()
        if not ended and cfg.get("session") and not cfg.get("turn_submitted"):
            if unsent or any(_is_active_turn_refusal(txt) for txt in (reason, *cfg.get("reported_errors", ()))):
                cloudturns.receipt(request, status="refused-active")
        if unsent:
            emit({"type": "result", "is_error": True, "result": "the run ended with an error: "
                  f"Codex Cloud thread {session} is waiting for approval or user input. Open it in an interactive "
                  "client to answer; this message was not sent and waits for that turn to end."
                  + (" Question: " + cfg["interaction_unsent"] if cfg.get("interaction_unsent") else "")})
            return 1
        ids = cloudreceipts.check_ids(reason)
        if ids:
            cloudturns.receipt(request, session=ids[0], client_message=ids[1])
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
