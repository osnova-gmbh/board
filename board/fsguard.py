"""Small filesystem guards with no board state behind them (config only): where the temp folder is, whether a path is
inside another or a link, whether this board is a test board (its data lies in the temp folder), and a removal that
also takes read-only files. board/cleanup.py (the hourly cleanup) builds on them; a module that only needs one of
these imports this and leaves the cleanup, and the state and peers it loads, alone."""
from __future__ import annotations

import os
import pathlib
import re
import shutil
import tempfile
from typing import Any

from .core import config


def temp_root() -> pathlib.Path:
    return pathlib.Path(tempfile.gettempdir())


def inside(p: pathlib.Path, root: pathlib.Path) -> bool:
    try:
        p.relative_to(root)
        return True
    except ValueError:
        return False


def real(p: pathlib.Path) -> pathlib.Path:
    try:
        return p.resolve()
    except OSError:
        return p.absolute()


def is_link(p: pathlib.Path) -> bool:
    try:
        return p.is_symlink() or bool(getattr(p, "is_junction", lambda: False)()) or \
            (os.name == "nt" and bool(getattr(os.lstat(p), "st_file_attributes", 0) & 0x400))   # a reparse point
    except (OSError, AttributeError):
        return True                                       # can't tell: leave it


PREFIX_RE = re.compile(r"""prefix=["'](board-[A-Za-z0-9_.-]+)["']""")
MKDTEMP_TAIL = re.compile(r"[a-z0-9_]{8}")
_prefixes: list[str] = []


def owned_prefixes() -> list[str]:
    """The literal board-* prefixes of every mkdtemp/TemporaryDirectory in the board's code and its tests, longest
    first (read once)."""
    if not _prefixes:
        found = {"board-testrun-", "board-test-settings-", "board-sig-"}
        for folder in (config.HERE / "board", config.HERE / "tests", config.HERE / "scripts"):
            for f in folder.rglob("*.py") if folder.is_dir() else []:
                try:
                    found.update(PREFIX_RE.findall(f.read_text(encoding="utf-8", errors="replace")))
                except OSError:
                    continue
        _prefixes[:] = sorted(found, key=len, reverse=True)
    return _prefixes


def owned_name(name: str) -> bool:
    """A name mkdtemp gave a board folder: one of the board's prefixes, then exactly mkdtemp's 8 random characters."""
    return any(name.startswith(p) and MKDTEMP_TAIL.fullmatch(name[len(p):]) for p in owned_prefixes())


def is_test_data(data: pathlib.Path | None = None) -> bool:
    """A board whose data folder lies in the temp folder is a test board."""
    root = real(temp_root())
    target = real(data or config.DATA)
    if inside(target, root):
        return True
    # When a test session redirects TEMP to <outer_tmp>/board-testrun-XXXXXXXX mid-collection,
    # test modules imported earlier still live directly under <outer_tmp>.
    if owned_name(root.name) and inside(target, root.parent):
        return True
    return False


def _writable_again(func: Any, path: str, _exc: Any) -> None:
    """A read-only file (git marks its objects so; Windows then refuses to delete them) is made writable and removed;
    anything else that can't go is left. shutil also reports failed opens, scans and stats here (their callables take
    more than a path), so only removals are retried; an unreadable folder is made accessible and left for the caller."""
    try:
        os.chmod(path, 0o700)
        if func in (os.unlink, os.remove, os.rmdir):
            func(path)
    except OSError:
        pass


def rmtree(p: pathlib.Path) -> None:
    """shutil.rmtree that also removes read-only files (Windows). Links inside are removed, never followed."""
    shutil.rmtree(p, onerror=_writable_again)          # (onexc from Python 3.12; the board runs on 3.11)
