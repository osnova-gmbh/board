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


def _read_pushed(f: pathlib.Path) -> list[str]:
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    pushed = data.get("pushed", [])
    return [b for b in pushed if isinstance(b, str)] if isinstance(pushed, list) else []


def _write(f: pathlib.Path, names: list[str], *, pushed: list[str] | None = None) -> None:
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    try:
        previous = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = {}
    base = dict(previous) if isinstance(previous, dict) else {}
    base["branches"] = names[-MAX:]
    if pushed is not None:
        base["pushed"] = pushed[-MAX:]
    elif "pushed" not in base:
        base["pushed"] = []
    tmp.write_text(json.dumps(base, indent=0), encoding="utf-8")
    tmp.replace(f)


def has_record(tid: str) -> bool:
    """True when the thread has a persisted own-branches record on disk."""
    f = _file(tid)
    return bool(f is not None and f.exists())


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


def _completed_pushes(ev: Any, pending: dict[str, str]) -> list[str]:
    """Extract shell commands that completed successfully in `ev` (Claude `tool_result` or Codex `item.completed`)."""
    if not isinstance(ev, dict):
        return []
    for e in events.read(ev):
        if e.kind == "tool_start" and e.is_command and e.id and e.command:
            pending[e.id] = e.command
    succeeded: list[str] = []
    ty = ev.get("type")
    if ty == "user":
        content = (ev.get("message") or {}).get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            tid_key = str(block.get("tool_use_id") or "")
            cmd = pending.pop(tid_key, "") if tid_key else ""
            if cmd and block.get("is_error") is False:
                succeeded.append(cmd)
    elif ty == "item.completed" and isinstance(ev.get("item"), dict):
        it = ev["item"]
        if it.get("type") == "command_execution":
            iid = str(it.get("id") or it.get("command") or "")
            cmd = (pending.pop(iid, "") if iid else "") or (it.get("command") if isinstance(it.get("command"), str) else "")
            ec = it.get("exit_code") if "exit_code" in it else it.get("exitCode")
            st = str(it.get("status") or "").lower()
            ok = type(ec) is int and ec == 0 and st in ("", "completed")
            if cmd and ok:
                succeeded.append(cmd)
    # A shell exit status cannot prove each push in a compound command succeeded.
    return [cmd for cmd in succeeded if len(policy.pieces(cmd)) == 1]


class PushTracker:
    """Correlates shell command starts with successful completions in a run log to record confirmed pushes."""

    def __init__(self, tid: str) -> None:
        self.tid = tid
        self.pending: dict[str, str] = {}

    def see(self, ev: Any, *, record: bool = True) -> list[str]:
        cmds = _completed_pushes(ev, self.pending)
        if not record:
            return []
        recorded: list[str] = []
        for cmd in cmds:
            names = policy.branches_pushed(cmd)
            if names:
                record_pushed(self.tid, cmd)
                recorded.extend(names)
        return recorded


def _from_logs(tid: str) -> tuple[list[str], list[str]]:
    names: list[str] = []
    pushed: list[str] = []
    for log in sorted(config.LOGS.glob(f"{tid}-*.jsonl"), key=lambda p: p.stat().st_mtime):
        pending: dict[str, str] = {}
        try:
            lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            for cmd in commands_in_event(ev):
                for b in policy.branches_made(cmd):
                    if b in names:
                        names.remove(b)
                    names.append(b)
            for cmd in _completed_pushes(ev, pending):
                for b in policy.branches_pushed(cmd):
                    if b in pushed:
                        pushed.remove(b)
                    pushed.append(b)
    return names, pushed


def of(tid: str) -> frozenset[str]:
    """The branches the thread created or pushed in its own runs."""
    f = _file(tid)
    if f is None:
        return frozenset()
    with _lock:
        if not f.exists():
            names, pushed = _from_logs(tid)
            try:
                _write(f, names, pushed=pushed)
            except OSError:
                return frozenset(names)
        return frozenset(_read(f))


def pushed_of(tid: str) -> frozenset[str]:
    """The branches the thread successfully pushed (or verified via a cloud PR)."""
    f = _file(tid)
    if f is None:
        return frozenset()
    of(tid)
    with _lock:
        return frozenset(_read_pushed(f)) if f.exists() else frozenset()


def newest(tid: str, n: int = 3) -> list[str]:
    """The thread's last n branches, the newest first (the record keeps them in the order they were made)."""
    f = _file(tid)
    if f is None:
        return []
    of(tid)                                          # a thread with no record yet gets one from its logs
    with _lock:
        names = _read(f) if f.exists() else []
    return [b for b in reversed(names)][:max(0, n)]


def pushed_newest(tid: str, n: int = 3) -> list[str]:
    """The thread's last n successfully pushed (or verified PR) branches, newest first."""
    f = _file(tid)
    if f is None:
        return []
    of(tid)
    with _lock:
        pushed = _read_pushed(f) if f.exists() else []
    return [b for b in reversed(pushed)][:max(0, n)]


def record(tid: str, command: str) -> None:
    """Note the branches one command of the thread's agent creates or attempts to push (for ownership). Never raises."""
    try:
        names = list(dict.fromkeys(policy.branches_made(command)))
        f = _file(tid)
        if not names or f is None:
            return
        have = of(tid)
        with _lock:
            now = _read(f) if f.exists() else sorted(have)
            updated = [b for b in now if b not in names] + names
            if updated != now or not f.exists():
                _write(f, updated)
    except Exception as error:
        logging.getLogger(__name__).warning("record failed (%s)", type(error).__name__)


def record_pushed(tid: str, command: str) -> None:
    """Note branches from a confirmed successful `git push` command. Never raises."""
    try:
        pushed_names = list(dict.fromkeys(policy.branches_pushed(command)))
        f = _file(tid)
        if not pushed_names or f is None:
            return
        have = of(tid)
        made_names = list(dict.fromkeys(policy.branches_made(command)))
        with _lock:
            now = _read(f) if f.exists() else sorted(have)
            updated_branches = [b for b in now if b not in made_names] + made_names if made_names else now
            cur_pushed = _read_pushed(f) if f.exists() else []
            updated_pushed = [b for b in cur_pushed if b not in pushed_names] + pushed_names
            if updated_branches != now or updated_pushed != cur_pushed or not f.exists():
                _write(f, updated_branches, pushed=updated_pushed)
    except Exception as error:
        logging.getLogger(__name__).warning("record_pushed failed (%s)", type(error).__name__)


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
        pushed = [b for b in _read_pushed(f) if b != branch] + [branch]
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
        tmp.write_text(json.dumps({"branches": names[-MAX:], "pushed": pushed[-MAX:], "attributions": evidence[-MAX:]}, indent=2), encoding="utf-8")
        tmp.replace(f)
    if new_evidence:
        store.log_decision({"thread": tid, "decision": "cloud-branch-attributed", "source": "rule", **basis})
    return True


def claimed_elsewhere(tid: str, branch: str) -> bool:
    """Existing claims also protect branches already cached by this thread."""
    with _lock:
        return any(branch in _read(f) for f in _folder().glob("*.json") if f != _file(tid))
