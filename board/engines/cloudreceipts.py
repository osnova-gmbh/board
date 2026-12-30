"""Cloud receipt files: the pure part of the cloud-request guard (board/cloudturns.py keeps the board.db claims, the
reasons and the abandon flow). The wording a relay recognises or writes, the hashed names a guard, a collected
receipt and an abandoned-run archive go by, and the link check every legacy receipt path passes. Standard library only,
no board imports, so a runner started with `python -I` can use it without loading the board's settings or store."""
from __future__ import annotations

import hashlib
import os
import pathlib
import re

CHECK = re.compile(r"Check Cloud thread ([A-Za-z0-9-]+) \(message ([A-Za-z0-9-]+)\)")
NO_SESSION = "Cloud launch interrupted: no session ID received. Submission remains blocked pending verified recovery."
WAIT = ("Cloud request unresolved: the remote turn may still be running. "
        "Submission is blocked until a supported observer verifies a matching remote result.")

FULL_RECEIPT_KEEP_S = 30 * 86400
COMPACT_BATCH = 500
HEX64 = re.compile(r"[0-9a-f]{64}")
HASH_PAIR = re.compile(r"^([0-9a-f]{64})-([0-9a-f]{64})(?:-[0-9]+)?$")
REQUESTS_DIR = "cloud-requests"


def digest(value: str) -> str:
    """The sha256 hex a thread, message or run id is stored under: no id appears in a receipt's name."""
    return hashlib.sha256(value.encode()).hexdigest()


def guard_path(data: os.PathLike[str] | str, tid: str) -> pathlib.Path:
    """The per-thread guard identity under a data folder (and its legacy disk path, for migration only)."""
    return pathlib.Path(data) / REQUESTS_DIR / digest(tid)


def collected(path: pathlib.Path, message: str) -> pathlib.Path:
    """Legacy disk collected-receipt path (used for migration and key derivation)."""
    return path.parent / "collected" / (path.name + "-" + digest(message) + ".json")


def abandoned_run(path: pathlib.Path, run: str) -> pathlib.Path:
    """Legacy disk abandoned-run archive path (used for migration and key derivation)."""
    return path.parent / "abandoned" / (path.name + "-" + digest(run))


def linked(path: pathlib.Path) -> bool:
    """True for a symlink, a Windows junction or reparse point, or a path that cannot be read: never trusted."""
    try:
        return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)()) or bool(
            getattr(path.lstat(), "st_file_attributes", 0) & 0x400)
    except OSError:
        return True


def check_ids(text: str) -> tuple[str, str] | None:
    """(cloud session, client message) from the CLI's "Check Cloud thread ... (message ...)" notice, or None."""
    match = CHECK.search(text or "")
    return (match[1], match[2]) if match else None
