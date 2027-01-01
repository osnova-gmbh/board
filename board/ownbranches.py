"""The branches each thread created or pushed in its own runs, so that deleting or force-pushing one of them after
its pull request is merged counts as the thread's own clean-up, not as rewriting someone else's history.

A thread's branches are read from the commands its agent ran (git checkout -b, switch -c, branch <b>, push origin
<b>: policy.branches_made) and kept in data/own-branches/<thread>.json. A thread with no such file yet (a board that
ran before this record existed) gets one from its run logs the first time it is asked. main, master, staging,
release and production names are never anyone's own: the policy decides that from the name (policy._git_push)."""
import datetime
import logging
import json
import pathlib
import re
import secrets
import threading
from collections.abc import Iterable
from typing import Any
from . import policy
from .core import config
from .engines import events
from .engines.caps import ANTIGRAVITY, CODEX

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


def _write(f: pathlib.Path, names: list[str], *, pushed: list[str] | None = None,
           attributions: list | None = None) -> None:
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    try:
        previous = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = {}
    base = dict(previous) if isinstance(previous, dict) else {}
    base["branches"] = names[-MAX:]
    if attributions is not None:
        base["attributions"] = attributions[-MAX:]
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


def _pushes_in_repo(command: str, cwd: str, repo: str) -> list[str]:
    """Only a single direct Git command in the recorded repository can supply a receipt."""
    if len(policy.pieces(command)) != 1 or re.search(r"[;&|<>`$\n\r]", command):
        return []
    words = policy._words(command)
    if not words or words[0].lower() not in ("git", "git.exe"):
        return []
    index = 1
    while index < len(words) and words[index] != "push":
        option = words[index]
        if option == "-C" and index + 1 < len(words):
            cwd = str(pathlib.Path(cwd) / words[index + 1])
            index += 2
        elif option == "-c" and index + 1 < len(words) and words[index + 1] in config.GIT_SAFE:
            index += 2
        elif option in ("--no-pager", "--no-optional-locks"):
            index += 1
        else:
            return []
    origins = policy.repo_remote_map(cwd).get("origin", [])
    if index == len(words) or not origins or any(policy._github_name(url) != repo.lower() for url in origins):
        return []
    # branches_made excludes force/reset/delete; branches_pushed excludes forks,
    # dry runs and unnamed destinations. Neither alone is sufficient.
    text = policy.git_config_text(cwd)
    # An origin with a distinct push destination is a fork, even when its fetch
    # URL is the requested repository. Repository-local URL rewrites are ambiguous.
    if re.search(r'(?im)^\s*\[url\s', text):
        return []
    origin = re.search(r'(?ms)^\s*\[remote "origin"\]\s*$(.*?)(?=^\s*\[|\Z)', text)
    push_urls = re.findall(r"(?im)^\s*pushurl\s*=\s*(\S+)", origin[1]) if origin else []
    if any(policy._github_name(url) != repo.lower() for url in push_urls):
        return []
    made = policy.branches_made(command)
    return [b for b in policy.branches_pushed(command) if b in made]


def _launches(tid: str) -> dict[str, dict]:
    """Only unambiguous original launches, paired with the end of that run."""
    if _file(tid) is None:
        return {}
    try:
        rows = (config.DATA / "usage.jsonl").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return {}
    launches: dict[str, dict] = {}
    ended: dict[str, Any] = {}
    for line in rows:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if row.get("ev") == "end" and not row.get("backfilled") and not row.get("guessed"):
            ended[str(row.get("run"))] = row.get("end")
        if (row.get("ev") != "start" or row.get("thread") != tid
                or row.get("backfilled") or row.get("guessed")):
            continue
        run = str(row.get("run") or "")
        if SAFE_ID.fullmatch(run) and not run.startswith("."):
            # Conflicting launch contexts fail closed, rather than choosing a row.
            identity = ("thread", "run", "repo", "cwd", "engine", "where")
            previous = launches.get(run)
            if run in launches and (not previous or any(previous.get(key) != row.get(key) for key in identity)):
                launches[run] = {}
            elif run not in launches:
                launches[run] = row
    return {run: {**row, "ended": ended.get(run)} for run, row in launches.items() if row}


def saved_push_evidence(tid: str, repo: str, branch: str) -> dict[str, Any]:
    """Read matching starts and successful completions without modifying any registry."""
    for run, launch in reversed(list(_launches(tid).items())):
        if not launch or str(launch.get("repo") or "").lower() != repo.lower():
            continue
        log = config.LOGS / f"{tid}-{run}.jsonl"
        if log.is_symlink():
            continue
        try:
            lines = log.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            continue
        pending: dict[str, tuple[str, str]] = {}
        seen: set[str] = set()
        for line in lines:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict) or ev.get("parent_tool_use_id"):
                continue
            if ev.get("thread", tid) != tid or ev.get("run", run) != run:
                break
            if ev.get("type") in ("thread.started", "board.cloud", "turn.started", "turn.completed", "turn.failed", "result"):
                pending.clear()
                seen.clear()
                continue
            raw_item = ev.get("item")
            item = raw_item if isinstance(raw_item, dict) else {}
            try:
                normalized = events.read(ev)
            except (TypeError, AttributeError):
                continue
            for start in normalized:
                if start.kind == "tool_start" and start.is_command and start.id and start.command:
                    if start.id in seen:
                        pending.pop(start.id, None)
                    else:
                        seen.add(start.id)
                        pending[start.id] = (start.command, str(item.get("cwd") or launch.get("cwd") or ""))
            completions: list[tuple[str, bool, dict]] = []
            if ev.get("type") == "item.completed" and item.get("type") == "command_execution":
                code = item.get("exit_code", item.get("exitCode"))
                success = type(code) is int and code == 0 and item.get("status", "completed") == "completed"
                completions.append((str(item.get("id") or ""), success, item))
            elif ev.get("type") == "user":
                message = ev.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                for block in content if isinstance(content, list) else []:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        ok = block.get("is_error") is False
                        if launch.get("engine") == ANTIGRAVITY or "exit_code" in block:
                            ok = ok and type(block.get("exit_code")) is int and block["exit_code"] == 0
                        completions.append((str(block.get("tool_use_id") or ""), ok, {}))
            for iid, success, completion in completions:
                matched = pending.pop(iid, None)
                if not matched or not success:
                    continue
                command, cwd = matched
                if completion.get("command", command) != command or completion.get("cwd", cwd) != cwd:
                    continue
                if not pathlib.Path(cwd).is_absolute():
                    continue
                if branch in _pushes_in_repo(command, cwd, repo):
                    return {"basis": "successful-origin-push", "run": run, "log": log.name,
                            "tool_id": iid, "command": command}
    return {}


def assign_branch(cfg: dict, tid: str, run: str) -> None:
    """Reserve a unique branch before sending a writable task to a native provider."""
    repo = policy.repo_identity(cfg["cwd"])
    if not repo:
        return
    # Keep a previously verified assignment for subsequent pushes to the same PR.
    # A name merely seen in a log or in a provider reply cannot reserve a branch.
    branch = "feature/" + secrets.token_hex(16)
    record = _file(tid)
    if record and record.is_file():
        try:
            data = json.loads(record.read_text(encoding="utf-8"))
            attrs = data.get("attributions") if isinstance(data, dict) else None
            for entry in reversed(attrs if isinstance(attrs, list) else []):
                if (isinstance(entry, dict) and entry.get("basis") == "assigned-remote-push"
                        and entry.get("repo") == repo and re.fullmatch(r"feature/[a-f0-9]{32}", str(entry.get("branch")))):
                    branch = entry["branch"]
                    break
        except (OSError, ValueError):
            pass
    cfg["branch_assignment"] = {"thread": tid, "run": run, "repo": repo, "branch": branch}
    cfg["text"] += (
        f"\n\nFor new work in {repo}, use the assigned fresh feature branch {branch}. "
        "Keep an existing task branch when updating its pull request. Push with a standalone "
        "git push origin <full-40-character-commit-sha>:refs/heads/<branch> using the actual values. "
        "Do not force-push. Report the PR link and exact head after the push.")


def _timestamp(value: Any) -> float:
    if not isinstance(value, str):
        return 0
    try:
        stamp = datetime.datetime.fromisoformat(value)
        return stamp.timestamp() if stamp.tzinfo else 0
    except (ValueError, OverflowError, OSError):
        return 0


def _assigned_run(tid: str, run: str, repo: str, branch: str, provider: str, head: str) -> bool:
    if not re.fullmatch(r"feature/[a-f0-9]{32}", branch):
        return False
    folder = config.DATA / "runs" / f"{tid}-{run}"
    plan = folder / "run.json"
    log = config.LOGS / f"{tid}-{run}.jsonl"
    if folder.is_symlink() or plan.is_symlink() or log.is_symlink():
        return False
    try:
        cfg = json.loads(plan.read_text(encoding="utf-8"))
        if (not isinstance(cfg, dict) or cfg.get("read_only") or cfg.get("branch_assignment") !=
                {"thread": tid, "run": run, "repo": repo, "branch": branch}):
            return False
        # A plan alone is not a launch. Require the relay's native session and
        # never substitute this path for a failed or incomplete push.
        started = False
        reported = False
        finished = False
        with log.open(encoding="utf-8") as lines:
            for line in lines:
                event = json.loads(line)
                if not isinstance(event, dict) or event.get("thread", tid) != tid or event.get("run", run) != run:
                    return False
                if event.get("type") == "board.cloud":
                    if (started or event.get("provider") != provider or not event.get("session")
                            or (cfg.get("session") and cfg["session"] != event["session"])):
                        return False
                    started = event.get("tool_events") is False
                if event.get("type") in ("turn.failed", "board.cloud-stopped") or event.get("is_error"):
                    return False
                if started and not finished:
                    item = event.get("item")
                    if (provider == CODEX and event.get("type") == "item.completed"
                            and isinstance(item, dict) and item.get("type") == "agent_message"):
                        reported = head in str(item.get("text") or "").lower()
                    if provider == CODEX and event.get("type") == "turn.completed":
                        finished = True
                    if provider == ANTIGRAVITY and event.get("type") == "result":
                        reported = head in str(event.get("result") or "").lower()
                        finished = event.get("is_error") is False
                if any(branch in policy.branches_pushed(command) for command in commands_in_event(event)):
                    return False
        return started and reported and finished
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _remote_proof(tid: str, thread: dict, repo: str, info: dict, login: str,
                  activity: dict, provider: str) -> dict:
    """Match GitHub's actual branch update to the exact native launch and PR head."""
    branch, head = str(info.get("headRefName")), str(info.get("headRefOid"))
    created = _timestamp(thread.get("created"))
    pushed = _timestamp(activity.get("timestamp"))
    commits = info.get("commits")
    actor, author = activity.get("actor"), info.get("author")
    if (not created or not login or not re.fullmatch("[0-9a-f]{40,64}", head)
            or not isinstance(actor, dict) or str(actor.get("login")).lower() != login.lower()
            or not isinstance(author, dict) or str(author.get("login")).lower() != login.lower()
            or activity.get("activity_type") not in ("push", "branch_creation")
            or activity.get("ref") != "refs/heads/" + branch or activity.get("after") != head
            or pushed < created or _timestamp(info.get("createdAt")) < created
            or not isinstance(commits, list) or not commits
            or any(not isinstance(c, dict) or _timestamp(c.get("committedDate")) < created for c in commits)
            or commits[-1].get("oid") != head):
        return {}
    proof = saved_push_evidence(tid, repo, branch)
    for run, launch in reversed(list(_launches(tid).items())):
        start, end = launch.get("at"), launch.get("ended")
        if (launch.get("where") != "cloud" or launch.get("engine") != provider
                or str(launch.get("repo")).lower() != repo or launch.get("cwd") != thread.get("cwd")
                or type(start) not in (int, float) or type(end) not in (int, float)
                or not created <= start < float("inf") or not int(start) <= pushed <= end < float("inf")):
            continue
        # GitHub's own update (actor, ref, after == head, inside this run) pins the head; the saved command
        # from the same run proves this thread made that push, in whichever form it named the branch.
        if proof.get("run") == run:
            return {**proof, "pushedAt": activity["timestamp"]}
        if _assigned_run(tid, run, repo, branch, provider, head):
            return {"basis": "assigned-remote-push", "run": run, "pushedAt": activity["timestamp"]}
    return {}


def verify_cloud(tid: str, thread: dict, repo: str, pr: int, info: dict, login: str, *,
                 activity: dict | None = None, target: str = "") -> bool:
    """A native PR requires both launch evidence and the authenticated GitHub branch update."""
    from . import cloud, store
    branch = str(info.get("headRefName") or "")
    if (not thread.get("cloud") or cloud.provider(thread) not in (CODEX, ANTIGRAVITY)
            or info.get("isCrossRepository") is not False
            or re.match(r"^(?:main|master|staging|production|prod|release.*)$", branch, re.I)
            or not branch or not target or info.get("baseRefName") != target
            or policy.repo_identity(str(thread.get("cwd") or "")) != repo.lower()):
        return False
    proof = _remote_proof(tid, thread, repo.lower(), info, login, activity or {}, cloud.provider(thread))
    f = _file(tid)
    if not proof or f is None:
        return False
    basis = {"repo": repo, "pr": pr, "branch": branch, "head": info.get("headRefOid"), **proof}
    with _lock:
        if any(branch in _read(other) for other in _folder().glob("*.json") if other != f):
            return False
        names = [b for b in _read(f) if b != branch] + [branch]
        pushed = [b for b in _read_pushed(f) if b != branch] + [branch]
        try:
            old = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old = {}
        evidence = old.get("attributions", []) if isinstance(old, dict) else []
        if not isinstance(evidence, list):
            evidence = []
        new_evidence = basis not in evidence
        if new_evidence:
            evidence.append(basis)
        if new_evidence or names != _read(f) or pushed != _read_pushed(f):
            _write(f, names, pushed=pushed, attributions=evidence)
    if new_evidence:
        store.log_decision({"thread": tid, "decision": "cloud-branch-attributed", "source": "rule", **basis})
    return True


def claimed_elsewhere(tid: str, branch: str) -> bool:
    """Existing claims also protect branches already cached by this thread."""
    with _lock:
        return any(branch in _read(f) for f in _folder().glob("*.json") if f != _file(tid))
