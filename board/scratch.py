"""A thread's own folder when its brief names none: a scratch folder under the board's data folder, or, for a thread
that works on a GitHub repository on this PC, a clone of it there.

    data/scratch/<thread>          an empty folder made when the thread is dispatched
    data/clones/<token>/<name>     "repo": "owner/name" for a thread that runs on this PC

The thread's row keeps {"scratch": {"path", "kind"}} ("scratch" or "clone"; path is the folder the board made and may
remove). When the thread is closed, cleanup(tid) removes it: a scratch folder always, a clone only when it holds
nothing unpublished (no changed files, every commit on a remote branch). Only a folder directly under data/scratch or
data/clones is ever removed, never a link."""
import os
import pathlib
import re
import shutil
import subprocess
import uuid
from typing import Any

from . import store
from .core import config

KINDS = ("scratch", "clone")


def _root(kind: str) -> pathlib.Path:
    return config.DATA / ("scratch" if kind == "scratch" else "clones")


def make(tid: str) -> str:
    """The empty scratch folder of thread tid (made again when it is already there)."""
    p = _root("scratch") / tid
    p.mkdir(parents=True, exist_ok=True)
    return str(p)


def _git(cwd: str, *args: str, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    return subprocess.run(["git", *config.GIT_SAFE, *args], cwd=cwd, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def clone(repo_url: str) -> tuple[dict[str, str] | None, str]:
    """Clone a GitHub repository (the https URL cloud.github_url made) into its own folder under data/clones. Returns
    ({"cwd", "path"}, '') or (None, why). Never call it with store.lock held: it is network I/O."""
    name = re.sub(r"[^\w.-]", "_", repo_url.rstrip("/").rsplit("/", 1)[-1])[:100] or "repo"
    top = _root("clone") / uuid.uuid4().hex[:12]
    dest = top / name
    try:
        top.mkdir(parents=True)
        # the signed-in GitHub CLI, when there is one, is the credential for a private repository
        helper = ["-c", "credential.helper=!gh auth git-credential"] if shutil.which("gh") else []
        p = subprocess.run(["git", *config.GIT_SAFE, *helper, "clone", "--quiet", repo_url, str(dest)],
                           env=dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never"),
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
    except (OSError, subprocess.SubprocessError) as e:
        _remove(top)
        return None, f"could not clone {repo_url}: {type(e).__name__}"
    if p.returncode != 0:
        _remove(top)
        why = " ".join((p.stderr or p.stdout or "").split())[:200]
        return None, f"could not clone {repo_url}: {why or 'git clone failed'}"
    return {"cwd": str(dest), "path": str(top)}, ""


def discard(path: str) -> None:
    """Remove a folder this module made (a clone nothing took)."""
    p = pathlib.Path(path)
    if p.parent.resolve() == _root("clone").resolve():
        _remove(p)


def _remove(p: pathlib.Path) -> None:
    from . import fsguard
    if p.is_symlink():
        p.unlink()
    elif p.exists():
        fsguard.rmtree(p)


def _owned(rec: Any) -> pathlib.Path | None:
    """The folder a thread's scratch record names, when it is one the board made: directly under its kind's root."""
    if not isinstance(rec, dict) or rec.get("kind") not in KINDS or not isinstance(rec.get("path"), str):
        return None
    p = pathlib.Path(rec["path"])
    try:
        if p.is_symlink() or p.resolve().parent != _root(rec["kind"]).resolve():
            return None
    except OSError:
        return None
    return p


def _unpublished(cwd: str) -> bool:
    """A clone holds work that exists nowhere else: changed or untracked files, or a commit on no remote branch."""
    if not pathlib.Path(cwd).is_dir():
        return False
    if _git(cwd, "status", "--porcelain", "--untracked-files=all").stdout.strip():
        return True
    return bool(_git(cwd, "log", "--branches", "--not", "--remotes", "--oneline", "-n", "1").stdout.strip())


def is_managed_workspace(path: pathlib.Path, data: pathlib.Path) -> bool:
    """Whether a resolved path is inside a workspace recorded by the board. Outside the lock."""
    roots = (data / "scratch", data / "clones")
    if not any(path != root and path.is_relative_to(root) for root in roots):
        return False
    with store.lock:
        workspaces = [(t.get("scratch"), t.get("cwd")) for t in store.state["threads"].values() if t.get("scratch")]
    for rec, cwd in workspaces:
        owned = _owned(rec)
        if owned is None or rec.get("removed") or not cwd:
            continue
        top, workspace = owned.resolve(), pathlib.Path(cwd).resolve()
        if top.parent in roots and workspace.is_relative_to(top) and path.is_relative_to(workspace):
            return True
    return False


def cleanup(tid: str) -> bool:
    """Remove the folder the board made for a closed thread. True when it went. Dirty or unpublished clones stay, a
    running thread's folder stays. Never call it with store.lock held (it reads git)."""
    with store.lock:
        t = store.state["threads"].get(tid) or {}
        rec = dict(t.get("scratch") or {})
        if not rec or rec.get("removed") or t.get("status") != "done" or tid in store.procs or t.get("run") == "running":
            return False
        cwd = str(t.get("cwd") or "")
    path = _owned(rec)
    if path is None:
        return False
    try:
        if rec["kind"] == "clone" and _unpublished(cwd):
            return False
        _remove(path)
    except (OSError, subprocess.SubprocessError):
        return False
    with store.lock:
        th = store.state["threads"].get(tid)
        if th and isinstance(th.get("scratch"), dict):
            th["scratch"]["removed"] = True
    store.save_and_push()
    return True


def restore(t: dict[str, Any]) -> None:
    """A closed thread is reopened: the folder cleanup removed is there again, empty (a clone's work is in git).
    Under the lock; a quick mkdir, no other I/O."""
    rec = t.get("scratch")
    if not isinstance(rec, dict) or not rec.pop("removed", False):
        return
    p = _owned(rec)
    if p is None:
        return
    try:
        pathlib.Path(str(t.get("cwd") or p)).mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
