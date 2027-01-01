"""Where the board keeps its mutable state and private context: the per-user AppData folder (docs/appdata-layout.md).

Layout (root = ~/.board on Linux and macOS, %APPDATA%\\board on Windows; BOARD_APPDATA names another root):

  <root>/layout.json    marks the hybrid layout (and, after a migration, where the data came from)
  <root>/data/          board.db, runtime/, archive/, usage.jsonl, logs, locks ... (config.DATA)
  <root>/context/       index.md, master-profile.md: the private context layer (config.CONTEXT_DIR)
  <root>/profiles/      capability profiles and custom presets (config.PROFILES_DIR)
  <root>/threads/       <thread id>/ artifacts, plus by-date.json: a small date index over them (config.THREADS_DIR)

BOARD_DATA stays exactly what it was: set, it is the data folder and its context lives at <BOARD_DATA>/context (the
legacy flat layout that VPS services and the tests use). The one exception is a BOARD_DATA that points at
<root>/data of a folder carrying layout.json: that is the hybrid layout exported to child processes (hooks, the
bridge, restarts), so they find the same context, profiles and threads folders as the board.

A checkout that still has its legacy <repo>/data keeps using it until prepare() has copied it into the root: the copy
is non-destructive (the legacy folder is left in place, with a note saying where the data went), skipped while a board
still holds the legacy folder's lock, and verified (file sizes, SQLite integrity) before layout.json is written.
This module uses only the standard library: config imports it, so it imports nothing of the board's.
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

MARKER = "layout.json"                       # in the root: the hybrid layout is in use
LEGACY_NOTE = "MOVED_TO_APPDATA.txt"         # in the legacy <repo>/data after a copy: where the data went
LAYOUT_VERSION = 1
SUBDIRS = ("data", "context", "profiles", "threads")
CONTEXT_FILES = ("index.md", "master-profile.md")
DATE_INDEX = "by-date.json"
PREPARE = False                              # server.py: True before importing config, so config runs prepare()
_SKIP = frozenset({"board.lock", LEGACY_NOTE})               # never copied: the lock is per folder, the note is ours
_SQLITE_SIDECARS = ("-wal", "-shm", "-journal")              # folded into the copy by the SQLite backup API


@dataclass(frozen=True)
class Layout:
    """The folders one board uses. hybrid: the AppData layout; False: the legacy flat folder (BOARD_DATA, <repo>/data)."""
    root: pathlib.Path
    data: pathlib.Path
    context: pathlib.Path
    profiles: pathlib.Path
    threads: pathlib.Path
    hybrid: bool


def root_for(platform: str, env: Mapping[str, str], home: str) -> pathlib.PurePath:
    """The AppData root for a platform, as a pure path (tests check the Windows form on Linux and back):
    BOARD_APPDATA, else %APPDATA%\\board on Windows (<home>\\AppData\\Roaming\\board without APPDATA), else ~/.board."""
    win = platform == "win32"
    pure: type[pathlib.PurePath] = pathlib.PureWindowsPath if win else pathlib.PurePosixPath
    explicit = (env.get("BOARD_APPDATA") or "").strip()
    if explicit:
        return pure(explicit)
    if win:
        appdata = (env.get("APPDATA") or "").strip()
        return pure(appdata, "board") if appdata else pure(home, "AppData", "Roaming", "board")
    return pure(home, ".board")


def default_root(env: Mapping[str, str] | None = None, platform: str | None = None) -> pathlib.Path:
    """This machine's AppData root (see root_for)."""
    env = os.environ if env is None else env
    home = (env.get("USERPROFILE") if sys.platform == "win32" else env.get("HOME")) or str(pathlib.Path.home())
    return pathlib.Path(root_for(sys.platform if platform is None else platform, env, home))


def hybrid(root: pathlib.Path) -> Layout:
    return Layout(root=root, data=root / "data", context=root / "context", profiles=root / "profiles",
                  threads=root / "threads", hybrid=True)


def flat(data: pathlib.Path) -> Layout:
    """The legacy layout: everything under one data folder, context at <data>/context."""
    return Layout(root=data, data=data, context=data / "context", profiles=data / "profiles",
                  threads=data / "threads", hybrid=False)


def is_hybrid_root(root: pathlib.Path) -> bool:
    try:
        return (root / MARKER).is_file()
    except OSError:
        return False


def _has_content(folder: pathlib.Path) -> bool:
    try:
        return folder.is_dir() and any(p.name not in _SKIP for p in folder.iterdir())
    except OSError:
        return True                                  # can't look: treat as holding data, so it is never skipped over


def resolve(repo: pathlib.Path, env: Mapping[str, str] | None = None, *,
            packaged_data: pathlib.Path | None = None) -> Layout:
    """The layout this process uses, without changing anything on disk.

    BOARD_DATA set: that folder (hybrid only when it is <root>/data of a marked root). A packaged install without
    BOARD_DATA: packaged_data, as before. A checkout: the AppData root once it is marked or when there is no legacy
    <repo>/data with content; else the legacy folder, until prepare() has copied it."""
    env = os.environ if env is None else env
    explicit = (env.get("BOARD_DATA") or "").strip()
    if explicit:
        data = pathlib.Path(explicit)
        if data.name == "data" and is_hybrid_root(data.parent):
            return hybrid(data.parent)
        return flat(data)
    if packaged_data is not None:
        return flat(packaged_data)
    root = default_root(env)
    legacy = repo / "data"
    if is_hybrid_root(root) or not _has_content(legacy):
        return hybrid(root)
    return flat(legacy)


def checkout_data(folder: pathlib.Path, env: Mapping[str, str] | None = None) -> pathlib.Path:
    """The data folder a board started from this checkout uses: its .env's BOARD_DATA is not read here (a configured
    board's .env already guards it in cleanup); the AppData root's data when the root was migrated from this very
    checkout, else <folder>/data."""
    root = default_root(env)
    info = read_marker(root)
    src = str(info.get("migrated_from") or "")
    try:
        if src and pathlib.Path(src).resolve() == (folder / "data").resolve():
            return root / "data"
    except OSError:
        pass
    return folder / "data"


def read_marker(root: pathlib.Path) -> dict[str, Any]:
    try:
        out = json.loads((root / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return out if isinstance(out, dict) else {}


def _write_json(path: pathlib.Path, value: Any) -> None:
    """Atomic: a temp file in the same folder, then os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def ensure(layout: Layout) -> Layout:
    """Create the layout's folders (first run). A hybrid root also gets its layout.json, once."""
    folders = (layout.data, layout.context) + ((layout.profiles, layout.threads) if layout.hybrid else ())
    for folder in folders:
        folder.mkdir(parents=True, exist_ok=True)
    if layout.hybrid and not is_hybrid_root(layout.root):
        _write_json(layout.root / MARKER, {"layout": LAYOUT_VERSION, "created": _now()})
    return layout


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def legacy_locked(folder: pathlib.Path) -> bool:
    """A board still runs on the legacy folder: its board.lock is held (board/app.py lock_data). Never creates it."""
    lock = folder / "board.lock"
    if not lock.is_file():
        return False
    try:
        f = open(lock, "r+", encoding="utf-8")
    except OSError:
        return True
    try:
        if sys.platform == "win32":
            import msvcrt
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        return False
    finally:
        f.close()


def _is_sqlite(path: pathlib.Path) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def _copy_sqlite(src: pathlib.Path, dst: pathlib.Path) -> None:
    """A consistent copy through SQLite's backup API (its WAL folded in), checked with integrity_check."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    s = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True)
    d = sqlite3.connect(str(dst))
    try:
        s.backup(d)
        ok = d.execute("PRAGMA integrity_check").fetchone()
    finally:
        d.close()
        s.close()
    if not ok or ok[0] != "ok":
        raise OSError(f"the copy of {src.name} failed SQLite's integrity check")


def _target(rel: pathlib.PurePath, root: pathlib.Path) -> pathlib.Path:
    """Where one legacy file goes: context/* to <root>/context, profiles/* and threads/* to their folders, the rest
    to <root>/data."""
    first = rel.parts[0]
    if first in ("context", "profiles", "threads") and len(rel.parts) > 1:
        return root.joinpath(first, *rel.parts[1:])
    return root.joinpath("data", *rel.parts)


def _plan(legacy: pathlib.Path) -> list[pathlib.Path]:
    files = []
    for dirpath, dirnames, filenames in os.walk(legacy):
        dirnames[:] = sorted(d for d in dirnames if not os.path.islink(os.path.join(dirpath, d)))
        for name in sorted(filenames):
            p = pathlib.Path(dirpath, name)
            if p.is_symlink() or (p.parent == legacy and name in _SKIP):
                continue
            if name.endswith(_SQLITE_SIDECARS) and _is_sqlite(p.with_name(name.rsplit("-", 1)[0])):
                continue
            files.append(p)
    return files


def migrate(legacy: pathlib.Path, root: pathlib.Path) -> dict[str, Any]:
    """Copy the legacy flat folder into the hybrid root, verify, then mark both sides. The legacy folder is never
    deleted or changed beyond the note. {"migrated": bool, "reason" | "files": ...}"""
    if is_hybrid_root(root):
        return {"migrated": False, "reason": "already-migrated"}
    if not _has_content(legacy):
        return {"migrated": False, "reason": "no-legacy-data"}
    if legacy_locked(legacy):
        return {"migrated": False, "reason": "legacy-in-use"}
    try:
        if root.resolve() == legacy.resolve() or legacy.resolve() in root.resolve().parents:
            return {"migrated": False, "reason": "root-inside-legacy"}
    except OSError:
        pass
    if _has_content(root / "data"):
        return {"migrated": False, "reason": "root-not-empty"}   # never merge into data someone else put there
    copied = []
    for src in _plan(legacy):
        rel = src.relative_to(legacy)
        dst = _target(rel, root)
        if _is_sqlite(src):
            _copy_sqlite(src, dst)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            if dst.stat().st_size != src.stat().st_size:
                raise OSError(f"the copy of {rel.as_posix()} is incomplete")
        copied.append(rel.as_posix())
    ensure(hybrid(root))
    _write_json(root / MARKER, {"layout": LAYOUT_VERSION, "created": _now(), "migrated_from": str(legacy),
                                "files": len(copied)})
    try:
        (legacy / LEGACY_NOTE).write_text(
            f"The board copied this folder to {root} on {_now()} and runs from there now.\n"
            "Nothing here was deleted. Once the board works from the new folder, this one may be removed.\n"
            "To keep using this folder instead, set BOARD_DATA to it.\n", encoding="utf-8")
    except OSError:
        pass
    return {"migrated": True, "files": copied}


def prepare(repo: pathlib.Path, env: Mapping[str, str] | None = None, *,
            packaged_data: pathlib.Path | None = None) -> Layout:
    """First run for a checkout without BOARD_DATA: copy a legacy <repo>/data into the AppData root when it is safe,
    then create the layout's folders. Returns the layout to use; with BOARD_DATA set or for a packaged install
    (packaged_data) nothing is copied."""
    env = os.environ if env is None else env
    if not (env.get("BOARD_DATA") or "").strip() and packaged_data is None:
        root = default_root(env)
        legacy = repo / "data"
        if not is_hybrid_root(root) and _has_content(legacy):
            try:
                result = migrate(legacy, root)
            except (OSError, sqlite3.Error) as ex:
                result = {"migrated": False, "reason": f"copy failed: {type(ex).__name__}: {ex}"}
            if result.get("migrated"):
                print(f"board: copied the data folder {legacy} to {root} (the old folder is kept)", flush=True)
            elif result.get("reason") not in ("already-migrated", "no-legacy-data"):
                print(f"board: keeps using {legacy} for now ({result.get('reason')})", flush=True)
    layout = resolve(repo, env, packaged_data=packaged_data)
    if layout.hybrid:                    # a flat folder (BOARD_DATA, legacy data/) is made by the board as before
        try:
            ensure(layout)
        except OSError:
            pass
    return layout


# ----- threads/: UUID-keyed artifact folders plus a small date index -----

def thread_dir(threads: pathlib.Path, tid: str) -> pathlib.Path:
    """<threads>/<tid>: tid must be one path segment (a UUID or the board's own thread id)."""
    if not tid or tid in (".", "..") or any(c in tid for c in "/\\:") or tid != tid.strip():
        raise ValueError(f"invalid thread id: {tid!r}")
    return threads / tid


def read_date_index(threads: pathlib.Path) -> dict[str, list[str]]:
    try:
        raw = json.loads((threads / DATE_INDEX).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: [str(x) for x in v] for k, v in raw.items() if isinstance(k, str) and isinstance(v, list)}


def _day(when: float | datetime.date | str | None) -> str:
    if when is None:
        return datetime.datetime.now(datetime.UTC).date().isoformat()
    if isinstance(when, str):
        return datetime.date.fromisoformat(when[:10]).isoformat()
    if isinstance(when, datetime.datetime):
        return when.astimezone(datetime.UTC).date().isoformat()
    if isinstance(when, datetime.date):
        return when.isoformat()
    return datetime.datetime.fromtimestamp(float(when), datetime.UTC).date().isoformat()


def record_thread(threads: pathlib.Path, tid: str, when: float | datetime.date | str | None = None) -> pathlib.Path:
    """Create <threads>/<tid>/ and list it under its UTC day in by-date.json (idempotent). The folder name never
    changes; the index is what makes "what ran on 2027-01-01" one file read instead of a walk."""
    folder = thread_dir(threads, tid)
    folder.mkdir(parents=True, exist_ok=True)
    day = _day(when)
    index = read_date_index(threads)
    if tid not in index.get(day, []):
        index.setdefault(day, []).append(tid)
        _write_json(threads / DATE_INDEX, dict(sorted(index.items())))
    return folder


def threads_between(threads: pathlib.Path, start: str, end: str | None = None) -> list[str]:
    """Thread ids recorded on days start..end (ISO dates, inclusive), oldest day first."""
    lo, hi = _day(start), _day(end or start)
    out: list[str] = []
    for day, tids in sorted(read_date_index(threads).items()):
        if lo <= day <= hi:
            out.extend(t for t in tids if t not in out)
    return out


def rebuild_date_index(threads: pathlib.Path) -> dict[str, list[str]]:
    """Rebuild by-date.json from the folders' modification times (the index lost or edited by hand)."""
    index: dict[str, list[str]] = {}
    try:
        entries = sorted(p for p in threads.iterdir() if p.is_dir())
    except OSError:
        entries = []
    for p in entries:
        index.setdefault(_day(p.stat().st_mtime), []).append(p.name)
    _write_json(threads / DATE_INDEX, dict(sorted(index.items())))
    return index
