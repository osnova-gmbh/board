"""Fingerprint the board running the agent, independently of the agent's working folder."""
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
from collections.abc import Iterable
from typing import Any

from .core import config

LEDGER = config.DATA / "generations.jsonl"
_NO_RESTART = ("static/", "docs/", "tests/", ".github/", ".worktrees/", "data/", "board-data/")
_SKIP_DIRS = frozenset({".venv", ".git", "node_modules", "__pycache__", "board-data", "data"})
_LOCAL_FILES = frozenset({"policy.json", "board-settings.json", "authority.md", "data"})
_NON_PORTABLE_KNOBS = frozenset({
    "BOARD_DATA",
    "BOARD_PORT",
    "BOARD_SETTINGS",
    "BOARD_AUTHORITY",
    "BOARD_POLICY",
    "BOARD_SESSION",
    "BOARD_SESSION_FILE",
    "BOARD_NAME",
    "BOARD_EXP_ID",
    "BOARD_EXP_ARM",
    "BOARD_DOTENV",
    "BOARD_CLAUDE",
    "BOARD_CODEX",
    "BOARD_PI",
    "BOARD_AGY",
    "BOARD_PI_GATE",
    "BOARD_FIXTURE_AGENT_CMD",
    "BOARD_FLEET_SSH",
})
_NON_PORTABLE_KNOB_PREFIXES = ("BOARD_RUN_",)
_PORTABLE_ENV_KEYS = (
    "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
    "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE",
    "DISABLE_AUTO_COMPACT",
    "DISABLE_COMPACT",
)
_METADATA_KEYS = frozenset({"gen", "at", "exp", "arm", "board"})
_lock = threading.Lock()
_last = ""
_last_sig: tuple[Any, ...] | None = None


def _git(*args: str) -> str | None:
    try:
        return subprocess.check_output(["git", *config.GIT_SAFE, *args], cwd=config.HERE,
                                       stderr=subprocess.DEVNULL, timeout=3).decode(errors="replace").strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _behaviour_hash(root: pathlib.Path) -> str:
    """Hash behaviour-affecting source files once at startup (excludes static/docs/tests/.github/data)."""
    h = hashlib.sha256()
    if not root.is_dir():
        return h.hexdigest()
    files: list[pathlib.Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = pathlib.Path(dirpath)
        at_root = here == root
        # Prune before descending: a local .venv holds thousands of files that are not the board's behaviour.
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS or (d == "data" and not at_root)]
        for name in filenames:
            path = here / name
            rel = path.relative_to(root).as_posix()
            if at_root and name in _LOCAL_FILES:
                continue  # per-install settings, policy and authority are fingerprinted on their own
            if rel.startswith(_NO_RESTART) or rel.endswith((".pyc", ".md")):
                continue
            if path.suffix in (".py", ".json", ".yaml", ".yml", ".toml", ".sh", ".ps1") and path.is_file():
                files.append(path)
    for path in sorted(files):
        rel = path.relative_to(root).as_posix()
        try:
            h.update(rel.encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
        except OSError:
            continue
    return h.hexdigest()


def _file_hash(path: pathlib.Path) -> str | None:
    try:
        return _sha256_bytes(path.read_bytes()) if path.is_file() else None
    except OSError:
        return None


def _dir_hash(dirs: Iterable[pathlib.Path]) -> str | None:
    h = hashlib.sha256()
    saw = False
    for base in sorted({p.resolve() for p in dirs if p.is_dir()}):
        for path in sorted(base.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                try:
                    h.update(path.relative_to(base).as_posix().encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
                    saw = True
                except OSError:
                    continue
    return h.hexdigest() if saw else None


def _strip_about(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_about(v) for k, v in value.items() if not str(k).startswith("_about")}
    if isinstance(value, list):
        return [_strip_about(v) for v in value]
    return value


def _settings_hash() -> str:
    cleaned = _strip_about(config.settings())
    return _sha256_bytes(json.dumps(cleaned, sort_keys=True, separators=(",", ":")).encode())


def _knobs() -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in sorted(os.environ.items()):
        if k in _NON_PORTABLE_KNOBS or k.startswith(_NON_PORTABLE_KNOB_PREFIXES):
            continue
        if (k.startswith("BOARD_") and not any(tok in k for tok in ("TOKEN", "SECRET", "KEY", "PASS", "DIR", "PATH", "HOME", "FILE"))) or k in _PORTABLE_ENV_KEYS:
            out[k] = v
    return out


def _plugin_digest() -> str | None:
    raw = os.environ.get("BOARD_PLUGIN_DIRS", "").strip()
    if not raw:
        return None
    dirs = [pathlib.Path(p) for p in raw.split(os.pathsep) if p.strip()]
    return _dir_hash(dirs)


def _mtime(path: pathlib.Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _watch_sig() -> tuple[Any, ...]:
    from . import policy
    return (
        _mtime(config.SETTINGS_FILE),
        _mtime(config.AUTHORITY_FILE),
        _mtime(policy.policy_file()) if hasattr(policy, "policy_file") else None,
        tuple(sorted(_knobs().items())),
        os.environ.get("BOARD_EXP_ID") or None,
        os.environ.get("BOARD_EXP_ARM") or None,
        os.environ.get("BOARD_NAME") or None,
        os.environ.get("BOARD_PLUGIN_DIRS") or None,
    )


# The Python modules running in this process belong to the checkout at startup.
# A later pull does not reload them. Never launch Git in an agent's startup path.
_COMMIT = _git("rev-parse", "HEAD")
_STATUS = _git("status", "--porcelain")
_DIRTY = None if _STATUS is None else bool(_STATUS)
_BEHAVIOUR_HASH = _behaviour_hash(config.HERE)
_STATS_HASH = _file_hash(config.HERE / "board" / "stats.py")


_REVIEW_SKILLS = ("audit-security", "review-work", "eval-architect", "critique-plan")


def _review_skills_verified() -> bool:
    """Check review SKILL.md readability without importing the orchestration plugin during core-layer startup."""
    rev = sys.modules.get("board.plugins.core.orchestration.reviews")
    if rev is not None and hasattr(rev, "REVIEWS") and hasattr(rev, "skill_path"):
        return all(_readable(rev.skill_path(k)) for k in rev.REVIEWS)
    base = pathlib.Path.home() / ".agents" / "skills"
    return all(_readable(base / name / "SKILL.md") for name in _REVIEW_SKILLS)


def fingerprint() -> dict[str, Any]:
    from . import policy

    prompts = hashlib.sha256()
    root = config.HERE / "prompts"
    if root.is_dir():
        for path in sorted(root.rglob("*")):
            if path.is_file():
                prompts.update(path.relative_to(root).as_posix().encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    authority = _sha256_bytes(config.authority_text().encode("utf-8"))
    # Portable comparison facts exclude exp/arm/board/paths/timestamps so two arms or hosts match cleanly.
    facts: dict[str, Any] = {
        "commit": _COMMIT,
        "dirty": _DIRTY,
        "behaviour_hash": _BEHAVIOUR_HASH,
        "prompts_hash": prompts.hexdigest(),
        "policy_sig": policy.signature(),
        "authority_hash": authority,
        "settings_hash": _settings_hash(),
        "stats_hash": _STATS_HASH,
        "knobs": _knobs(),
        "plugin_digest": _plugin_digest(),
        "skills_verified": _review_skills_verified(),
    }
    gen = hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()
    meta: dict[str, Any] = {}
    if exp := os.environ.get("BOARD_EXP_ID"):
        meta["exp"] = exp
    if arm := os.environ.get("BOARD_EXP_ARM"):
        meta["arm"] = arm
    if board := os.environ.get("BOARD_NAME"):
        meta["board"] = board
    return {"gen": gen, **facts, **meta}


def _readable(path: pathlib.Path) -> bool:
    try:
        return bool(path.read_text(encoding="utf-8").strip())
    except (OSError, UnicodeError):
        return False


def compare_parts(gen_a: dict[str, Any], gen_b: dict[str, Any], *, ignore: Iterable[str] = ()) -> list[str]:
    """Return fingerprint keys that differ between two generations, excluding metadata and declared factor keys."""
    skip = _METADATA_KEYS | set(ignore)
    keys = (set(gen_a) | set(gen_b)) - skip
    return sorted(k for k in keys if gen_a.get(k) != gen_b.get(k))


def current() -> str:
    """Return the active generation id, refreshing lazily if settings, policy, authority, or knobs changed."""
    global _last_sig
    sig = _watch_sig()
    if _last and _last_sig == sig:
        return _last
    return record(sig)


def record(sig: tuple[Any, ...] | None = None) -> str:
    """Append on transitions. A timestamp never participates in the hash."""
    global _last, _last_sig
    row = fingerprint()
    now_sig = _watch_sig() if sig is None else sig
    with _lock:
        if row["gen"] != _last:
            LEDGER.parent.mkdir(parents=True, exist_ok=True)
            with LEDGER.open("a", encoding="utf-8") as out:
                out.write(json.dumps({**row, "at": time.time()}) + "\n")
            _last = row["gen"]
        _last_sig = now_sig
        return _last
