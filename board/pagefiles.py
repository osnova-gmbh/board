"""Serve page assets from the running release. In development without a startup pin, track HEAD."""
from __future__ import annotations

import hashlib
import os
import pathlib
import shutil
import subprocess
import threading
import time

from . import selfupdate
from .core import config

REPO: pathlib.Path = config.HERE       # tests point this at a throwaway repository
HEAD_TTL = 1.0                          # seconds a looked-up HEAD id is trusted; the page asks every 4 s

_lock = threading.Lock()
_head: tuple[float, str | None] = (0.0, None)
_cache: dict[tuple[str, str], bytes] = {}
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _git(*args: str) -> subprocess.CompletedProcess[bytes] | None:
    try:
        return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, timeout=5,
                              creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None


def head() -> str | None:
    """The commit id of HEAD, or None when git can't tell."""
    global _head
    with _lock:
        at, cid = _head
        if time.monotonic() - at < HEAD_TTL:
            return cid
        r = _git("rev-parse", "--verify", "HEAD")
        if r is not None and r.returncode == 0:
            cid = r.stdout.decode().strip()
        elif not cid and (REPO / ".git").exists() and shutil.which("git"):
            raise OSError("Cannot resolve the board release")
        _head = (time.monotonic(), cid)
        return cid


def _read_disk_or_asset(rel: str) -> bytes:
    path = REPO / rel
    if path.is_file():
        return path.read_bytes()
    if REPO == config.HERE:
        return config.read_asset_bytes(rel)
    return path.read_bytes()


def read(rel: str) -> bytes:
    """Only fixed paths from the server's own table. Serialize misses so concurrent reloads share one git call."""
    if os.environ.get("BOARD_PAGE_FROM_DISK") == "1":
        return _read_disk_or_asset(rel)
    cid = selfupdate.START or head()
    if cid:
        key = (cid, rel)
        with _lock:
            if key in _cache:
                return _cache[key]
            r = _git("cat-file", "blob", f"{cid}:{rel}")
            if r is not None and r.returncode == 0:
                if len(_cache) >= 64:
                    _cache.clear()
                _cache[key] = r.stdout
                return r.stdout
            # Unpinned development servers allow new files only after git confirms their absence.
            tree = _git("ls-tree", cid, "--", rel) if r is not None and not selfupdate.START else None
            if tree is None or tree.returncode or tree.stdout:
                raise OSError(f"Cannot read {rel} at {cid}")
    return _read_disk_or_asset(rel)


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
