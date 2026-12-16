"""Opt-in Git isolation before a local work thread starts. Never reset or force-remove."""
import os
import pathlib
import re
import subprocess
from typing import Any

from . import cloud, config, store

USE = "Board: use local main for this worktree."
DEFER = "Board: defer worktree setup until later."
STOP = "Board: stop worktree setup."
OPTIONS = [{"label": label, "text": text, "rec": False} for label, text in
           (("Use local main", USE), ("Defer until online / later", DEFER), ("Stop", STOP))]


def git(cwd: str, *args: str) -> str:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    p = subprocess.run(["git", *config.GIT_SAFE, *args], cwd=cwd, env=env,
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=True)
    return p.stdout.strip()


def prepare(tid: str, t: dict[str, Any], msg: dict[str, Any]) -> bool:
    """False means paused, with the original message held for the user's choice."""
    if tid != "ORCH" and not t.get("cloud") and t.get("kind") not in ("probe", "review") and not msg.get("review"):
        cloud.ensure_hooks(str(t.get("cwd") or ""))
    if (tid == "ORCH" or t.get("cloud") or t.get("kind") in ("probe", "review") or msg.get("review")
            or t.get("localWorktree") or config.setting("local_worktree", False) is not True):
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
    cwd = str(t.get("cwd") or "")
    try:
        root = git(cwd, "rev-parse", "--show-toplevel")
    except (OSError, subprocess.SubprocessError):
        return True
    try:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", tid):
            raise ValueError("unsafe thread id")
        if t.pop("localWorktreeUseLocal", False):
            base = "refs/heads/main"
        else:
            git(root, "fetch", "origin")
            # origin/HEAD can be stale after the remote changes its default branch;
            # a successful fetch can also use a narrow custom refspec. Verify both.
            heads = git(root, "ls-remote", "--symref", "origin", "HEAD").splitlines()
            default = next((line[len("ref: refs/heads/"):-len("\tHEAD")] for line in heads
                            if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD")), "")
            remote_sha = next((line.split("\t")[0] for line in heads
                               if not line.startswith("ref:") and line.endswith("\tHEAD")), "")
            if not default or not remote_sha:
                raise ValueError("origin has no default branch")
            git(root, "check-ref-format", "refs/heads/" + default)
            base = "refs/remotes/origin/" + default
            try:
                fetched = git(root, "rev-parse", "--verify", base + "^{commit}")
            except subprocess.CalledProcessError:
                fetched = ""
            if fetched != remote_sha:
                git(root, "fetch", "origin", "+refs/heads/" + default + ":" + base)
        sha = git(root, "rev-parse", "--verify", base + "^{commit}")
        path = str(pathlib.Path(root) / ".worktrees" / tid)
        branch = "board/" + tid
        git(root, "worktree", "add", "-b", branch, path, sha)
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
        t["localWorktree"] = {"root": root, "path": path, "branch": branch, "base": sha, "cwd": cwd}
        t["cwd"] = path
        t.pop("localWorktreePending", None)
    store.save_and_push()
    return True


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
