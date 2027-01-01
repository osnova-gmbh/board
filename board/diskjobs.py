"""The disk side of the board's housekeeping (board/housekeeping.py holds the registry, the log and the schedule).

Three jobs free what the board's own work left in its own folders. Each returns what it did, or with dry=True what it
would do (a dry run changes nothing and logs nothing):

- old-work-copies: a work copy under <board folder>/.worktrees that belongs to no open thread, is older than
  `worktreeDays` (default 3), has no uncommitted change and no commit missing from the remote is removed with
  `git worktree remove` (the branch stays). One with unsaved work, one of an open thread, a locked one and one that
  can't be checked are left and listed, never removed.
- old-scratch: entries of <board folder>/.scratch whose newest file is older than `scratchDays` (default 7). One that
  holds a git checkout with unsaved work, or that an open thread works in, is left and listed.
- old-backups: the board's data backups (<data>/backups/* and <data>/board.db.*.bak) older than `backupDays`
  (default 14); the newest `backupsKeep` (default 3) always stay.

Hard limits, in code: only direct children of those folders and only inside the board's own folders (a link or
anything that resolves outside is left); nothing whose path names a protected system; with no readable thread list no
owner is proven; git itself refuses to remove a work copy with changes or a lock, and is never forced."""
from __future__ import annotations

import fnmatch
import os
import pathlib
from collections.abc import Callable
from typing import Any

from .core import config
from .memjobs import Ctx, act, leave, norm, result


class _CleanupProxy:
    """Lazy facade over board.cleanup so read-only dry-runs never import board.store or board.peers."""

    @staticmethod
    def _is_link(p: pathlib.Path) -> bool:
        try:
            return p.is_symlink() or bool(getattr(p, "is_junction", lambda: False)()) or (
                os.name == "nt" and bool(getattr(os.lstat(p), "st_file_attributes", 0) & 0x400)
            )
        except (OSError, AttributeError):
            return True

    @staticmethod
    def rmtree(p: pathlib.Path) -> None:
        from . import cleanup as _cleanup
        _cleanup.rmtree(p)


cleanup = _CleanupProxy()

DAY_S = 86400
WORKTREE_DAYS = 3.0
SCRATCH_DAYS = 7.0
BACKUP_DAYS = 14.0
BACKUPS_KEEP = 3
WALK_MAX = 200_000              # files looked at per folder before it counts as too big to judge
GIT_DEPTH = 4                   # how deep inside a scratch entry a git checkout is looked for
BACKUP_PATTERNS = ("board.db.*.bak",)


def _git(ctx: Ctx, folder: pathlib.Path | str, *args: str) -> tuple[int, str]:
    return ctx.host.run(["git", *config.GIT_SAFE, "-C", str(folder), *args], 120)


def _real(p: pathlib.Path) -> pathlib.Path | None:
    """The resolved path, or None when it can't be resolved: an unresolved path is never handed back to be compared."""
    try:
        return p.resolve()
    except (OSError, RuntimeError):
        return None


def _child_of(path: pathlib.Path, root: pathlib.Path) -> bool:
    """A direct child of root that is no link or junction and that still resolves to root/<its name>. Fails closed."""
    try:
        if cleanup._is_link(path) or cleanup._is_link(root):
            return False
        real, real_root = _real(path), _real(root)
        if real is None or real_root is None:
            return False
        return real == real_root / path.name
    except OSError:
        return False


def _walk(folder: pathlib.Path) -> tuple[float, int, int, list[pathlib.Path]] | None:
    """(newest mtime, bytes, files, git checkouts inside) of a folder without following links or junctions; None: too
    big to judge or a folder in it can't be read (it never looks stale)."""
    newest, size, files = 0.0, 0, 0
    gits: list[pathlib.Path] = []
    stack = [(folder, 0)]
    while stack:
        cur, depth = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    files += 1
                    if files > WALK_MAX:
                        return None
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    newest = max(newest, st.st_mtime)
                    if e.name == ".git" and depth <= GIT_DEPTH:
                        gits.append(cur)
                    if e.is_symlink():
                        continue
                    if e.is_dir(follow_symlinks=False):
                        if cleanup._is_link(pathlib.Path(e.path)):      # a junction / reparse point
                            continue
                        stack.append((pathlib.Path(e.path), depth + 1))
                    else:
                        size += st.st_size
        except OSError:
            return None
    try:
        newest = max(newest, folder.stat().st_mtime)
    except OSError:
        pass
    return newest, size, files, gits


def _remove(path: pathlib.Path, root: pathlib.Path) -> tuple[bool, int, str]:
    """Remove root/<name>, checking again right before that it is still a plain child of root (the folder may have been
    swapped for a link since it was judged)."""
    if not _child_of(path, root):
        return False, 0, "a link or outside the board's folder"
    if path.is_dir():
        cleanup.rmtree(path)
    else:
        path.unlink()
    return (not path.exists()), 0, ""


def unsaved(ctx: Ctx, folder: pathlib.Path) -> str:
    """Why a git checkout holds work that is not safe elsewhere ("" when nothing is lost by removing it):
    uncommitted files, or commits no remote-tracking branch has. A check that fails counts as unsaved."""
    code, out = _git(ctx, folder, "status", "--porcelain", "--untracked-files=all")
    if code != 0:
        return "its state can't be read"
    if out.strip():
        return "uncommitted changes"
    code, out = _git(ctx, folder, "rev-list", "--count", "HEAD", "--not", "--remotes")
    if code != 0 or not out.strip().isdigit():
        return "its commits can't be compared with the remote"
    if int(out.strip()) > 0:
        return "commits that are not on the remote"
    return ""


def _owners(ctx: Ctx, path: pathlib.Path, name: str, branch: str) -> set[str]:
    """The threads that work in, or are named after, this folder (by their checkout, their folder, or their id)."""
    got: set[str] = set()
    for tid, t in (ctx.threads or {}).items():
        raw = t.get("localWorktree")
        wt: dict[str, Any] = raw if isinstance(raw, dict) else {}
        mine = [str(wt.get("path") or ""), str(t.get("cwd") or "")]
        if (tid.casefold() == name.casefold() or (branch and wt.get("branch") == branch)
                or any(f and (norm(f).rstrip("/") == norm(str(path)).rstrip("/")
                              or norm(f).startswith(norm(str(path)).rstrip("/") + "/")) for f in mine)):
            got.add(tid)
    return got


def _open_owner(ctx: Ctx, owners: set[str]) -> str:
    return next((t for t in sorted(owners) if ctx.finished(t) is not True), "")


def _stale(now: float, newest: float, days: float) -> bool:
    return now - newest >= days * DAY_S


# ---- old-work-copies ----------------------------------------------------------------------------------------------------

def _registered(ctx: Ctx) -> dict[pathlib.Path, dict[str, Any]] | None:
    """The work copies git knows of for the board's folder: resolved path -> {branch, locked}. None: git can't say."""
    code, out = _git(ctx, ctx.here, "worktree", "list", "--porcelain")
    if code != 0:
        return None
    got: dict[pathlib.Path, dict[str, Any]] = {}
    cur: dict[str, Any] | None = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            real = _real(pathlib.Path(line[len("worktree "):]))
            cur = {"branch": "", "locked": False}
            if real is not None:
                got[real] = cur
        elif cur is not None and line.startswith("branch "):
            cur["branch"] = line[len("branch "):].removeprefix("refs/heads/")
        elif cur is not None and line.startswith("locked"):
            cur["locked"] = True
    return got


def _activity(path: pathlib.Path) -> float:
    """When the work copy was last used: its folder, and the files git changes whenever it commits, checks out or stages."""
    newest = 0.0
    try:
        newest = path.stat().st_mtime
        gitfile = path / ".git"
        if gitfile.is_file():
            text = gitfile.read_text(encoding="utf-8", errors="replace").strip()
            if text.startswith("gitdir:"):
                admin = pathlib.Path(text[len("gitdir:"):].strip())
                for n in ("HEAD", "index", "logs/HEAD"):
                    try:
                        newest = max(newest, (admin / n).stat().st_mtime)
                    except OSError:
                        continue
    except OSError:
        pass
    return newest


def old_work_copies(ctx: Ctx, dry: bool) -> dict[str, Any]:
    res = result("old-work-copies", dry)
    root = ctx.here / ".worktrees"
    if not root.is_dir() or cleanup._is_link(root):
        res["notes"].append("no .worktrees folder in the board's folder")
        return res
    if ctx.threads is None:
        res["error"] = "the board's threads can't be read: no work copy's owner is proven"
        return res
    known = _registered(ctx)
    if known is None:
        res["error"] = "git can't list the board's work copies"
        return res
    days = ctx.num("worktreeDays", WORKTREE_DAYS)
    now = ctx.host.now()
    for path in sorted(p for p in root.iterdir() if p.is_dir() or p.is_symlink()):
        item: dict[str, Any] = {"do": "remove work copy", "target": path.name}
        if not _child_of(path, root):
            leave(res, item, "a link or outside the board's folder")
            continue
        real = _real(path)
        info = known.get(real) if real is not None else None
        if info is None:
            leave(res, item, "git doesn't list it as a work copy of the board")
            continue
        if not _stale(now, _activity(path), days):
            continue
        guard = ctx.protected(str(path), info["branch"])
        owners = _owners(ctx, path, path.name, info["branch"])
        item["owner"] = next(iter(sorted(owners)), "")
        if guard:
            leave(res, item, f"protected system ({guard})")
        elif (open_t := _open_owner(ctx, owners)):
            leave(res, item, f"thread {open_t} is not done")
        elif info["locked"]:
            leave(res, item, "locked")
        elif (why := unsaved(ctx, path)):
            leave(res, item, why)
        else:
            walked = _walk(path)
            if walked is None:
                leave(res, item, "too big or not readable to check")
                continue
            size = walked[1]
            if info["branch"]:
                item["name"] = f"branch {info['branch']} stays"
            act(ctx, res, dry, {**item, "bytes": size}, _worktree_remove(ctx, path, size, root))
    return res


def _worktree_remove(ctx: Ctx, path: pathlib.Path, size: int, root: pathlib.Path | None = None) -> Callable[[], tuple[bool, int, str]]:
    def do() -> tuple[bool, int, str]:
        if not _child_of(path, root or path.parent):       # judged a while ago: still a plain child of the folder?
            return False, 0, "a link or outside the board's folder"
        code, out = _git(ctx, ctx.here, "worktree", "remove", str(path))       # never --force: git refuses what has changes
        gone = code == 0 and not path.exists()
        return gone, size if gone else 0, "" if gone else out.strip()[:300]
    return do


# ---- old-scratch ----------------------------------------------------------------------------------------------------------

def old_scratch(ctx: Ctx, dry: bool) -> dict[str, Any]:
    res = result("old-scratch", dry)
    root = ctx.here / ".scratch"
    if not root.is_dir() or cleanup._is_link(root):
        res["notes"].append("no .scratch folder in the board's folder")
        return res
    if ctx.threads is None:
        res["error"] = "the board's threads can't be read: no folder's owner is proven"
        return res
    days = ctx.num("scratchDays", SCRATCH_DAYS)
    now = ctx.host.now()
    for path in sorted(root.iterdir()):
        item: dict[str, Any] = {"do": "remove scratch", "target": path.name}
        if not _child_of(path, root):
            leave(res, item, "a link or outside the board's folder")
            continue
        walked = _walk(path) if path.is_dir() else None
        if path.is_dir() and walked is None:
            leave(res, item, "too big to check")
            continue
        newest, size, gits = (walked[0], walked[1], walked[3]) if walked else (path.stat().st_mtime, path.stat().st_size, [])
        if not _stale(now, newest, days):
            continue
        owners = _owners(ctx, path, path.name, "")   # also a folder named after its thread
        item["owner"] = next(iter(sorted(owners)), "")
        guard = ctx.protected(str(path))
        why = ""
        if guard:
            why = f"protected system ({guard})"
        elif (open_t := _open_owner(ctx, owners)):
            why = f"thread {open_t} is not done"
        else:
            for g in gits[:20]:
                got = unsaved(ctx, g)
                if got:
                    why = f"git checkout inside ({g.relative_to(path).as_posix() or '.'}): {got}"
                    break
        if why:
            leave(res, item, why)
        else:
            act(ctx, res, dry, {**item, "bytes": size}, _remover(path, root, size))
    return res


def _remover(path: pathlib.Path, root: pathlib.Path, size: int) -> Callable[[], tuple[bool, int, str]]:
    def do() -> tuple[bool, int, str]:
        ok, _, detail = _remove(path, root)
        return ok, size if ok else 0, detail
    return do


# ---- old-backups -----------------------------------------------------------------------------------------------------------

def _backups(data: pathlib.Path) -> list[pathlib.Path]:
    got: list[pathlib.Path] = []
    folder = data / "backups"
    if folder.is_dir() and not cleanup._is_link(folder):
        got.extend(folder.iterdir())
    try:
        got.extend(p for p in data.iterdir() if any(fnmatch.fnmatch(p.name, pat) for pat in BACKUP_PATTERNS))
    except OSError:
        pass
    return got


def old_backups(ctx: Ctx, dry: bool) -> dict[str, Any]:
    res = result("old-backups", dry)
    days = ctx.num("backupDays", BACKUP_DAYS)
    keep = int(ctx.num("backupsKeep", BACKUPS_KEEP))
    now = ctx.host.now()
    seen: list[tuple[float, str, pathlib.Path]] = []
    for p in _backups(ctx.data):
        try:
            if cleanup._is_link(p):                            # a link is no backup: it never takes one of the kept places
                leave(res, {"do": "remove backup", "target": p.relative_to(ctx.data).as_posix()},
                      "a link or outside the board's folder")
                continue
            walked = _walk(p) if p.is_dir() else None
            if p.is_dir() and walked is None:
                leave(res, {"do": "remove backup", "target": p.relative_to(ctx.data).as_posix()}, "too big or not readable to check")
                continue
            seen.append((walked[0] if walked else p.lstat().st_mtime, p.name, p))
        except OSError:
            continue
    seen.sort(key=lambda s: (s[0], s[1]), reverse=True)
    for rank, (newest, _name, p) in enumerate(seen):
        item: dict[str, Any] = {"do": "remove backup", "target": p.relative_to(ctx.data).as_posix()}
        if not _stale(now, newest, days):
            continue
        if rank < keep:                                   # the newest few always stay, old or not
            continue
        parent = p.parent
        real_parent = _real(parent)
        if not _child_of(p, parent) or real_parent is None or real_parent not in (_real(ctx.data), _real(ctx.data / "backups")):
            leave(res, item, "a link or outside the board's folder")
            continue
        guard = ctx.protected(str(p))
        if guard:
            leave(res, item, f"protected system ({guard})")
            continue
        size = (_walk(p) or (0, 0))[1] if p.is_dir() else p.stat().st_size
        act(ctx, res, dry, {**item, "bytes": size}, _remover(p, parent, size))
    return res


JOBS: dict[str, Callable[..., dict[str, Any]]] = {
    "old-work-copies": old_work_copies,
    "old-scratch": old_scratch,
    "old-backups": old_backups,
}
