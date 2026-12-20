"""Git isolation before a local work thread starts: opt-in for any repository (setting local_worktree), and always for
the checkout a board runs from. Never reset or force-remove.

A board's own folder is not a place to work in: a thread that switches its branch or edits its files changes the code
the running board loads at its next restart (a fix thread the board had made itself once did just that). A thread whose
folder is this board's checkout, or the Staging checkout next to it, gets its own checkout before its first run, under
the Staging checkout where there is one: Main changes only by a release, Staging's own checkout only by its updater."""
import os
import pathlib
import re
import subprocess
import time
from typing import Any

from . import cloud, config, mergequeue, policy, store, winverify

USE = "Board: use local main for this worktree."
DEFER = "Board: defer worktree setup until later."
STOP = "Board: stop worktree setup."
OPTIONS = [{"label": label, "text": text, "rec": False} for label, text in
           (("Use local main", USE), ("Defer until online / later", DEFER), ("Stop", STOP))]
SESSIONS = ("ccid", "codex_sid", "pi_sid", "agy_sid")   # an agent's conversation, kept by the folder it started in
STAGING_LOOK_S = 60.0                                   # how long the look for the Staging checkout is kept

_staging: tuple[float, str, str] = (0.0, "", "")        # when looked, for which board folder, the checkout found


def git(cwd: str, *args: str) -> str:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    p = subprocess.run(["git", *config.GIT_SAFE, *args], cwd=cwd, env=env,
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=True)
    return p.stdout.strip()


def _real(path: Any) -> str:
    """One spelling per folder: git names it with forward slashes, Windows also by a short name or through a link."""
    return os.path.normcase(os.path.realpath(str(path)))


def _same(a: Any, b: Any) -> bool:
    return bool(a and b) and _real(a) == _real(b)


def _inside(path: Any, base: Any) -> bool:
    a, b = _real(path), _real(base)
    return a == b or a.startswith(b.rstrip("\\/") + os.sep)


def _origin(folder: Any) -> str:
    try:
        return git(str(folder), "remote", "get-url", "origin").strip().lower().removesuffix("/").removesuffix(".git")
    except (OSError, subprocess.SubprocessError):
        return ""


def staging_folder() -> str:
    """The Staging checkout of this board, '' when it has none: the configured one (windows_staging_verify.staging_dir
    or BOARD_STAGING_DIR), else the folder '<own folder>-staging' next to it (docs/two-environments.md). Only a
    separate checkout of the board's own repository counts: its own git storage, not Main's port, the same origin.
    Looked up at most once a minute: it runs git. Never under store.lock."""
    global _staging
    own = str(config.HERE)
    if _staging[1] == own and time.monotonic() - _staging[0] < STAGING_LOOK_S:
        return _staging[2]
    found = winverify.staging_dir() or config.HERE.parent / (config.HERE.name + "-staging")
    ok = (found.is_dir() and not winverify.validate_staging_dir(found)
          and bool(_origin(own)) and _origin(found) == _origin(own))
    _staging = (time.monotonic(), own, str(found) if ok else "")
    return _staging[2]


def board_checkout(cwd: str) -> str:
    """Where a thread of folder `cwd` gets its own checkout because `cwd` is a checkout a board runs from (this
    board's, or its Staging's): the Staging checkout where there is one, else this board's own folder. '' for every
    other folder, also the board's data and a worktree under the board's folder (that is a checkout of its own)."""
    if not cwd or _inside(cwd, config.DATA):
        return ""
    own = str(config.HERE)
    if not _inside(cwd, own):
        staging = staging_folder()
        if not staging or not _inside(cwd, staging):
            return ""
    else:
        staging = staging_folder()
    try:
        root = git(cwd, "rev-parse", "--show-toplevel")
    except (OSError, subprocess.SubprocessError):
        return ""
    return (staging or own) if _same(root, own) or _same(root, staging) else ""


def _ran_before(tid: str, t: dict[str, Any], msg: dict[str, Any]) -> bool:
    """The thread's agent has worked already: its conversation is kept by the folder it started in, so that folder
    stays. Only a thread that has not run yet is moved into a checkout of its own."""
    with store.lock:
        return any(t.get(k) for k in SESSIONS) or any(
            m.get("thread") == tid and m is not msg and m.get("state") in ("answered", "stopped")
            for m in store.state["messages"])


def _start_branch(home: str, default: str) -> str:
    """The branch new work in `home` starts from: the repository's integration branch where it has one (where its
    pull requests go, mergequeue.target_branch_for: a configured target branch also holds for a repository GitHub does
    not know), else origin's default branch."""
    return mergequeue.target_branch_for(policy.repo_identity(home), default_branch=default, cwd=home) or default


def prepare(tid: str, t: dict[str, Any], msg: dict[str, Any]) -> bool:
    """False means paused, with the original message held for the user's choice."""
    if tid != "ORCH" and not t.get("cloud") and t.get("kind") not in ("probe", "review") and not msg.get("review"):
        cloud.ensure_hooks(str(t.get("cwd") or ""))
    if (tid == "ORCH" or t.get("cloud") or t.get("kind") in ("probe", "review") or msg.get("review")
            or t.get("localWorktree")):
        return True
    cwd = str(t.get("cwd") or "")
    # a board's own checkout: never optional, and decided before the thread's first run (its agent's conversation
    # stays with the folder it started in)
    home = "" if _ran_before(tid, t, msg) else board_checkout(cwd)
    if not home and config.setting("local_worktree", False) is not True:
        return True
    if t.get("localWorktreePending") and (msg["id"] == t["localWorktreePending"] or
            any(msg.get(k) for k in ("auto", "wake", "autoRetry", "resumed", "by_orch", "from_agent"))):
        with store.lock:
            msg["state"] = "held"
        return False
    if t.get("localWorktreePending") and msg["id"] != t["localWorktreePending"]:
        with store.lock:
            original = next((m for m in store.state["messages"] if m["id"] == t["localWorktreePending"]), None)
            if original:
                msg["text"] = original["text"] + "\n\n" + msg["text"]
                original["state"] = "deleted"
            t.pop("localWorktreePending", None)
    try:
        root = git(cwd, "rev-parse", "--show-toplevel")
    except (OSError, subprocess.SubprocessError):
        return True
    board = bool(home)
    home = home or root
    start = ""
    try:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", tid):
            raise ValueError("unsafe thread id")
        if t.pop("localWorktreeUseLocal", False):
            # offline: what this clone last knew of the branch work starts from, else its local main
            start = _start_branch(home, "")
            base = next((ref for ref in (("refs/remotes/origin/" + start, "refs/heads/" + start) if start else ())
                         if _resolves(home, ref)), "refs/heads/main")
        else:
            git(home, "fetch", "origin")
            # origin/HEAD can be stale after the remote changes its default branch;
            # a successful fetch can also use a narrow custom refspec. Verify both.
            heads = git(home, "ls-remote", "--symref", "origin", "HEAD").splitlines()
            default = next((line[len("ref: refs/heads/"):-len("\tHEAD")] for line in heads
                            if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD")), "")
            remote_sha = next((line.split("\t")[0] for line in heads
                               if not line.startswith("ref:") and line.endswith("\tHEAD")), "")
            if not default or not remote_sha:
                raise ValueError("origin has no default branch")
            git(home, "check-ref-format", "refs/heads/" + default)
            start = _start_branch(home, default)
            git(home, "check-ref-format", "refs/heads/" + start)
            base = "refs/remotes/origin/" + start
            if start != default:
                try:
                    git(home, "fetch", "origin", "+refs/heads/" + start + ":" + base)
                except subprocess.CalledProcessError:        # origin has no such branch: work starts from its default
                    start, base = default, "refs/remotes/origin/" + default
            if start == default and not (_resolves(home, base) and git(
                    home, "rev-parse", "--verify", base + "^{commit}") == remote_sha):
                git(home, "fetch", "origin", "+refs/heads/" + default + ":" + base)
        sha = git(home, "rev-parse", "--verify", base + "^{commit}")
        path = str(pathlib.Path(home) / ".worktrees" / tid)
        branch = "board/" + tid
        git(home, "worktree", "add", "-b", branch, path, sha)
        cloud.ensure_hooks(path)
    except (OSError, subprocess.SubprocessError, ValueError):
        with store.lock:
            t["lastDecision"] = {"kind": "ask_user", "at": store.now()}
            t["localWorktreePending"] = msg["id"]
            t["status"], t["run"] = "need", "idle"
            t["needs"] = "Git fetch or worktree setup failed. Use local main in an isolated worktree, defer until online / later, or stop?"
            t["options"] = [dict(o) for o in OPTIONS]
            msg["state"] = "held"
        store.save_and_push()
        return False
    with store.lock:
        t["localWorktree"] = {"root": home, "path": path, "branch": branch, "base": sha, "cwd": cwd,
                              **({"from": start} if start else {}), **({"board": True} if board else {})}
        t["cwd"] = path
        t.pop("localWorktreePending", None)
    store.save_and_push()
    return True


def _resolves(folder: str, ref: str) -> bool:
    try:
        return bool(git(folder, "rev-parse", "--verify", "-q", ref + "^{commit}"))
    except (OSError, subprocess.SubprocessError):
        return False


def prompt_rule(t: dict[str, Any]) -> str:
    """What a thread whose checkout the board made is told with its instructions: where it works, and that the folder
    it was sent to is left alone."""
    wt = t.get("localWorktree")
    if not isinstance(wt, dict) or not wt.get("path") or not wt.get("branch"):
        return ""
    where = f" from origin/{wt['from']}" if wt.get("from") else ""
    left = f"{wt.get('cwd')}, a folder a board runs from" if wt.get("board") else str(wt.get("cwd") or "the folder you were sent to")
    return (f"Checkout: the board made this thread its own checkout, {wt['path']}, on the new branch {wt['branch']}"
            f"{where}. Work only there: make no other worktree or clone for this task, and never edit, switch branches, "
            f"stash or commit in {left}.")


def answer(tid: str, text: str) -> bool:
    """Called only for an authenticated user's message, before normal enqueue."""
    with store.lock:
        t = store.state["threads"].get(tid) or {}
        pending = t.get("localWorktreePending")
        if not pending or text not in (USE, DEFER, STOP):
            return False
        msg = next((m for m in store.state["messages"] if m["id"] == pending), None)
        if text == USE and msg:
            t["localWorktreeUseLocal"] = True
            t.pop("localWorktreePending", None)
            t["options"], t["needs"] = [], ""
            msg["state"] = "pending"
        elif text == STOP:
            t.pop("localWorktreePending", None)
            t["status"], t["options"], t["needs"] = "done", [], ""
            if msg:
                msg["state"] = "deleted"
        else:
            t["needs"] = "Deferred until you resume. A new message retries Git fetch."
    store.save_and_push()
    if text == USE and msg:
        from . import runs
        runs.start_run(tid, msg)
    return True


def cleanup(tid: str) -> None:
    """Remove only a clean, published (or unchanged) worktree after the thread closes.

    Dirty files and unpublished commits stay on disk. Branches are retained for recovery.
    No global prune: unrelated worktree registrations belong to their owners.
    """
    with store.lock:
        t = store.state["threads"].get(tid) or {}
        wt = dict(t.get("localWorktree") or {})
        if not wt or t.get("status") != "done" or tid in store.procs or t.get("run") == "running":
            return
    try:
        path = wt["path"]
        if git(path, "status", "--porcelain", "--untracked-files=all", "--ignored"):
            return
        head = git(path, "rev-parse", "HEAD")
        if head != wt["base"] and not git(path, "branch", "-r", "--contains", head):
            return
        git(wt["root"], "worktree", "remove", path)
    except (OSError, subprocess.SubprocessError):
        return
    with store.lock:
        t["cwd"] = wt["cwd"]
        t.pop("localWorktree", None)
    store.save_and_push()
