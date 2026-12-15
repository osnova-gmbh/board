"""Fingerprint the board running the agent, independently of the agent's working folder."""
import hashlib
import json
import pathlib
import subprocess
import threading
import time
from typing import Any

from . import config

LEDGER = config.DATA / "generations.jsonl"
_lock = threading.Lock()
_last = ""


def _git(*args: str) -> str | None:
    try:
        return subprocess.check_output(["git", *config.GIT_SAFE, *args], cwd=config.HERE,
                                       stderr=subprocess.DEVNULL, timeout=3).decode(errors="replace").strip()
    except (OSError, subprocess.SubprocessError):
        return None


# The Python modules running in this process belong to the checkout at startup.
# A later pull does not reload them. Never launch Git in an agent's startup path.
_COMMIT = _git("rev-parse", "HEAD")
_STATUS = _git("status", "--porcelain")
_DIRTY = None if _STATUS is None else bool(_STATUS)


def fingerprint() -> dict[str, Any]:
    from . import policy
    from .reviews import REVIEWS, skill_path

    prompts = hashlib.sha256()
    root = config.HERE / "prompts"
    for path in sorted(root.rglob("*")):
        if path.is_file():
            prompts.update(path.relative_to(root).as_posix().encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    facts = {"commit": _COMMIT, "dirty": _DIRTY,
             "prompts_hash": prompts.hexdigest(), "policy_sig": policy.signature(),
             "skills_verified": all(_readable(skill_path(k)) for k in REVIEWS)}
    gen = hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()
    return {"gen": gen, **facts}


def _readable(path: pathlib.Path) -> bool:
    try:
        return bool(path.read_text(encoding="utf-8").strip())
    except (OSError, UnicodeError):
        return False


def record() -> str:
    """Append on transitions. A timestamp never participates in the hash."""
    global _last
    row = fingerprint()
    with _lock:
        if row["gen"] != _last:
            with LEDGER.open("a", encoding="utf-8") as out:
                out.write(json.dumps({**row, "at": time.time()}) + "\n")
            _last = row["gen"]
        return _last
