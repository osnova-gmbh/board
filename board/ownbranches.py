"""The branches each thread created or pushed in its own runs, so that deleting or force-pushing one of them after
its pull request is merged counts as the thread's own clean-up, not as rewriting someone else's history.

A thread's branches are read from the commands its agent ran (git checkout -b, switch -c, branch <b>, push origin
<b>: policy.branches_made) and kept in data/own-branches/<thread>.json. A thread with no such file yet (a board that
ran before this record existed) gets one from its run logs the first time it is asked. main, master, staging,
release and production names are never anyone's own: the policy decides that from the name (policy._git_push)."""
import json
import pathlib
import re
import threading
from collections.abc import Iterable
from typing import Any
from . import config, policy

_lock = threading.Lock()
SAFE_ID = re.compile(r"[\w.-]{1,80}")
MAX = 500                              # branches kept per thread (the newest)


def _folder() -> pathlib.Path:
    return config.DATA / "own-branches"


def _file(tid: str) -> pathlib.Path | None:
    return _folder() / f"{tid}.json" if SAFE_ID.fullmatch(tid or "") and not tid.startswith(".") else None


def _read(f: pathlib.Path) -> list[str]:
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [b for b in data if isinstance(b, str)] if isinstance(data, list) else []


def _write(f: pathlib.Path, names: list[str]) -> None:
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(names[-MAX:], indent=0), encoding="utf-8")
    tmp.replace(f)


def commands_in_log(path: pathlib.Path) -> Iterable[str]:
    """The shell commands an agent ran, as its run log (stream JSON, Claude or Codex) records them."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    for line in lines:
        if '"command"' not in line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        yield from commands_in_event(ev)


def commands_in_event(ev: Any) -> list[str]:
    """The shell commands one event of a run log starts: a Bash or PowerShell tool call, or a Codex command."""
    out: list[str] = []
    if not isinstance(ev, dict):
        return out
    if ev.get("type") == "assistant":
        msg = ev.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        for c in content if isinstance(content, list) else []:
            if isinstance(c, dict) and c.get("type") == "tool_use" and c.get("name") in ("Bash", "PowerShell"):
                args = c.get("input")
                cmd = args.get("command") if isinstance(args, dict) else None
                if isinstance(cmd, str):
                    out.append(cmd)
    elif ev.get("type") == "item.started" and isinstance(ev.get("item"), dict):
        it = ev["item"]
        if it.get("type") == "command_execution" and isinstance(it.get("command"), str):
            out.append(it["command"])
    return out


def _from_logs(tid: str) -> list[str]:
    names: list[str] = []
    for log in sorted(config.LOGS.glob(f"{tid}-*.jsonl"), key=lambda p: p.stat().st_mtime):
        for cmd in commands_in_log(log):
            for b in policy.branches_made(cmd):
                if b not in names:
                    names.append(b)
    return names[-MAX:]


def of(tid: str) -> frozenset[str]:
    """The branches the thread created or pushed in its own runs."""
    f = _file(tid)
    if f is None:
        return frozenset()
    with _lock:
        if not f.exists():
            try:
                _write(f, _from_logs(tid))
            except OSError:
                return frozenset(_from_logs(tid))
        return frozenset(_read(f))


def record(tid: str, command: str) -> None:
    """Note the branches one command of the thread's agent creates or pushes. Never raises."""
    try:
        names = policy.branches_made(command)
        f = _file(tid)
        if not names or f is None:
            return
        have = of(tid)
        with _lock:
            now = _read(f) if f.exists() else sorted(have)
            new = [b for b in names if b not in now]
            if new:
                _write(f, now + new)
    except Exception:
        pass
