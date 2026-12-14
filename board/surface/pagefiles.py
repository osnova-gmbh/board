"""The page's own files (static/index.html and the rest of static/) as of the last commit, not as they are on disk right now.

The board runs from the folder it is developed in. Serving the working tree put every half-saved edit straight into
the open page (which reloads itself when the files it gets change), so work in progress flickered in and out of the
user's browser. The page is served from git HEAD instead: an edit goes live when it is committed. When git can't be
asked (no git, not a repository) or the file isn't in HEAD yet, the file on disk is served as before."""
from __future__ import annotations

import hashlib
import pathlib
import re
import subprocess
import threading
import time

from .. import config

REPO: pathlib.Path = config.HERE       # tests point this at a throwaway repository
HEAD_TTL = 1.0                          # seconds a looked-up HEAD id is trusted; the page asks every 4 s

_lock = threading.Lock()
_head: tuple[float, str | None] = (0.0, None)
_cache: dict[tuple[str, str], bytes | None] = {}
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _git(*args: str) -> subprocess.CompletedProcess[bytes] | None:
    try:
        return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, timeout=5,
                              creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None


_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_REF = re.compile(r"refs/[\w./-]+")


def _read(p: pathlib.Path) -> str:
    return p.read_text(encoding="utf-8").strip()


def head_from_files() -> str | None:
    """HEAD's commit id read from the repository's own files (HEAD, the branch's ref file or packed-refs; a worktree's
    .git file points at its folder), or None when they don't say it plainly. Starting git for it took 60 ms, and up to
    2.7 s on a busy PC (14 Dec), for every page file and the favicon once a second."""
    try:
        gd = REPO / ".git"
        if gd.is_file():                                 # a worktree: "gitdir: <its folder in the main repository>"
            txt = _read(gd)
            if not txt.startswith("gitdir:"):
                return None
            gd = pathlib.Path(txt[len("gitdir:"):].strip())
            gd = gd if gd.is_absolute() else (REPO / gd)
        h = _read(gd / "HEAD")
        if _SHA.fullmatch(h):
            return h
        ref = h[len("ref:"):].strip() if h.startswith("ref:") else ""
        if not _REF.fullmatch(ref) or ".." in ref:
            return None
        common = gd / _read(gd / "commondir") if (gd / "commondir").is_file() else gd
        for base in (gd, common):
            if (base / ref).is_file():
                v = _read(base / ref)
                return v if _SHA.fullmatch(v) else None
        if (common / "packed-refs").is_file():
            for line in _read(common / "packed-refs").splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1] == ref and _SHA.fullmatch(parts[0]):
                    return parts[0]
    except (OSError, UnicodeDecodeError):
        return None
    return None


def head() -> str | None:
    """The commit id of HEAD, or None when git can't tell."""
    global _head
    with _lock:
        at, cid = _head
        if time.monotonic() - at < HEAD_TTL:
            return cid
    cid = head_from_files()
    if cid is None:
        r = _git("rev-parse", "--verify", "HEAD")
        cid = r.stdout.decode().strip() if r is not None and r.returncode == 0 else None
    with _lock:
        _head = (time.monotonic(), cid)
    return cid


def read(rel: str) -> bytes:
    """rel is a fixed name from the server's own table ("static/index.html", "static/board.js"), never from a request."""
    cid = head()
    if cid:
        key = (cid, rel)
        with _lock:
            hit = key in _cache
            body = _cache.get(key)
        if not hit:
            r = _git("cat-file", "blob", f"{cid}:{rel}")
            body = r.stdout if r is not None and r.returncode == 0 else None
            with _lock:
                if len(_cache) > 64:
                    _cache.clear()
                _cache[key] = body
        if body is not None:
            return body
    return (REPO / rel).read_bytes()


def reset() -> None:
    global _head
    with _lock:
        _head = (0.0, None)
        _cache.clear()


FILES = ("static/index.html", "static/board.js", "static/board.css")


def signature() -> str:
    """One short id for the page's three files as served now. The page asks for it every few seconds to know when to
    reload itself, instead of downloading the files (about 240 KB) each time just to compare them."""
    h = hashlib.sha256()
    for rel in FILES:
        h.update(rel.encode())
        h.update(read(rel))
    return h.hexdigest()[:16]
