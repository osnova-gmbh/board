"""The branches each thread created or pushed in its own runs, so that deleting or force-pushing one of them after
its pull request is merged counts as the thread's own clean-up, not as rewriting someone else's history.

A thread's branches are read from the commands its agent ran (git checkout -b, switch -c, branch <b>, push origin
<b>: policy.branches_made) and kept in data/own-branches/<thread>.json. A thread with no such file yet (a board that
ran before this record existed) gets one from its run logs the first time it is asked. main, master, staging,
release and production names are never anyone's own: the policy decides that from the name (policy._git_push)."""
import logging
import json
import pathlib
import re
import threading
from datetime import datetime
from collections.abc import Iterable
from typing import Any
from . import config, policy
from .engines import events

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
    if isinstance(data, dict):
        data = data.get("branches", [])
    return [b for b in data if isinstance(b, str)] if isinstance(data, list) else []


def _write(f: pathlib.Path, names: list[str]) -> None:
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    try:
        previous = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = {}
    data = dict(previous, branches=names[-MAX:]) if isinstance(previous, dict) else names[-MAX:]
    tmp.write_text(json.dumps(data, indent=0), encoding="utf-8")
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
    return [e.command for e in events.read(ev) if e.kind == "tool_start" and e.is_command and e.command]


def _from_logs(tid: str) -> list[str]:
    names: list[str] = []
    for log in sorted(config.LOGS.glob(f"{tid}-*.jsonl"), key=lambda p: p.stat().st_mtime):
        for cmd in commands_in_log(log):
            for b in policy.branches_made(cmd):
                if b in names:
                    names.remove(b)
                names.append(b)
    return names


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


def newest(tid: str, n: int = 3) -> list[str]:
    """The thread's last n branches, the newest first (the record keeps them in the order they were made)."""
    f = _file(tid)
    if f is None:
        return []
    of(tid)                                          # a thread with no record yet gets one from its logs
    with _lock:
        names = _read(f) if f.exists() else []
    return [b for b in reversed(names)][:max(0, n)]


def record(tid: str, command: str) -> None:
    """Note the branches one command of the thread's agent creates or pushes. Never raises."""
    try:
        names = list(dict.fromkeys(policy.branches_made(command)))
        f = _file(tid)
        if not names or f is None:
            return
        have = of(tid)
        with _lock:
            now = _read(f) if f.exists() else sorted(have)
            updated = [b for b in now if b not in names] + names
            if updated != now:
                _write(f, updated)
    except Exception as error:
        logging.getLogger(__name__).warning("record failed (%s)", type(error).__name__)


def verify_cloud(tid: str, thread: dict, repo: str, pr: int, info: dict, login: str) -> bool:
    """Attribute a same-repository PR using GitHub facts, never the agent's claimed author/date.

    GitHub exposes no branch creation time. Require *all* PR commits to postdate the
    thread instead; old branches with old commits therefore fail closed.
    """
    from . import cloud, store
    branch = str(info.get("headRefName") or "")
    if (not thread.get("cloud") or cloud.provider(thread) not in ("codex", "antigravity")
            or info.get("isCrossRepository") is not False
            or re.match(r"^(?:main|master|staging|production|prod|release.*)$", branch, re.I)
            or not branch):
        return False
    try:
        created = datetime.fromisoformat(str(thread["created"]).replace("Z", "+00:00"))
        dates = [info["createdAt"], *[c["committedDate"] for c in info["commits"]]]
        if len(dates) < 2 or any(datetime.fromisoformat(d.replace("Z", "+00:00")) <= created for d in dates):
            return False
    except (KeyError, TypeError, ValueError):
        return False
    slug = re.search(r"(?:^|/)" + re.escape(tid) + r"(?:$|[-_/])", branch, re.I)
    author = str((info.get("author") or {}).get("login") or "")
    if not slug and not (login and author.casefold() == login.casefold()):
        return False
    f = _file(tid)
    if f is None:
        return False
    basis = {"repo": repo, "pr": pr, "branch": branch, "head": info.get("headRefOid"),
             "basis": "thread-slug" if slug else "authenticated-author", "author": author,
             "thread_created": thread["created"], "pr_created": info["createdAt"], "commit_dates": dates[1:]}
    with _lock:
        if any(branch in _read(other) for other in _folder().glob("*.json") if other != f):
            return False
        names = [b for b in _read(f) if b != branch] + [branch]
        f.parent.mkdir(parents=True, exist_ok=True)
        try:
            old = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old = {}
        evidence = old.get("attributions", []) if isinstance(old, dict) else []
        new_evidence = basis not in evidence
        if new_evidence:
            evidence.append(basis)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps({"branches": names[-MAX:], "attributions": evidence[-MAX:]}, indent=2), encoding="utf-8")
        tmp.replace(f)
    if new_evidence:
        store.log_decision({"thread": tid, "decision": "cloud-branch-attributed", "source": "rule", **basis})
    return True


def claimed_elsewhere(tid: str, branch: str) -> bool:
    """Existing claims also protect branches already cached by this thread."""
    with _lock:
        return any(branch in _read(f) for f in _folder().glob("*.json") if f != _file(tid))
