"""Put a head on a headless run: find an agent session that ran (or still runs) without a window, follow it as Board
timeline events, and say how to continue it, in the board or in the engine's own desktop app (docs/headless-supervisor-ui.md).

Three questions, one function each:
  resume_target(engine, session_id, cwd)    how a person continues this session elsewhere: the desktop link, the CLI
                                             command, whether that works while the headless process still runs
  tail_session_events(path, start)          the new complete lines of a transcript or a Board run log, as timeline events
  attach_descriptor(engine, session_id, ...) everything the page needs to attach: what to follow, whether it is live,
                                             and how a follow-up message gets in (steer it, resume it, or wait)

Where each engine keeps a session (checked against the installed CLIs and desktop apps, see the doc for the evidence):
  claude       <home>/.claude/projects/<cwd with every non-alphanumeric character as "->/<id>.jsonl; a running CLI
               registers itself in <home>/.claude/sessions/<pid>.json (sessionId, pid, status)
  codex        <home>/.codex/sessions/YYYY/MM/DD/rollout-<time>-<id>.jsonl (archived_sessions/ once archived); one
               writer per thread, held as an OS lock on <home>/.codex/thread-writer-locks/<id>.lock
  pi           <home>/.pi/agent/sessions/--<cwd slug>--/<time>_<id>.jsonl; no writer lock
  antigravity  <home>/.gemini/antigravity/conversations/<id>.db (SQLite, not a transcript): Board follows the run's
               own log instead (the steer runner writes agy's events in the codex exec shape)

Pure: no board imports outside board/engines/, no state, no network. Paths come in as arguments or from Path.home().
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import sys
import uuid
from collections.abc import Callable
from typing import Any

from .engines import events
from .engines.caps import AGY, ANTIGRAVITY, CLAUDE, CODEX, FIXTURE, PI

ENGINES = (ANTIGRAVITY, CLAUDE, CODEX, FIXTURE, PI)
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
FIXTURE_ID_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_-]{5,63}$")   # the fixture engine's ids: <thread>-<hex>
PI_ID_RE = re.compile(r"^[0-9a-fA-F-]{6,36}$")        # pi --session takes a full or partial id
READ_LIMIT = 4 * 1024 * 1024                           # bytes read per call: a long transcript is followed in steps

# How each desktop app treats a session whose headless writer is still running (the doc says where this comes from).
LIVE = {
    CLAUDE: "after_exit",       # Claude Desktop imports even a session a headless `claude -p` still writes: stop it first
    CODEX: "queue",             # one writer per thread; `codex queue` stores a message the thread answers at its next turn
    ANTIGRAVITY: "after_exit",  # the desktop app has no conversation link; `agy --conversation` once the turn ended
    FIXTURE: "after_exit",      # the zero-cost benchmark engine: one local process writes its session
    PI: "after_exit",           # no lock: a second writer would branch the same file, so wait for the run to end
}


def check_session_id(engine: str, session_id: str) -> str:
    """The id, stripped, when it is a real id for this engine; ValueError otherwise (it goes into a URL and an argv)."""
    if engine not in ENGINES:
        raise ValueError(f"unknown engine: {engine!r}")
    sid = (session_id or "").strip()
    ok = (PI_ID_RE if engine == PI else FIXTURE_ID_RE if engine == FIXTURE else UUID_RE).match(sid)
    if not ok:
        raise ValueError(f"not a {engine} session id: {session_id!r}")
    return sid.lower() if engine not in (PI, FIXTURE) else sid


def claude_project_slug(cwd: str) -> str:
    """Claude Code's folder name for a working folder: every character that is not a letter or digit becomes "-"."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(cwd))


def pi_session_slug(cwd: str) -> str:
    """Pi's folder name for a working folder: "--" + the path with separators and ":" as "-" + "--"."""
    s = re.sub(r"[\\/:]", "-", str(cwd)).strip("-")
    return f"--{s}--"


def resume_target(engine: str, session_id: str, cwd: str = "") -> dict[str, Any]:
    """How a person continues this session outside Board. Keys:
    desktop_uri     the link that opens it in the engine's desktop app ("" when the app has none)
    cli             the argv that resumes it in a terminal (run it in cli_cwd)
    fork_cli        the argv that continues a copy, leaving the headless session alone ([] when the CLI has none)
    live            what happens while the headless process still runs: "after_exit" (stop it or let it end first),
                    "queue" (a message can be stored now; the session answers it at its next turn, not mid-turn)
    queue_cli       the argv that stores a message for the session's next turn (live == "queue"), "{message}" as placeholder
    pitfalls        what goes wrong in practice"""
    sid = check_session_id(engine, session_id)
    out: dict[str, Any] = {"engine": engine, "session_id": sid, "cli_cwd": cwd or "", "live": LIVE[engine],
                           "desktop_uri": "", "desktop_app": "", "fork_cli": [], "queue_cli": [], "pitfalls": []}
    if engine == CLAUDE:
        out.update(desktop_app="Claude Desktop (Code tab)", desktop_uri=f"claude://resume?session={sid}",
                   cli=[CLAUDE, "--resume", sid], fork_cli=[CLAUDE, "--resume", sid, "--fork-session"],
                   pitfalls=[
                       "the desktop app refuses only sessions in the CLI's registry of running sessions; a headless "
                       "`claude -p` run is not in it, so the app imports the session even mid-turn and two processes then "
                       "write it: stop or finish the headless run before opening the link",
                       "the desktop app must be signed in to the same account and organisation as the CLI; another "
                       "one asks before it takes the session over",
                       "the session belongs to its working folder: resume it from cli_cwd, or the CLI will not find it",
                       "a run started with --no-session-persistence was never saved and cannot be resumed"])
    elif engine == CODEX:
        out.update(desktop_app="Codex Desktop", desktop_uri=f"codex://threads/{sid}",
                   cli=[CODEX, "resume", sid], fork_cli=[CODEX, "fork", sid],
                   queue_cli=[CODEX, "queue", "--thread", sid, "--message", "{message}"],
                   pitfalls=[
                       "one process writes a thread at a time (an OS lock on its writer-lock file); a second writer "
                       "fails with 'failed to acquire thread writer lock' while the headless run is still going",
                       "a lock file that exists is not a held lock: stale ones stay behind and are cleaned up later",
                       "the desktop app and the CLI share the same home folder and sign-in; a CLI signed in with an "
                       "API key and a desktop app signed in with an account see different thread lists"])
    elif engine == ANTIGRAVITY:
        out.update(desktop_app="", cli=[AGY, "--conversation", sid],
                   pitfalls=[
                       "the desktop app has no link that opens a conversation (its only app link starts a new prompt)",
                       "the conversation is a SQLite file, not a transcript: follow the Board run log instead",
                       "`agy conversations list` shows its status (idle or running); resume it once it is idle",
                       "`agy --hub` serves agy's own web interface on a local port and is the nearest thing to a "
                       "desktop window for a CLI conversation"])
    elif engine == FIXTURE:
        out.update(desktop_app="", cli=[FIXTURE, "--session", sid],
                   pitfalls=["the fixture engine has no desktop app and no saved transcript: follow the Board run log"])
    else:
        out.update(desktop_app="", cli=[PI, "--session", sid], fork_cli=[PI, "--fork", sid],
                   pitfalls=[
                       "pi has no desktop app: a terminal or the Board page is the window",
                       "nothing stops a second pi from writing the same session file while the first still runs; the "
                       "two would branch the conversation, so resume only after the headless run ended",
                       "--session looks the id up under the current folder's sessions: run it in cli_cwd"])
    return out


# ---------------------------------------------------------------------------------------------------------------------
# finding the transcript and whether its writer still runs

def _home(home: str | os.PathLike | None) -> pathlib.Path:
    return pathlib.Path(home) if home else pathlib.Path.home()


def session_file(engine: str, session_id: str, cwd: str = "", home: str | os.PathLike | None = None) -> pathlib.Path | None:
    """The engine's own transcript of this session (JSONL), or None (not found, or antigravity: no transcript)."""
    sid = check_session_id(engine, session_id)
    h = _home(home)
    if engine == CLAUDE:
        root = h / ".claude" / "projects"
        if cwd:
            f = root / claude_project_slug(cwd) / f"{sid}.jsonl"
            if f.is_file():
                return f
        return next(iter(sorted(root.glob(f"*/{sid}.jsonl"))), None)
    if engine == CODEX:
        for sub in ("sessions", "archived_sessions"):
            found = sorted((h / ".codex" / sub).glob(f"**/rollout-*-{sid}.jsonl"))
            if found:
                return found[-1]
        return None
    if engine == PI:
        root = h / ".pi" / "agent" / "sessions"
        dirs = [root / pi_session_slug(cwd)] if cwd else []
        for d in [*dirs, *sorted(p for p in root.glob("*") if p.is_dir())]:
            found = sorted(d.glob(f"*_{sid}*.jsonl"))
            if found:
                return found[-1]
        return None
    return None


def pid_alive(pid: int) -> bool:
    """Is a process with this id running? Never signals it (on Windows os.kill would end it)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        k32 = ctypes.windll.kernel32                                      # type: ignore[attr-defined]
        h = k32.OpenProcess(0x1000, False, pid)                           # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259   # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def claude_writer(session_id: str, home: str | os.PathLike | None = None,
                  alive: Callable[[int], bool] = pid_alive) -> dict[str, Any] | None:
    """The running Claude CLI that writes this session, from the CLI's registry (<home>/.claude/sessions/<pid>.json),
    or None. The desktop app checks the same registry before it imports a session."""
    sid = check_session_id(CLAUDE, session_id)
    for f in sorted((_home(home) / ".claude" / "sessions").glob("*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(d, dict) and str(d.get("sessionId") or "").lower() == sid and alive(d.get("pid") or 0):
            return {"pid": d.get("pid"), "status": d.get("status") or "", "cwd": d.get("cwd") or "", "kind": d.get("kind") or ""}
    return None


# ---------------------------------------------------------------------------------------------------------------------
# lines -> timeline events

def _ev(kind: str, text: str = "", **data: Any) -> dict[str, Any]:
    return {"kind": kind, "text": text, **data}


def _text_parts(content: Any, kinds: tuple[str, ...]) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(str(c.get("text") or "") for c in content or [] if isinstance(c, dict) and c.get("type") in kinds).strip()


def _from_board_shape(d: dict[str, Any]) -> list[dict[str, Any]]:
    """Claude stream-json / Claude transcript / codex exec json / a steer runner's own lines (Board's run logs)."""
    out: list[dict[str, Any]] = []
    ty = d.get("type")
    if ty == "user" and not d.get("parent_tool_use_id") and not d.get("isSidechain"):
        said = _text_parts((d.get("message") or {}).get("content"), ("text",))
        if said and not d.get("isMeta"):
            out.append(_ev("user", said))
    if ty == "board.steered":
        out.append(_ev("steered", "", id=str(d.get("id") or ""), ok=bool(d.get("ok")), error=str(d.get("error") or "")))
    if ty == "board.session":
        out.append(_ev("session", "", session=str(d.get("id") or ""), engine=str(d.get("engine") or "")))
    for e in events.read(d):
        if e.kind == "say":
            out.append(_ev("say", e.text, final=bool(e.data.get("final")), main=bool(e.data.get("main", True))))
        elif e.kind == "work":
            if e.text:
                out.append(_ev("work", e.text, main=bool(e.data.get("main", True))))
        elif e.kind == "think":
            out.append(_ev("think", "· thinking…"))
        elif e.kind == "tool_end":
            out.append(_ev("tool_end", "", id=e.id))
        elif e.kind == "turn_end":
            out.append(_ev("turn_end", str(e.data.get("final") or ""), session=e.data.get("session") or "",
                           is_error=bool(e.data.get("is_error"))))
    return out


def _from_codex_rollout(d: dict[str, Any]) -> list[dict[str, Any]]:
    """A line of Codex's own rollout file (<home>/.codex/sessions/...)."""
    raw = d.get("payload")
    p: dict[str, Any] = raw if isinstance(raw, dict) else {}
    ty, pt = d.get("type"), p.get("type")
    if ty == "session_meta":
        return [_ev("session", "", session=str(p.get("id") or p.get("session_id") or ""), engine=CODEX, cwd=str(p.get("cwd") or ""))]
    if ty == "response_item":
        if pt == "message" and p.get("role") == "assistant":
            said = _text_parts(p.get("content"), ("output_text", "text"))
            return [_ev("say", said, final=p.get("phase") != "commentary", main=True)] if said else []
        if pt == "message" and p.get("role") == "user":
            said = _text_parts(p.get("content"), ("input_text", "text"))
            return [_ev("user", said)] if said and not said.lstrip().startswith("<") else []
        if pt in ("function_call", "custom_tool_call", "local_shell_call"):
            return [_ev("work", "· " + " ".join(f"using {p.get('name') or 'a tool'}".split())[:120], id=str(p.get("call_id") or ""), main=True)]
        if pt in ("function_call_output", "custom_tool_call_output", "local_shell_call_output"):
            return [_ev("tool_end", "", id=str(p.get("call_id") or ""))]
        if pt == "reasoning":
            return [_ev("think", "· thinking…")]
    if ty == "event_msg" and pt == "task_complete":
        return [_ev("turn_end", str(p.get("last_agent_message") or ""), session="", is_error=False)]
    return []


def _from_pi_session(d: dict[str, Any]) -> list[dict[str, Any]]:
    """A line of a pi session file (<home>/.pi/agent/sessions/...)."""
    if d.get("type") == "session":
        return [_ev("session", "", session=str(d.get("id") or ""), engine=PI, cwd=str(d.get("cwd") or ""))]
    m = d.get("message") if d.get("type") == "message" and isinstance(d.get("message"), dict) else None
    if not m:
        return []
    role, content = m.get("role"), m.get("content")
    if role == "user":
        said = _text_parts(content, ("text",))
        return [_ev("user", said)] if said else []
    if role == "toolResult":
        return [_ev("tool_end", "", id=str(m.get("toolCallId") or ""))]
    if role != "assistant":
        return []
    out = []
    for c in content if isinstance(content, list) else []:
        if not isinstance(c, dict):
            continue
        if c.get("type") == "text" and c.get("text"):
            out.append(_ev("say", str(c["text"]), final=False, main=True))
        elif c.get("type") == "thinking":
            out.append(_ev("think", "· thinking…"))
        elif c.get("type") == "toolCall":
            out.append(_ev("work", f"· using {c.get('name') or 'a tool'}", id=str(c.get("id") or ""), main=True))
    if m.get("stopReason") in ("stop", "end_turn") and out and out[-1]["kind"] == "say":
        out[-1]["final"] = True
    return out


def line_shape(d: Any) -> str:
    """Which reader a parsed line needs: "codex_rollout", "pi_session" or "board" (Board run logs, Claude transcripts)."""
    if not isinstance(d, dict):
        return ""
    if "payload" in d and d.get("type") in ("session_meta", "response_item", "event_msg", "turn_context", "compacted",
                                             "world_state", "token_usage_record"):
        return "codex_rollout"
    if d.get("type") in ("session", "model_change", "thinking_level_change") or (d.get("type") == "message" and "parentId" in d):
        return "pi_session"
    return "board"


READERS = {"codex_rollout": _from_codex_rollout, "pi_session": _from_pi_session, "board": _from_board_shape}


def line_events(line: str | bytes) -> list[dict[str, Any]]:
    """The timeline events of one JSONL line of any supported shape ([] for a line that says nothing to a person)."""
    try:
        d = json.loads(line)
    except (TypeError, ValueError):
        return []
    shape = line_shape(d)
    return READERS[shape](d) if shape else []


def tail_session_events(path: str | os.PathLike, start: int = 0, limit: int = READ_LIMIT) -> tuple[list[dict[str, Any]], int]:
    """The events of the complete lines after byte `start`, and the byte offset to go on from. A line still being
    written (no newline yet) is left for the next call; a file that shrank (rewritten, compacted) starts again at 0."""
    p = pathlib.Path(path)
    try:
        size = p.stat().st_size
    except OSError:
        return [], start
    if start > size:
        start = 0
    with p.open("rb") as fh:
        fh.seek(start)
        data = fh.read(max(0, min(limit, size - start)))
    end = data.rfind(b"\n")
    if end < 0:
        return [], start
    out: list[dict[str, Any]] = []
    for raw in data[:end + 1].splitlines():
        if raw.strip():
            out.extend(line_events(raw.decode("utf-8", errors="replace")))
    return out, start + end + 1


# ---------------------------------------------------------------------------------------------------------------------
# what the page needs to attach

def runner_folder(run_log: str | os.PathLike | None, runs_dir: str | os.PathLike | None) -> pathlib.Path | None:
    """The steer runner's folder of a Board run (<data>/runs/<thread>-<run id>/) from its log (<data>/logs/<same>.jsonl)."""
    if not run_log or not runs_dir:
        return None
    d = pathlib.Path(runs_dir) / pathlib.Path(run_log).stem
    return d if d.is_dir() else None


def attach_descriptor(engine: str, session_id: str, cwd: str = "", *, thread: dict[str, Any] | None = None,
                      runs_dir: str | os.PathLike | None = None, home: str | os.PathLike | None = None,
                      alive: Callable[[int], bool] = pid_alive) -> dict[str, Any]:
    """Everything the page needs to attach to one session:
    follow    the file to tail: the Board run log while a Board run of it is on, else the engine's own transcript
    shape     "board" for a Board run log, else the engine's transcript format
    live      a process still writes it
    send      how a follow-up gets in: "steer" (drop {"id","text"} into steer_dir: the running runner takes it at the
              next tool boundary), "queue" (codex queue: answered at the thread's next turn), "resume" (nothing runs: start the
              next turn on this session id), "wait" (a process outside Board writes it and takes no input)
    resume    resume_target(...): the desktop link and CLI commands"""
    sid = check_session_id(engine, session_id)
    t = thread or {}
    out: dict[str, Any] = {"engine": engine, "session_id": sid, "cwd": cwd, "follow": "", "shape": "", "live": False,
                           "send": "resume", "steer_dir": "", "stop_file": "", "pid": None,
                           "resume": resume_target(engine, sid, cwd)}
    log, pid = t.get("log"), t.get("pid")
    board_live = bool(log and pid and alive(pid) and pathlib.Path(str(log)).is_file())
    if board_live:
        out.update(follow=str(log), shape="board", live=True, pid=pid, send="wait")
        rdir = runner_folder(log, runs_dir)
        steer_dir = t.get("steerDir") or (str(rdir / "steer") if rdir and (rdir / "steer").is_dir() else "")
        if steer_dir and t.get("runner") is not False and pathlib.Path(steer_dir).is_dir():
            out.update(send="steer", steer_dir=str(steer_dir), stop_file=str(t.get("stopFile") or (rdir / "stop" if rdir else "")))
        return out
    f = session_file(engine, sid, cwd, home)
    if f is not None:
        out.update(follow=str(f), shape={CODEX: "codex_rollout", PI: "pi_session"}.get(engine, "board"))
    elif log and pathlib.Path(str(log)).is_file():
        out.update(follow=str(log), shape="board")          # antigravity, or a transcript that is gone: the last run log
    if engine == CLAUDE:
        w = claude_writer(sid, home, alive)
        if w:
            out.update(live=True, pid=w["pid"], send="wait")
    elif engine == CODEX and pid and alive(pid):
        out.update(live=True, pid=pid, send="queue")
    return out


def hand_to_runner(steer_dir: str | os.PathLike, text: str, mid: str = "") -> str:
    """Hand a follow-up to a running steer runner (the protocol of board/steer.py: <steer_dir>/<id>.json with
    {"id", "text"}). Written under another name first and renamed, so the runner never reads half a file. Returns the
    id; the runner answers with a "board.steered" line in the run log (tail_session_events reports it as "steered")."""
    d = pathlib.Path(steer_dir)
    if not d.is_dir():
        raise FileNotFoundError(f"no steer folder: {d}")
    mid = mid or "attach-" + uuid.uuid4().hex[:12]
    if not re.match(r"^[0-9A-Za-z_-]{1,64}$", mid):
        raise ValueError(f"bad message id: {mid!r}")
    tmp = d / f".{mid}.part"
    tmp.write_text(json.dumps({"id": mid, "text": str(text)}), encoding="utf-8")
    os.replace(tmp, d / f"{mid}.json")
    return mid
