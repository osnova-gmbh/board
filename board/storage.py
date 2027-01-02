"""Bounded storage telemetry, dry-run inventory, and safety-guarded cleanup for Board-owned disk growth.

Inventories and safely prunes (when aged and bounded):
- merged, clean, unlocked, inactive Git worktrees under discovered ``.worktrees/`` folders;
- stale Board-owned ``board-*`` temporary directories (sharing ownership/safety rules with ``board/cleanup.py``);
- aged ``uat-artifacts`` and scratch run outputs;
- aged build/tool caches (``uv``, ``pnpm``, ``.pytest_cache``, ``ruff``, ``mypy``) discovered from repo roots,
  environment variables, standard OS cache directories, or ``board-settings.json`` (never hardcoded user paths);
- opt-in aged ``~/.gemini/antigravity-cli`` history (``conversations/`` and ``brain/`` only; telemetry is always
  safe and read-only, while deletion requires explicit ``storage.agy_cli_cleanup: true``).

Safety invariants (fail closed):
- Never prune an active checkout, main repo checkout, ``config.DATA``, ``config.HERE``, symlinks/junctions,
  locked worktrees, OAuth/credential files, or folders/sessions referenced by active/non-done threads.
- Never prune a worktree without verifying both ``git merge-base --is-ancestor HEAD <origin/main>`` and an empty
  ``git status --porcelain --untracked-files=all`` immediately before ``git worktree remove`` (never ``--force``).
- Never hold ``store.lock`` across subprocess or filesystem walk I/O.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterable, Mapping
from typing import Any

from . import store
from .core import config

CATEGORIES: tuple[str, ...] = ("worktrees", "temp_dirs", "artifacts", "tool_caches", "agy_cli_history")
CACHE_TOOLS: tuple[str, ...] = ("uv", "pnpm", "pytest", "ruff", "mypy")
REPO_CACHE_DIRS: tuple[tuple[str, str], ...] = (
    ("pytest", ".pytest_cache"),
    ("ruff", ".ruff_cache"),
    ("mypy", ".mypy_cache"),
)
AGY_CLI_SECTIONS: tuple[str, ...] = ("conversations", "brain")

DEFAULT_WARN_FREE_GB = 15.0
DEFAULT_CRITICAL_FREE_GB = 5.0
DEFAULT_WARN_FREE_PCT = 15.0
DEFAULT_CRITICAL_FREE_PCT = 5.0
DEFAULT_WARN_PCT_MAX_FREE_GB = 50.0
DEFAULT_CRITICAL_PCT_MAX_FREE_GB = 25.0
DEFAULT_TEMP_MIN_AGE_HOURS = 24.0
DEFAULT_WORKTREE_MIN_AGE_HOURS = 24.0
DEFAULT_ARTIFACTS_MIN_AGE_HOURS = 72.0
DEFAULT_CACHE_MIN_AGE_HOURS = 168.0
DEFAULT_AGY_CLI_CLEANUP = False
DEFAULT_AGY_CLI_MIN_AGE_DAYS = 14.0
DEFAULT_PRESSURE_MIN_AGE_HOURS = 2.0
DEFAULT_MAX_ITEMS_PER_RUN = 50
DEFAULT_MAX_DELETE_GB = 5.0
DEFAULT_SCAN_ENTRY_CAP = 25000
DEFAULT_PRESSURE_CHECK_INTERVAL_S = 300.0
DEFAULT_PRESSURE_CLEANUP_COOLDOWN_S = 900.0
DEFAULT_PRESSURE_EVENT_COOLDOWN_S = 1800.0

_CRED_TOKEN_SPLIT = re.compile(r"[^a-z0-9]+")
_CRED_EXACT_TOKENS = frozenset({
    "oauth", "cred", "creds", "credential", "credentials", "token", "tokens",
    "auth", "secret", "secrets", "apikey", "keychain", "cookie", "cookies",
    "onboarding", "account", "accounts", "login", "passwd", "password",
    "netrc",
})
_CRED_PREFIXES = ("oauth", "cred", "secret", "passwd", "apikey")
_CRED_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".kdbx", ".netrc", ".env")
_NESTED_EXACT_CRED_FILES = frozenset({
    "oauth_creds.json",
    "credentials.json",
    "google_accounts.json",
    "onboarding.json",
    "tokens.json",
    "token.json",
    "auth.json",
    "secrets.json",
    ".netrc",
    ".env",
})

_LEVEL_RANK = {"ok": 0, "warn": 1, "critical": 2}
_watch_lock = threading.Lock()
_watch_state: dict[str, Any] = {
    "lastCheck": 0.0,
    "lastCleanup": 0.0,
    "lastEvent": 0.0,
    "lastEventLevel": "ok",
    "lastPressure": None,
}


def _real(p: pathlib.Path) -> pathlib.Path:
    try:
        return p.resolve()
    except OSError:
        return p.absolute()


def _inside(p: pathlib.Path, root: pathlib.Path) -> bool:
    try:
        p.relative_to(root)
        return True
    except ValueError:
        return False


def _is_link(p: pathlib.Path) -> bool:
    try:
        return (
            p.is_symlink()
            or bool(getattr(p, "is_junction", lambda: False)())
            or (os.name == "nt" and bool(getattr(os.lstat(p), "st_file_attributes", 0) & 0x400))
        )
    except (OSError, AttributeError):
        return True


def _float_opt(raw: Mapping[str, Any], key: str, default: float, *, lo: float = 0.0, hi: float | None = None) -> float:
    val = raw.get(key)
    if val is None or isinstance(val, bool):
        return default
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if num != num or num in (float("inf"), float("-inf")):
        return default
    if num < lo:
        num = lo
    if hi is not None and num > hi:
        num = hi
    return num


def _int_opt(raw: Mapping[str, Any], key: str, default: int, *, lo: int = 1, hi: int | None = None) -> int:
    val = raw.get(key)
    if val is None or isinstance(val, bool):
        return default
    try:
        num = int(val)
    except (TypeError, ValueError):
        return default
    if num < lo:
        num = lo
    if hi is not None and num > hi:
        num = hi
    return num


def _str_list_opt(raw: Mapping[str, Any], key: str) -> list[str]:
    val = raw.get(key)
    if not isinstance(val, list):
        return []
    return [str(x).strip() for x in val if isinstance(x, str) and str(x).strip() and not config.is_unc(x)]


def _cache_paths_opt(raw: Mapping[str, Any]) -> dict[str, list[str]]:
    val = raw.get("cache_paths")
    if not isinstance(val, dict):
        return {}
    out: dict[str, list[str]] = {}
    for tool, entry in val.items():
        name = str(tool).strip().lower()
        if name not in CACHE_TOOLS:
            continue
        if isinstance(entry, str) and entry.strip() and not config.is_unc(entry):
            out[name] = [entry.strip()]
        elif isinstance(entry, list):
            clean = [str(x).strip() for x in entry if isinstance(x, str) and str(x).strip() and not config.is_unc(x)]
            if clean:
                out[name] = clean
    return out


def storage_policy(override: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Read storage cleanup and disk-pressure policy from board-settings.json plus optional overrides."""
    raw_setting = config.setting("storage", {})
    raw: dict[str, Any] = dict(raw_setting) if isinstance(raw_setting, dict) else {}
    if override:
        raw.update(dict(override))
    enabled_raw = raw.get("enabled")
    enabled = True if not isinstance(enabled_raw, bool) else enabled_raw
    if os.environ.get("BOARD_STORAGE_CLEANUP") == "0" or os.environ.get("BOARD_CLEANUP") == "0":
        enabled = False

    warn_gb = _float_opt(raw, "warn_free_gb", DEFAULT_WARN_FREE_GB, lo=0.0, hi=100000.0)
    crit_gb = _float_opt(raw, "critical_free_gb", DEFAULT_CRITICAL_FREE_GB, lo=0.0, hi=100000.0)
    if warn_gb > 0 and crit_gb > warn_gb:
        crit_gb = warn_gb

    warn_pct = _float_opt(raw, "warn_free_pct", DEFAULT_WARN_FREE_PCT, lo=0.0, hi=100.0)
    crit_pct = _float_opt(raw, "critical_free_pct", DEFAULT_CRITICAL_FREE_PCT, lo=0.0, hi=100.0)
    if warn_pct > 0 and crit_pct > warn_pct:
        crit_pct = warn_pct

    warn_pct_max_gb = _float_opt(raw, "warn_pct_max_free_gb", DEFAULT_WARN_PCT_MAX_FREE_GB, lo=0.0, hi=100000.0)
    crit_pct_max_gb = _float_opt(raw, "critical_pct_max_free_gb", DEFAULT_CRITICAL_PCT_MAX_FREE_GB, lo=0.0, hi=100000.0)
    if warn_pct_max_gb > 0 and crit_pct_max_gb > warn_pct_max_gb:
        crit_pct_max_gb = warn_pct_max_gb

    agy_cli_cleanup_raw = raw.get("agy_cli_cleanup")
    agy_cli_cleanup = agy_cli_cleanup_raw if isinstance(agy_cli_cleanup_raw, bool) else DEFAULT_AGY_CLI_CLEANUP
    agy_cli_min_age_days = _float_opt(raw, "agy_cli_min_age_days", DEFAULT_AGY_CLI_MIN_AGE_DAYS, lo=1.0, hi=3650.0)
    raw_agy_dir = raw.get("agy_cli_dir")
    agy_cli_dir = raw_agy_dir.strip() if isinstance(raw_agy_dir, str) and raw_agy_dir.strip() and not config.is_unc(raw_agy_dir) else ""

    max_delete_gb = _float_opt(raw, "max_delete_gb", DEFAULT_MAX_DELETE_GB, lo=0.01, hi=500.0)
    max_bytes_raw = raw.get("max_bytes_per_run")
    if isinstance(max_bytes_raw, int) and not isinstance(max_bytes_raw, bool) and max_bytes_raw > 0:
        max_bytes = max_bytes_raw
    else:
        max_bytes = int(max_delete_gb * (1024 ** 3))

    return {
        "enabled": enabled,
        "warn_free_gb": warn_gb,
        "critical_free_gb": crit_gb,
        "warn_free_pct": warn_pct,
        "critical_free_pct": crit_pct,
        "warn_pct_max_free_gb": warn_pct_max_gb,
        "critical_pct_max_free_gb": crit_pct_max_gb,
        "temp_min_age_hours": _float_opt(raw, "temp_min_age_hours", DEFAULT_TEMP_MIN_AGE_HOURS, lo=0.5, hi=8760.0),
        "worktree_min_age_hours": _float_opt(raw, "worktree_min_age_hours", DEFAULT_WORKTREE_MIN_AGE_HOURS, lo=0.5, hi=8760.0),
        "artifacts_min_age_hours": _float_opt(raw, "artifacts_min_age_hours", DEFAULT_ARTIFACTS_MIN_AGE_HOURS, lo=0.5, hi=8760.0),
        "cache_min_age_hours": _float_opt(raw, "cache_min_age_hours", DEFAULT_CACHE_MIN_AGE_HOURS, lo=0.5, hi=8760.0),
        "agy_cli_cleanup": agy_cli_cleanup,
        "agy_cli_min_age_days": agy_cli_min_age_days,
        "agy_cli_dir": agy_cli_dir,
        "pressure_min_age_hours": _float_opt(raw, "pressure_min_age_hours", DEFAULT_PRESSURE_MIN_AGE_HOURS, lo=0.5, hi=168.0),
        "max_items_per_run": _int_opt(raw, "max_items_per_run", DEFAULT_MAX_ITEMS_PER_RUN, lo=1, hi=500),
        "max_bytes_per_run": max_bytes,
        "max_delete_gb": max_delete_gb,
        "scan_entry_cap": _int_opt(raw, "scan_entry_cap", DEFAULT_SCAN_ENTRY_CAP, lo=100, hi=500000),
        "pressure_check_interval_s": _float_opt(raw, "pressure_check_interval_s", DEFAULT_PRESSURE_CHECK_INTERVAL_S, lo=10.0, hi=86400.0),
        "pressure_cleanup_cooldown_s": _float_opt(raw, "pressure_cleanup_cooldown_s", DEFAULT_PRESSURE_CLEANUP_COOLDOWN_S, lo=0.0, hi=86400.0),
        "pressure_event_cooldown_s": _float_opt(raw, "pressure_event_cooldown_s", DEFAULT_PRESSURE_EVENT_COOLDOWN_S, lo=0.0, hi=86400.0),
        "repo_roots": _str_list_opt(raw, "repo_roots"),
        "scratch_dirs": _str_list_opt(raw, "scratch_dirs"),
        "cache_paths": _cache_paths_opt(raw),
    }


def human(n: float) -> str:
    val = float(max(0.0, n))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{val:.0f} {unit}" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} TB"


# ---- disk pressure telemetry -----------------------------------------------------------------------------------------

def _volume_key(path: pathlib.Path) -> str:
    real = _real(path)
    if os.name == "nt":
        drive, _ = os.path.splitdrive(str(real))
        return drive.upper() or str(real)
    try:
        return f"dev:{os.stat(real).st_dev}"
    except OSError:
        return str(real)


def _pressure_level(free_bytes: int, total_bytes: int, pol: Mapping[str, Any]) -> str:
    free_gb = free_bytes / float(1024 ** 3)
    free_pct = (free_bytes * 100.0 / total_bytes) if total_bytes > 0 else 100.0
    crit_gb = float(pol["critical_free_gb"])
    crit_pct = float(pol["critical_free_pct"])
    crit_pct_max_gb = float(pol.get("critical_pct_max_free_gb", DEFAULT_CRITICAL_PCT_MAX_FREE_GB))
    warn_gb = float(pol["warn_free_gb"])
    warn_pct = float(pol["warn_free_pct"])
    warn_pct_max_gb = float(pol.get("warn_pct_max_free_gb", DEFAULT_WARN_PCT_MAX_FREE_GB))
    crit_pct_hit = crit_pct > 0 and free_pct <= crit_pct and (crit_pct_max_gb <= 0 or free_gb <= crit_pct_max_gb)
    if (crit_gb > 0 and free_gb <= crit_gb) or crit_pct_hit:
        return "critical"
    warn_pct_hit = warn_pct > 0 and free_pct <= warn_pct and (warn_pct_max_gb <= 0 or free_gb <= warn_pct_max_gb)
    if (warn_gb > 0 and free_gb <= warn_gb) or warn_pct_hit:
        return "warn"
    return "ok"


def disk_pressure(
    paths: Iterable[pathlib.Path] | None = None,
    *,
    policy: Mapping[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Measure real volume free space across Board's storage paths and classify disk pressure."""
    from . import cleanup

    pol = dict(policy) if policy is not None else storage_policy()
    candidates = list(paths) if paths is not None else [config.DATA, config.HERE, cleanup.temp_root()]
    seen_keys: set[str] = set()
    volumes: list[dict[str, Any]] = []
    worst = "ok"
    min_free: int | None = None
    min_free_pct: float | None = None

    for raw_p in candidates:
        p = pathlib.Path(raw_p)
        target = p
        while not target.exists() and target.parent != target:
            target = target.parent
        key = _volume_key(target)
        if key in seen_keys:
            continue
        try:
            du = shutil.disk_usage(target)
        except OSError:
            continue
        seen_keys.add(key)
        free_gb = round(du.free / float(1024 ** 3), 2)
        free_pct = round((du.free * 100.0 / du.total) if du.total > 0 else 100.0, 2)
        used_pct = round((du.used * 100.0 / du.total) if du.total > 0 else 0.0, 2)
        lvl = _pressure_level(du.free, du.total, pol)
        if _LEVEL_RANK[lvl] > _LEVEL_RANK[worst]:
            worst = lvl
        if min_free is None or du.free < min_free:
            min_free = du.free
        if min_free_pct is None or free_pct < min_free_pct:
            min_free_pct = free_pct
        volumes.append({
            "path": str(_real(target)),
            "mountKey": key,
            "totalBytes": du.total,
            "usedBytes": du.used,
            "freeBytes": du.free,
            "freeGb": free_gb,
            "freePct": free_pct,
            "usedPct": used_pct,
            "level": lvl,
        })

    ts = time.time() if now is None else now
    snap = {
        "level": worst,
        "volumes": volumes,
        "minFreeBytes": 0 if min_free is None else min_free,
        "minFreeGb": round((min_free or 0) / float(1024 ** 3), 2),
        "minFreePct": 0.0 if min_free_pct is None else min_free_pct,
        "thresholds": {
            "warnFreeGb": pol["warn_free_gb"],
            "criticalFreeGb": pol["critical_free_gb"],
            "warnFreePct": pol["warn_free_pct"],
            "criticalFreePct": pol["critical_free_pct"],
            "warnPctMaxFreeGb": pol.get("warn_pct_max_free_gb", DEFAULT_WARN_PCT_MAX_FREE_GB),
            "criticalPctMaxFreeGb": pol.get("critical_pct_max_free_gb", DEFAULT_CRITICAL_PCT_MAX_FREE_GB),
        },
        "checkedAt": ts,
    }
    with _watch_lock:
        _watch_state["lastPressure"] = snap
    return snap


def health_summary() -> dict[str, Any]:
    """Fast, non-sensitive disk-pressure telemetry for GET /api/health."""
    with _watch_lock:
        cached = _watch_state.get("lastPressure")
    now = time.time()
    if isinstance(cached, dict) and now - float(cached.get("checkedAt") or 0) < 60.0:
        snap = cached
    else:
        snap = disk_pressure([config.DATA], now=now)
    return {
        "level": str(snap.get("level") or "ok"),
        "freeGb": float(snap.get("minFreeGb") or 0.0),
        "freePct": float(snap.get("minFreePct") or 0.0),
    }


# ---- bounded scanning & git helpers ----------------------------------------------------------------------------------

def _is_credential_or_auth_name(name: str) -> bool:
    """True when an entry name looks like OAuth, token, key, account, or credential material."""
    low = name.strip().casefold()
    if not low:
        return True
    if low in _NESTED_EXACT_CRED_FILES or low.endswith(_CRED_SUFFIXES):
        return True
    if low == ".env" or low.startswith(".env."):
        return True
    if low.startswith("id_") and not low.endswith(".pub"):
        return True  # SSH private keys: id_rsa, id_ecdsa, id_dsa, id_*_sk, ...
    if any(marker in low for marker in ("api_key", "private_key", "id_rsa", "id_ed25519")):
        return True
    tokens = [tok for tok in _CRED_TOKEN_SPLIT.split(low) if tok]
    return any(tok in _CRED_EXACT_TOKENS or tok.startswith(_CRED_PREFIXES) for tok in tokens)


def _is_nested_credential_file(name: str) -> bool:
    """True for any credential, token, key, secret or auth name nested at any depth inside a history folder."""
    return _is_credential_or_auth_name(name)


def _scan_bounded_budget(
    path: pathlib.Path,
    max_entries: int = DEFAULT_SCAN_ENTRY_CAP,
    *,
    detect_credentials: bool = False,
) -> tuple[float, int, int, bool, bool]:
    """Return (newest_mtime, total_bytes, entries_seen, truncated, has_credential) without following symlinks."""
    try:
        st0 = path.lstat()
    except OSError:
        return time.time(), 0, 0, False, False
    if not path.is_dir() or _is_link(path):
        size = st0.st_size if path.is_file() else 0
        has_cred = detect_credentials and _is_nested_credential_file(path.name)
        return st0.st_mtime, size, 0, False, has_cred
    if max_entries <= 0:
        return st0.st_mtime, 0, 0, True, False

    newest = st0.st_mtime
    total = 0
    seen = 0
    has_cred = False
    unreadable = False
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    seen += 1
                    if seen > max_entries:
                        return newest, total, max_entries, True, has_cred
                    if detect_credentials and _is_nested_credential_file(entry.name):
                        has_cred = True
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    newest = max(newest, st.st_mtime)
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                        is_file = entry.is_file(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_file:
                        total += st.st_size
                    elif is_dir:
                        ep = pathlib.Path(entry.path)
                        if not _is_link(ep):
                            stack.append(ep)
        except OSError:
            unreadable = True       # contents unknown (could hold newer or credential files): fail closed
            continue
    return newest, total, seen, unreadable, has_cred


def _scan_bounded(path: pathlib.Path, max_entries: int = DEFAULT_SCAN_ENTRY_CAP) -> tuple[float, int, bool]:
    """Return (newest_mtime, total_bytes, truncated) without following symlinks."""
    newest, total, _, truncated, _ = _scan_bounded_budget(path, max_entries=max_entries)
    return newest, total, truncated


def _git(cwd: pathlib.Path, *args: str, timeout: float = 15.0) -> subprocess.CompletedProcess[bytes]:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    return subprocess.run(
        ["git", "-C", str(cwd), *config.GIT_SAFE, *args],
        capture_output=True,
        timeout=timeout,
        env=env,
        creationflags=config.NO_WINDOW if os.name == "nt" else 0,
    )


def _git_text(cwd: pathlib.Path, *args: str, timeout: float = 15.0) -> tuple[int, str]:
    try:
        r = _git(cwd, *args, timeout=timeout)
        out = r.stdout.decode("utf-8", errors="replace").strip()
        return r.returncode, out
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def _git_toplevel(path: pathlib.Path) -> pathlib.Path | None:
    if config.is_unc(str(path)) or not path.exists() or _is_link(path):
        return None
    rc, top = _git_text(path, "rev-parse", "--show-toplevel", timeout=10.0)
    if rc != 0 or not top:
        return None
    rp = _real(pathlib.Path(top))
    if rp.parent.name == ".worktrees":
        return _real(rp.parent.parent)
    return rp


def _is_git_repo_dir(path: pathlib.Path) -> bool:
    try:
        return path.is_dir() and not _is_link(path) and (path / ".git").exists()
    except OSError:
        return False


def _contains_git(path: pathlib.Path) -> bool:
    """True when path itself or a direct child contains a .git marker (fail closed on error)."""
    try:
        if (path / ".git").exists():
            return True
    except OSError:
        return True
    return False


def _is_filesystem_root(path: pathlib.Path) -> bool:
    rp = _real(path)
    return rp.parent == rp


def _active_thread_snapshot(state: Mapping[str, Any] | None = None) -> dict[str, Any]:
    if state is not None:
        return {"threads": dict(state.get("threads") or {})}
    with store.lock:
        return json.loads(json.dumps({"threads": store.state.get("threads") or {}}))


def _active_thread_refs(state: Mapping[str, Any]) -> tuple[set[str], list[pathlib.Path], str]:
    """Return (active_thread_ids_lower, active_paths, normalized_in_use_text)."""
    from . import cleanup, runs

    active_ids: set[str] = set()
    active_paths: list[pathlib.Path] = []
    for tid, t in (state.get("threads") or {}).items():
        if not isinstance(t, dict):
            continue
        is_active = (
            t.get("status") != "done"
            or t.get("run") == "running"
            or tid in store.procs
            or tid in runs._starting
        )
        if not is_active:
            continue
        active_ids.add(str(tid).casefold())
        for raw_path in (t.get("cwd"), (t.get("localWorktree") or {}).get("path"), t.get("steerDir")):
            if isinstance(raw_path, str) and raw_path.strip() and not config.is_unc(raw_path):
                active_paths.append(_real(pathlib.Path(raw_path)))
    used_text = cleanup.in_use(dict(state)).replace("\\", "/").casefold()
    return active_ids, active_paths, used_text


def _agy_candidate_ids(name: str) -> set[str]:
    """Extract normalized session/conversation/brain ID candidates from a filename or folder name."""
    out: set[str] = set()
    clean = name.strip()
    if not clean:
        return out
    out.add(clean.casefold())
    stem = pathlib.Path(clean).stem.strip()
    if stem:
        out.add(stem.casefold())
    head = clean.split(".", 1)[0].strip()
    if head:
        out.add(head.casefold())
    return out


def _active_agy_session_ids(state: Mapping[str, Any]) -> set[str]:
    """Collect normalized conversation/brain IDs referenced by any non-done or running thread."""
    from . import runs

    sids: set[str] = set()
    for tid, t in (state.get("threads") or {}).items():
        if not isinstance(t, dict):
            continue
        is_active = (
            t.get("status") != "done"
            or t.get("run") == "running"
            or tid in store.procs
            or tid in runs._starting
        )
        if not is_active:
            continue
        for key in ("agy_sid", "cloudSid", "sessionId", "conversationId", "brainId"):
            raw_val = t.get(key)
            if not isinstance(raw_val, str):
                continue
            val = raw_val.strip()
            if not val:
                continue
            sids.add(val.casefold())
            if "/" in val:
                tail = val.rsplit("/", 1)[-1].strip()
                if tail:
                    sids.add(tail.casefold())
    return sids


def _agy_entry_in_use(
    rp: pathlib.Path,
    name: str,
    active_sids: set[str],
    active_paths: list[pathlib.Path],
    used_text: str,
) -> bool:
    """True when an Antigravity CLI conversation/brain entry is referenced by any active/non-done thread."""
    cand_ids = _agy_candidate_ids(name)
    if cand_ids & active_sids:
        return True
    if any(ap == rp or _inside(ap, rp) or _inside(rp, ap) for ap in active_paths):
        return True
    if rp.as_posix().casefold() in used_text:
        return True
    return any(len(cid) >= 8 and cid in used_text for cid in cand_ids)


def _path_protected_from_removal(
    path: pathlib.Path,
    *,
    allow_inside_here: bool = False,
    allow_data_scratch: bool = False,
) -> str:
    """Return reason why path must never be removed, or '' if safe from core protection checks."""
    if _is_link(path):
        return "symlink or junction"
    rp = _real(path)
    if _is_filesystem_root(rp):
        return "filesystem root"
    real_data = _real(config.DATA)
    real_here = _real(config.HERE)
    if rp == real_data or _inside(real_data, rp):
        return "protected data path"
    if _inside(rp, real_data):
        scratch = _real(real_data / "scratch")
        if not (allow_data_scratch and rp != scratch and _inside(rp, scratch)):
            return "protected data path"
    if rp == real_here or _inside(real_here, rp):
        return "active board checkout"
    if not allow_inside_here and _inside(rp, real_here):
        return "inside board checkout"
    try:
        cwd = _real(pathlib.Path(os.getcwd()))
        if rp == cwd or _inside(cwd, rp):
            return "active process cwd"
    except OSError:
        return "unresolvable cwd"
    return ""


# ---- path discovery --------------------------------------------------------------------------------------------------

def discover_repo_roots(
    state: Mapping[str, Any],
    *,
    policy: Mapping[str, Any] | None = None,
    extra_roots: Iterable[pathlib.Path | str] | None = None,
) -> list[pathlib.Path]:
    """Discover Git repository roots from config.HERE, thread records, and settings (no hardcoded user dirs)."""
    pol = dict(policy) if policy is not None else storage_policy()
    raw_candidates: list[pathlib.Path] = []
    if extra_roots is not None:
        raw_candidates.extend(pathlib.Path(p) for p in extra_roots if not config.is_unc(str(p)))
    else:
        raw_candidates.append(config.HERE)
        for p_str in pol.get("repo_roots") or []:
            raw_candidates.append(pathlib.Path(p_str))
        for t in (state.get("threads") or {}).values():
            if not isinstance(t, dict):
                continue
            wt = t.get("localWorktree")
            if isinstance(wt, dict) and isinstance(wt.get("root"), str) and wt["root"].strip() and not config.is_unc(wt["root"]):
                raw_candidates.append(pathlib.Path(wt["root"]))
            cwd = t.get("cwd")
            if isinstance(cwd, str) and cwd.strip() and not config.is_unc(cwd):
                raw_candidates.append(pathlib.Path(cwd))

    seen: set[pathlib.Path] = set()
    roots: list[pathlib.Path] = []
    for cand in raw_candidates:
        if not cand.exists() or _is_link(cand):
            continue
        top = _git_toplevel(cand)
        if top is None:
            if (cand / ".worktrees").is_dir() and _is_git_repo_dir(cand):
                top = _real(cand)
            else:
                continue
        if top not in seen and _is_git_repo_dir(top):
            seen.add(top)
            roots.append(top)
    return roots


def _os_cache_bases() -> list[pathlib.Path]:
    """Standard OS user cache base directories discovered dynamically from environment / Path.home()."""
    bases: list[pathlib.Path] = []
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    if xdg and not config.is_unc(xdg):
        bases.append(pathlib.Path(xdg))
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app and not config.is_unc(local_app):
            bases.append(pathlib.Path(local_app))
        else:
            bases.append(pathlib.Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        bases.append(pathlib.Path.home() / "Library" / "Caches")
        bases.append(pathlib.Path.home() / ".cache")
    else:
        bases.append(pathlib.Path.home() / ".cache")
    out: list[pathlib.Path] = []
    seen: set[pathlib.Path] = set()
    for b in bases:
        if b.is_dir() and not _is_link(b):
            rb = _real(b)
            if rb not in seen:
                seen.add(rb)
                out.append(rb)
    return out


def discover_cache_targets(
    repo_roots: Iterable[pathlib.Path],
    *,
    policy: Mapping[str, Any] | None = None,
    explicit_cache_paths: Mapping[str, Iterable[pathlib.Path | str]] | None = None,
    include_global: bool = True,
) -> list[dict[str, Any]]:
    """Discover repo-local and global tool cache locations without hardcoded user paths."""
    pol = dict(policy) if policy is not None else storage_policy()
    targets: list[dict[str, Any]] = []
    seen: set[pathlib.Path] = set()

    def _add(tool: str, path: pathlib.Path, scope: str, repo: pathlib.Path | None = None) -> None:
        if config.is_unc(str(path)) or not path.exists() or not path.is_dir() or _is_link(path):
            return
        rp = _real(path)
        if rp in seen or _is_filesystem_root(rp):
            return
        seen.add(rp)
        targets.append({
            "tool": tool,
            "path": rp,
            "scope": scope,  # "repo" (prune dir as unit) or "shared" (prune aged entries inside dir)
            "repo": str(repo) if repo else "",
        })

    # 1. Repo-local caches (.pytest_cache, .ruff_cache, .mypy_cache)
    for repo in repo_roots:
        for tool, dirname in REPO_CACHE_DIRS:
            _add(tool, repo / dirname, "repo", repo=repo)

    # 2. Explicit overrides (from test/caller or board-settings.json)
    configured = explicit_cache_paths if explicit_cache_paths is not None else (pol.get("cache_paths") or {})
    for tool, paths in configured.items():
        tname = str(tool).strip().lower()
        if tname not in CACHE_TOOLS:
            continue
        for raw_p in paths:
            p = pathlib.Path(raw_p)
            scope = "repo" if p.name in {".pytest_cache", ".ruff_cache", ".mypy_cache"} else "shared"
            _add(tname, p, scope)

    if not include_global:
        return targets

    # 3. Environment-configured tool cache locations
    env_map: tuple[tuple[str, str], ...] = (
        ("uv", "UV_CACHE_DIR"),
        ("pnpm", "PNPM_CACHE_DIR"),
        ("ruff", "RUFF_CACHE_DIR"),
        ("mypy", "MYPY_CACHE_DIR"),
        ("pytest", "PYTEST_CACHE_DIR"),
    )
    for tool, env_key in env_map:
        raw_env = os.environ.get(env_key, "").strip()
        if raw_env and not config.is_unc(raw_env):
            _add(tool, pathlib.Path(raw_env), "shared")

    # 4. Standard OS cache directories (only if present)
    for base in _os_cache_bases():
        if sys.platform == "win32":
            _add("uv", base / "uv" / "cache", "shared")
            _add("pnpm", base / "pnpm-cache", "shared")
            _add("pnpm", base / "pnpm" / "cache", "shared")
        else:
            _add("uv", base / "uv", "shared")
            _add("pnpm", base / "pnpm", "shared")
        _add("ruff", base / "ruff", "shared")
        _add("mypy", base / "mypy", "shared")

    return targets


def discover_artifact_roots(
    repo_roots: Iterable[pathlib.Path],
    *,
    policy: Mapping[str, Any] | None = None,
    explicit_scratch_dirs: Iterable[pathlib.Path | str] | None = None,
) -> list[pathlib.Path]:
    """Discover uat-artifacts and Board scratch roots without hardcoded user paths."""
    pol = dict(policy) if policy is not None else storage_policy()
    candidates: list[pathlib.Path] = []
    if explicit_scratch_dirs is not None:
        candidates.extend(pathlib.Path(p) for p in explicit_scratch_dirs if not config.is_unc(str(p)))
    else:
        for repo in repo_roots:
            candidates.append(repo / "uat-artifacts")
            candidates.append(repo / ".scratch")
        env_uat = os.environ.get("BOARD_UAT_OUT", "").strip()
        if env_uat and not config.is_unc(env_uat):
            p_uat = pathlib.Path(env_uat)
            candidates.append(p_uat if p_uat.is_absolute() else (config.HERE / p_uat))
        candidates.append(config.DATA / "scratch")
        for s in pol.get("scratch_dirs") or []:
            candidates.append(pathlib.Path(s))

    seen: set[pathlib.Path] = set()
    out: list[pathlib.Path] = []
    real_data = _real(config.DATA)
    real_here = _real(config.HERE)
    for c in candidates:
        if not c.exists() or not c.is_dir() or _is_link(c):
            continue
        rc = _real(c)
        if rc in seen or _is_filesystem_root(rc) or rc == real_data or rc == real_here:
            continue
        if _contains_git(rc):
            continue
        seen.add(rc)
        out.append(rc)
    return out


def discover_agy_cli_root(
    *,
    policy: Mapping[str, Any] | None = None,
    explicit_dir: pathlib.Path | str | None = None,
) -> pathlib.Path | None:
    """Discover the Antigravity CLI state folder (~/.gemini/antigravity-cli) without following symlinks."""
    pol = dict(policy) if policy is not None else storage_policy()
    cand: pathlib.Path | None = None
    if explicit_dir is not None:
        raw = str(explicit_dir).strip()
        if not raw or config.is_unc(raw):
            return None
        cand = pathlib.Path(raw)
    else:
        cfg_dir = str(pol.get("agy_cli_dir") or "").strip()
        env_dir = os.environ.get("BOARD_AGY_CLI_DIR", "").strip()
        if cfg_dir and not config.is_unc(cfg_dir):
            cand = pathlib.Path(cfg_dir)
        elif env_dir and not config.is_unc(env_dir):
            cand = pathlib.Path(env_dir)
        else:
            cand = pathlib.Path.home() / ".gemini" / "antigravity-cli"

    if config.is_unc(str(cand)) or not cand.exists() or not cand.is_dir() or _is_link(cand):
        return None
    rc = _real(cand)
    if _is_filesystem_root(rc) or rc == _real(config.DATA) or rc == _real(config.HERE):
        return None
    return rc


# ---- worktree evaluation & safety checks -----------------------------------------------------------------------------

def _parse_worktree_list(raw: bytes) -> list[dict[str, Any]]:
    """Parse ``git worktree list --porcelain -z`` output."""
    out: list[dict[str, Any]] = []
    for stanza in raw.split(b"\0\0"):
        lines = [line.decode("utf-8", errors="replace") for line in stanza.split(b"\0") if line]
        if not lines or not lines[0].startswith("worktree "):
            continue
        rec: dict[str, Any] = {
            "path": _real(pathlib.Path(lines[0][len("worktree "):])),
            "head": "",
            "branch": "",
            "detached": False,
            "bare": False,
            "locked": False,
            "prunable": False,
        }
        for line in lines[1:]:
            if line.startswith("HEAD "):
                rec["head"] = line[5:].strip()
            elif line.startswith("branch "):
                rec["branch"] = line[7:].strip()
            elif line == "detached":
                rec["detached"] = True
            elif line == "bare":
                rec["bare"] = True
            elif line == "locked" or line.startswith("locked "):
                rec["locked"] = True
            elif line == "prunable" or line.startswith("prunable "):
                rec["prunable"] = True
        out.append(rec)
    return out


def _resolve_merge_target(repo_root: pathlib.Path) -> tuple[str, str]:
    """Resolve ``origin/main`` (or fallback ``origin/HEAD``). Returns (ref_name, commit_sha) or ('', '')."""
    for ref in ("refs/remotes/origin/main", "refs/remotes/origin/HEAD"):
        rc, sha = _git_text(repo_root, "rev-parse", "--verify", f"{ref}^{{commit}}", timeout=10.0)
        if rc == 0 and sha:
            return ref, sha
    return "", ""


def _worktree_safety_check(
    repo_root: pathlib.Path,
    wt_path: pathlib.Path,
    wt_meta: Mapping[str, Any] | None,
    state: Mapping[str, Any],
) -> dict[str, Any]:
    """Verify every worktree safety invariant. Fail closed on any error."""
    from . import cleanup

    real_repo = _real(repo_root)
    real_wt = _real(wt_path)
    wt_parent = _real(real_repo / ".worktrees")
    result: dict[str, Any] = {
        "safe": False,
        "reason": "",
        "active": False,
        "dirty": False,
        "merged": False,
        "locked": False,
        "branch": str((wt_meta or {}).get("branch") or ""),
        "head": str((wt_meta or {}).get("head") or ""),
        "mergeTarget": "",
    }

    if _is_link(wt_path):
        result["reason"] = "symlink or junction"
        return result
    if real_wt == real_repo or not _inside(real_wt, wt_parent) or real_wt == wt_parent:
        result["active"] = True
        result["reason"] = "not a child under .worktrees"
        return result
    prot = _path_protected_from_removal(real_wt, allow_inside_here=True)
    if prot:
        result["active"] = True
        result["reason"] = prot
        return result
    if cleanup._lock_held(real_wt):
        result["active"] = True
        result["reason"] = "board lock held"
        return result

    active_ids, active_paths, used_text = _active_thread_refs(state)
    wt_posix = real_wt.as_posix().casefold()
    wt_rel_marker = f".worktrees/{real_wt.name}".casefold()
    if (
        real_wt.name.casefold() in active_ids
        or any(ap == real_wt or _inside(ap, real_wt) for ap in active_paths)
        or wt_posix in used_text
        or wt_rel_marker in used_text
    ):
        result["active"] = True
        result["reason"] = "active thread"
        return result

    if wt_meta is None:
        result["reason"] = "unregistered worktree"
        return result
    if wt_meta.get("bare"):
        result["active"] = True
        result["reason"] = "bare worktree"
        return result
    if wt_meta.get("locked"):
        result["locked"] = True
        result["reason"] = "locked worktree"
        return result

    # 1. Verify clean working tree via `git status --porcelain --untracked-files=all`
    try:
        st_proc = _git(real_wt, "status", "--porcelain", "--untracked-files=all", timeout=15.0)
    except (OSError, subprocess.SubprocessError):
        result["dirty"] = True
        result["reason"] = "git status failed"
        return result
    if st_proc.returncode != 0:
        result["dirty"] = True
        result["reason"] = "git status failed"
        return result
    if st_proc.stdout.strip():
        result["dirty"] = True
        result["reason"] = "dirty worktree"
        return result

    # 2. Verify HEAD is an ancestor of origin/main via `git merge-base --is-ancestor`
    rc_head, head_sha = _git_text(real_wt, "rev-parse", "--verify", "HEAD^{commit}", timeout=10.0)
    if rc_head != 0 or not head_sha:
        result["reason"] = "unresolvable HEAD"
        return result
    result["head"] = head_sha

    target_ref, target_sha = _resolve_merge_target(real_repo)
    if not target_ref or not target_sha:
        result["reason"] = "missing origin/main ref"
        return result
    result["mergeTarget"] = target_ref

    try:
        mb_proc = _git(real_repo, "merge-base", "--is-ancestor", head_sha, target_sha, timeout=15.0)
    except (OSError, subprocess.SubprocessError):
        result["reason"] = "merge-base check failed"
        return result
    if mb_proc.returncode == 1:
        result["merged"] = False
        result["reason"] = "unmerged into origin/main"
        return result
    if mb_proc.returncode != 0:
        result["reason"] = "merge-base check failed"
        return result

    result["merged"] = True
    result["safe"] = True
    result["reason"] = "merged and clean"
    return result


# ---- category inventories --------------------------------------------------------------------------------------------

def _effective_min_age_s(category: str, pol: Mapping[str, Any], pressure_level: str) -> float:
    if category == "agy_cli_history":
        return float(pol["agy_cli_min_age_days"]) * 24.0 * 3600.0
    base_hours = {
        "worktrees": float(pol["worktree_min_age_hours"]),
        "temp_dirs": float(pol["temp_min_age_hours"]),
        "artifacts": float(pol["artifacts_min_age_hours"]),
        "tool_caches": float(pol["cache_min_age_hours"]),
    }[category]
    if pressure_level == "critical":
        base_hours = min(base_hours, float(pol["pressure_min_age_hours"]))
    return base_hours * 3600.0


def _inventory_worktrees(
    repo_roots: list[pathlib.Path],
    state: Mapping[str, Any],
    now: float,
    pol: Mapping[str, Any],
    pressure_level: str,
) -> dict[str, Any]:
    min_age_s = _effective_min_age_s("worktrees", pol, pressure_level)
    cap = int(pol["scan_entry_cap"])
    items: list[dict[str, Any]] = []
    truncated = False

    for repo_root in repo_roots:
        wt_dir = repo_root / ".worktrees"
        if not wt_dir.is_dir() or _is_link(wt_dir):
            continue
        meta_by_path: dict[pathlib.Path, dict[str, Any]] = {}
        try:
            listed = _git(repo_root, "worktree", "list", "--porcelain", "-z", timeout=15.0)
            if listed.returncode == 0:
                parsed = _parse_worktree_list(listed.stdout)
                # First stanza is the primary checkout; skip it from prunable candidates.
                for rec in parsed[1:]:
                    meta_by_path[rec["path"]] = rec
        except (OSError, subprocess.SubprocessError):
            pass

        try:
            entries = sorted(os.scandir(wt_dir), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            p = pathlib.Path(entry.path)
            if not entry.is_dir(follow_symlinks=False):
                continue
            rp = _real(p)
            newest, size, trunc = _scan_bounded(p, max_entries=cap)
            truncated = truncated or trunc
            age_s = max(0.0, now - newest)
            check = _worktree_safety_check(repo_root, p, meta_by_path.get(rp), state)
            eligible = bool(check["safe"] and age_s >= min_age_s)
            reason = check["reason"] if not check["safe"] else ("eligible" if eligible else "below min age")
            items.append({
                "category": "worktrees",
                "path": str(rp),
                "name": entry.name,
                "repo": str(repo_root),
                "branch": check["branch"],
                "head": check["head"][:12],
                "mergeTarget": check["mergeTarget"],
                "bytes": size,
                "human": human(size),
                "ageHours": round(age_s / 3600.0, 2),
                "minAgeHours": round(min_age_s / 3600.0, 2),
                "active": check["active"],
                "dirty": check["dirty"],
                "merged": check["merged"],
                "locked": check["locked"],
                "eligible": eligible,
                "reason": reason,
            })

    return _summarize_category("worktrees", items, truncated=truncated, min_age_s=min_age_s)


def _inventory_temp_dirs(
    temp_root: pathlib.Path,
    state: Mapping[str, Any],
    now: float,
    pol: Mapping[str, Any],
    pressure_level: str,
    kept_by_boards: set[str] | None = None,
) -> dict[str, Any]:
    from . import cleanup

    min_age_s = _effective_min_age_s("temp_dirs", pol, pressure_level)
    cap = int(pol["scan_entry_cap"])
    used = cleanup.in_use(dict(state)).casefold()
    guard = cleanup.protected()
    real_root = _real(temp_root)
    kept = set(kept_by_boards or ())
    items: list[dict[str, Any]] = []
    truncated = False

    try:
        entries = sorted(os.scandir(temp_root), key=lambda e: e.name)
    except OSError:
        entries = []

    for entry in entries:
        if not cleanup.owned_name(entry.name):
            continue
        p = pathlib.Path(entry.path)
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        newest, size, trunc = _scan_bounded(p, max_entries=cap)
        truncated = truncated or trunc
        age_s = max(0.0, now - newest)

        reason = "eligible"
        eligible = True
        if _is_link(p):
            eligible, reason = False, "symlink or junction"
        else:
            rp = _real(p)
            if rp.parent != real_root or any(rp == g or _inside(g, rp) or _inside(rp, g) for g in guard):
                eligible, reason = False, "protected path"
            elif entry.name.casefold() in used:
                eligible, reason = False, "active thread"
            elif cleanup._lock_held(p):
                eligible, reason = False, "board lock held"
            elif str(p) in kept or any(_inside(pathlib.Path(k), p) for k in kept):
                eligible, reason = False, "running test board"
            elif age_s < min_age_s:
                eligible, reason = False, "below min age"

        items.append({
            "category": "temp_dirs",
            "path": str(p),
            "name": entry.name,
            "bytes": size,
            "human": human(size),
            "ageHours": round(age_s / 3600.0, 2),
            "minAgeHours": round(min_age_s / 3600.0, 2),
            "eligible": eligible,
            "reason": reason,
        })

    return _summarize_category("temp_dirs", items, truncated=truncated, min_age_s=min_age_s)


def _inventory_artifacts(
    artifact_roots: list[pathlib.Path],
    state: Mapping[str, Any],
    now: float,
    pol: Mapping[str, Any],
    pressure_level: str,
) -> dict[str, Any]:
    from . import cleanup

    min_age_s = _effective_min_age_s("artifacts", pol, pressure_level)
    cap = int(pol["scan_entry_cap"])
    _, active_paths, used_text = _active_thread_refs(state)
    items: list[dict[str, Any]] = []
    truncated = False

    for root in artifact_roots:
        try:
            entries = sorted(os.scandir(root), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            p = pathlib.Path(entry.path)
            newest, size, trunc = _scan_bounded(p, max_entries=cap)
            truncated = truncated or trunc
            age_s = max(0.0, now - newest)

            eligible = True
            reason = "eligible"
            if _is_link(p):
                eligible, reason = False, "symlink or junction"
            else:
                rp = _real(p)
                prot = _path_protected_from_removal(rp, allow_inside_here=True, allow_data_scratch=True)
                if rp.parent != _real(root):
                    eligible, reason = False, "outside artifact root"
                elif prot:
                    eligible, reason = False, prot
                elif _contains_git(rp):
                    eligible, reason = False, "contains git repository"
                elif cleanup._lock_held(rp):
                    eligible, reason = False, "board lock held"
                elif any(ap == rp or _inside(ap, rp) for ap in active_paths) or rp.as_posix().casefold() in used_text:
                    eligible, reason = False, "active thread"
                elif age_s < min_age_s:
                    eligible, reason = False, "below min age"

            items.append({
                "category": "artifacts",
                "root": str(root),
                "path": str(p),
                "name": entry.name,
                "bytes": size,
                "human": human(size),
                "ageHours": round(age_s / 3600.0, 2),
                "minAgeHours": round(min_age_s / 3600.0, 2),
                "eligible": eligible,
                "reason": reason,
            })

    return _summarize_category("artifacts", items, truncated=truncated, min_age_s=min_age_s)


def _inventory_tool_caches(
    cache_targets: list[dict[str, Any]],
    state: Mapping[str, Any],
    now: float,
    pol: Mapping[str, Any],
    pressure_level: str,
) -> dict[str, Any]:
    min_age_s = _effective_min_age_s("tool_caches", pol, pressure_level)
    cap = int(pol["scan_entry_cap"])
    _, active_paths, _ = _active_thread_refs(state)
    local_busy = bool(store.procs)
    items: list[dict[str, Any]] = []
    truncated = False

    for target in cache_targets:
        tool = str(target["tool"])
        root = pathlib.Path(target["path"])
        scope = str(target["scope"])
        repo_str = str(target.get("repo") or "")
        repo_path = pathlib.Path(repo_str) if repo_str else None

        if scope == "repo":
            newest, size, trunc = _scan_bounded(root, max_entries=cap)
            truncated = truncated or trunc
            age_s = max(0.0, now - newest)
            eligible = True
            reason = "eligible"
            prot = _path_protected_from_removal(root, allow_inside_here=True)
            if _is_link(root):
                eligible, reason = False, "symlink or junction"
            elif prot:
                eligible, reason = False, prot
            elif _contains_git(root):
                eligible, reason = False, "contains git repository"
            elif repo_path is not None and any(ap == repo_path or _inside(ap, repo_path) for ap in active_paths):
                eligible, reason = False, "active thread in repo"
            elif age_s < min_age_s:
                eligible, reason = False, "below min age"
            items.append({
                "category": "tool_caches",
                "tool": tool,
                "scope": scope,
                "root": str(root.parent),
                "path": str(root),
                "name": root.name,
                "bytes": size,
                "human": human(size),
                "ageHours": round(age_s / 3600.0, 2),
                "minAgeHours": round(min_age_s / 3600.0, 2),
                "eligible": eligible,
                "reason": reason,
            })
            continue

        # Shared/global cache root: scan direct children so fresh cache entries stay untouched.
        try:
            entries = sorted(os.scandir(root), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            p = pathlib.Path(entry.path)
            newest, size, trunc = _scan_bounded(p, max_entries=cap)
            truncated = truncated or trunc
            age_s = max(0.0, now - newest)
            eligible = True
            reason = "eligible"
            if _is_link(p):
                eligible, reason = False, "symlink or junction"
            else:
                rp = _real(p)
                prot = _path_protected_from_removal(rp, allow_inside_here=False)
                if prot:
                    eligible, reason = False, prot
                elif _contains_git(rp):
                    eligible, reason = False, "contains git repository"
                elif local_busy:
                    eligible, reason = False, "local run active"
                elif age_s < min_age_s:
                    eligible, reason = False, "below min age"
            items.append({
                "category": "tool_caches",
                "tool": tool,
                "scope": scope,
                "root": str(root),
                "path": str(p),
                "name": entry.name,
                "bytes": size,
                "human": human(size),
                "ageHours": round(age_s / 3600.0, 2),
                "minAgeHours": round(min_age_s / 3600.0, 2),
                "eligible": eligible,
                "reason": reason,
            })

    return _summarize_category("tool_caches", items, truncated=truncated, min_age_s=min_age_s)


def _inventory_agy_cli_history(
    agy_root: pathlib.Path | None,
    state: Mapping[str, Any],
    now: float,
    pol: Mapping[str, Any],
    pressure_level: str,
) -> dict[str, Any]:
    """Bounded dry-run telemetry and opt-in pruning candidates for ~/.gemini/antigravity-cli."""
    from . import cleanup

    min_age_s = _effective_min_age_s("agy_cli_history", pol, pressure_level)
    opt_in = bool(pol.get("agy_cli_cleanup", DEFAULT_AGY_CLI_CLEANUP))
    remaining = max(1, int(pol["scan_entry_cap"]))
    items: list[dict[str, Any]] = []
    truncated = False

    if agy_root is None or not agy_root.is_dir() or _is_link(agy_root):
        summary = _summarize_category("agy_cli_history", items, truncated=False, min_age_s=min_age_s)
        summary["optInEnabled"] = opt_in
        summary["root"] = ""
        return summary

    real_root = _real(agy_root)
    _, active_paths, used_text = _active_thread_refs(state)
    active_sids = _active_agy_session_ids(state)

    for section in AGY_CLI_SECTIONS:
        if remaining <= 0:
            truncated = True
            break
        section_dir = agy_root / section
        if not section_dir.exists() or not section_dir.is_dir() or _is_link(section_dir):
            continue
        real_section = _real(section_dir)
        if real_section.parent != real_root:
            continue
        try:
            with os.scandir(section_dir) as it:
                for entry in it:
                    if remaining <= 0:
                        truncated = True
                        break
                    remaining -= 1
                    p = pathlib.Path(entry.path)
                    is_link = _is_link(p)
                    item_trunc = False
                    has_nested_cred = False
                    if is_link:
                        try:
                            st = entry.stat(follow_symlinks=False)
                            newest, size = st.st_mtime, 0
                        except OSError:
                            newest, size = now, 0
                    else:
                        try:
                            is_dir = entry.is_dir(follow_symlinks=False)
                        except OSError:
                            is_dir = False
                        if is_dir:
                            newest, size, seen, item_trunc, has_nested_cred = _scan_bounded_budget(
                                p, max_entries=remaining, detect_credentials=True
                            )
                            remaining = max(0, remaining - seen)
                            truncated = truncated or item_trunc
                        else:
                            try:
                                st = entry.stat(follow_symlinks=False)
                                newest = st.st_mtime
                                size = st.st_size if entry.is_file(follow_symlinks=False) else 0
                            except OSError:
                                newest, size = now, 0

                    age_s = max(0.0, now - newest)
                    eligible = True
                    reason = "eligible"
                    if is_link:
                        eligible, reason = False, "symlink or junction"
                    else:
                        rp = _real(p)
                        prot = _path_protected_from_removal(rp, allow_inside_here=False)
                        if rp.parent != real_section:
                            eligible, reason = False, "outside agy cli section"
                        elif prot:
                            eligible, reason = False, prot
                        elif _contains_git(rp):
                            eligible, reason = False, "contains git repository"
                        elif cleanup._lock_held(rp):
                            eligible, reason = False, "board lock held"
                        elif entry.name.startswith("."):
                            eligible, reason = False, "hidden or dotfile"
                        elif _is_credential_or_auth_name(entry.name) or has_nested_cred:
                            eligible, reason = False, "credential or auth file"
                        elif _agy_entry_in_use(rp, entry.name, active_sids, active_paths, used_text):
                            eligible, reason = False, "active thread"
                        elif item_trunc:
                            eligible, reason = False, "scan truncated"
                        elif age_s < min_age_s:
                            eligible, reason = False, "below min age"
                        elif not opt_in:
                            eligible, reason = False, "opt-in disabled"

                    session_id = pathlib.Path(entry.name).stem if section == "conversations" else entry.name
                    items.append({
                        "category": "agy_cli_history",
                        "section": section,
                        "sessionId": session_id,
                        "root": str(real_root),
                        "sectionRoot": str(real_section),
                        "path": str(p),
                        "name": entry.name,
                        "bytes": size,
                        "human": human(size),
                        "newestMtime": newest,
                        "ageHours": round(age_s / 3600.0, 2),
                        "minAgeHours": round(min_age_s / 3600.0, 2),
                        "eligible": eligible,
                        "reason": reason,
                    })
        except OSError:
            continue

    items.sort(key=lambda i: (str(i.get("section") or ""), str(i.get("name") or "")))
    summary = _summarize_category("agy_cli_history", items, truncated=truncated, min_age_s=min_age_s)
    summary["optInEnabled"] = opt_in
    summary["root"] = str(real_root)
    return summary


def _summarize_category(
    name: str,
    items: list[dict[str, Any]],
    *,
    truncated: bool,
    min_age_s: float,
) -> dict[str, Any]:
    total_bytes = sum(int(i["bytes"]) for i in items)
    elig = [i for i in items if i["eligible"]]
    elig_bytes = sum(int(i["bytes"]) for i in elig)
    return {
        "category": name,
        "totalCount": len(items),
        "eligibleCount": len(elig),
        "skippedCount": len(items) - len(elig),
        "totalBytes": total_bytes,
        "totalHuman": human(total_bytes),
        "eligibleBytes": elig_bytes,
        "eligibleHuman": human(elig_bytes),
        "minAgeHours": round(min_age_s / 3600.0, 2),
        "truncated": truncated,
        "items": items,
    }


def _select_bounded(
    categories: Mapping[str, dict[str, Any]],
    pol: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], bool]:
    """Select eligible items oldest-first within per-run count and byte bounds."""
    all_elig: list[dict[str, Any]] = []
    for cat in CATEGORIES:
        block = categories.get(cat)
        if not block:
            continue
        for item in block["items"]:
            if item.get("eligible"):
                all_elig.append(item)
    # Oldest first, then largest first for deterministic bounded reclamation
    all_elig.sort(key=lambda i: (-float(i.get("ageHours") or 0.0), -int(i.get("bytes") or 0), str(i.get("path") or "")))
    max_items = int(pol["max_items_per_run"])
    max_bytes = int(pol["max_bytes_per_run"])
    selected: list[dict[str, Any]] = []
    running_bytes = 0
    capped = False
    for item in all_elig:
        size = int(item.get("bytes") or 0)
        if len(selected) >= max_items:
            capped = True
            break
        if selected and running_bytes + size > max_bytes:
            capped = True
            continue
        selected.append(item)
        running_bytes += size
        if running_bytes >= max_bytes and len(selected) < len(all_elig):
            capped = True
            break
    return selected, capped


def inventory(
    *,
    now: float | None = None,
    state: Mapping[str, Any] | None = None,
    temp_root: pathlib.Path | None = None,
    repo_roots: Iterable[pathlib.Path | str] | None = None,
    scratch_dirs: Iterable[pathlib.Path | str] | None = None,
    cache_paths: Mapping[str, Iterable[pathlib.Path | str]] | None = None,
    include_global_caches: bool = True,
    agy_cli_dir: pathlib.Path | str | None = None,
    categories: Iterable[str] | None = None,
    pressure_override: str | None = None,
    policy_override: Mapping[str, Any] | None = None,
    kept_by_boards: set[str] | None = None,
) -> dict[str, Any]:
    """Build a read-only dry-run storage inventory and bounded cleanup plan."""
    from . import cleanup

    ts = time.time() if now is None else now
    pol = storage_policy(policy_override)
    snap_state = _active_thread_snapshot(state)
    t_root = pathlib.Path(temp_root) if temp_root is not None else cleanup.temp_root()

    cat_filter = set(categories) if categories is not None else None
    wanted = tuple(c for c in CATEGORIES if cat_filter is None or c in cat_filter)
    pressure = disk_pressure([config.DATA, config.HERE, t_root], policy=pol, now=ts)
    eff_level = pressure_override if pressure_override in _LEVEL_RANK else str(pressure["level"])

    discovered_repos = discover_repo_roots(snap_state, policy=pol, extra_roots=repo_roots)
    discovered_artifacts = discover_artifact_roots(discovered_repos, policy=pol, explicit_scratch_dirs=scratch_dirs)
    discovered_caches = discover_cache_targets(
        discovered_repos,
        policy=pol,
        explicit_cache_paths=cache_paths,
        include_global=include_global_caches,
    )
    want_agy_discovery = (
        "agy_cli_history" in wanted
        and (
            agy_cli_dir is not None
            or bool(pol.get("agy_cli_dir"))
            or include_global_caches
            or (cat_filter is not None and "agy_cli_history" in cat_filter)
        )
    )
    discovered_agy = discover_agy_cli_root(policy=pol, explicit_dir=agy_cli_dir) if want_agy_discovery else None

    cat_reports: dict[str, dict[str, Any]] = {}
    if "worktrees" in wanted:
        cat_reports["worktrees"] = _inventory_worktrees(discovered_repos, snap_state, ts, pol, eff_level)
    if "temp_dirs" in wanted:
        kept = kept_by_boards
        if kept is None and temp_root is None:
            boards = cleanup.test_boards(snap_state, t_root)
            kept = {b["folder"] for b in boards if b.get("folder") and not b.get("stop")}
        cat_reports["temp_dirs"] = _inventory_temp_dirs(t_root, snap_state, ts, pol, eff_level, kept_by_boards=kept)
    if "artifacts" in wanted:
        cat_reports["artifacts"] = _inventory_artifacts(discovered_artifacts, snap_state, ts, pol, eff_level)
    if "tool_caches" in wanted:
        cat_reports["tool_caches"] = _inventory_tool_caches(discovered_caches, snap_state, ts, pol, eff_level)
    if "agy_cli_history" in wanted:
        cat_reports["agy_cli_history"] = _inventory_agy_cli_history(discovered_agy, snap_state, ts, pol, eff_level)

    planned, capped = _select_bounded(cat_reports, pol)
    planned_paths = {i["path"] for i in planned}
    for block in cat_reports.values():
        for item in block["items"]:
            item["planned"] = item["path"] in planned_paths

    total_bytes = sum(b["totalBytes"] for b in cat_reports.values())
    elig_bytes = sum(b["eligibleBytes"] for b in cat_reports.values())
    total_count = sum(b["totalCount"] for b in cat_reports.values())
    elig_count = sum(b["eligibleCount"] for b in cat_reports.values())
    would_free = sum(int(i["bytes"]) for i in planned)

    return {
        "dryRun": True,
        "generatedAt": store.now(),
        "pressure": {**pressure, "effectiveLevel": eff_level},
        "policy": {
            "enabled": pol["enabled"],
            "warnFreeGb": pol["warn_free_gb"],
            "criticalFreeGb": pol["critical_free_gb"],
            "warnFreePct": pol["warn_free_pct"],
            "criticalFreePct": pol["critical_free_pct"],
            "warnPctMaxFreeGb": pol["warn_pct_max_free_gb"],
            "criticalPctMaxFreeGb": pol["critical_pct_max_free_gb"],
            "tempMinAgeHours": pol["temp_min_age_hours"],
            "worktreeMinAgeHours": pol["worktree_min_age_hours"],
            "artifactsMinAgeHours": pol["artifacts_min_age_hours"],
            "cacheMinAgeHours": pol["cache_min_age_hours"],
            "agyCliCleanup": pol["agy_cli_cleanup"],
            "agyCliMinAgeDays": pol["agy_cli_min_age_days"],
            "pressureMinAgeHours": pol["pressure_min_age_hours"],
            "maxItemsPerRun": pol["max_items_per_run"],
            "maxBytesPerRun": pol["max_bytes_per_run"],
            "scanEntryCap": pol["scan_entry_cap"],
        },
        "discovered": {
            "repoRoots": [str(r) for r in discovered_repos],
            "tempRoot": str(t_root),
            "artifactRoots": [str(r) for r in discovered_artifacts],
            "cacheRoots": [{"tool": c["tool"], "scope": c["scope"], "path": str(c["path"])} for c in discovered_caches],
            "agyCliRoot": str(discovered_agy) if discovered_agy else "",
        },
        "categories": cat_reports,
        "summary": {
            "totalCount": total_count,
            "eligibleCount": elig_count,
            "skippedCount": total_count - elig_count,
            "totalBytes": total_bytes,
            "totalHuman": human(total_bytes),
            "eligibleBytes": elig_bytes,
            "eligibleHuman": human(elig_bytes),
            "wouldRemoveCount": len(planned),
            "wouldFreeBytes": would_free,
            "wouldFreeHuman": human(would_free),
            "capped": capped,
        },
    }


# ---- safe item removal -----------------------------------------------------------------------------------------------

def _remove_worktree_item(item: Mapping[str, Any]) -> tuple[int, str]:
    """Re-verify every worktree invariant immediately before ``git worktree remove`` (never ``--force``)."""
    repo_root = pathlib.Path(str(item["repo"]))
    wt_path = pathlib.Path(str(item["path"]))
    size = int(item.get("bytes") or 0)

    meta_by_path: dict[pathlib.Path, dict[str, Any]] = {}
    try:
        listed = _git(repo_root, "worktree", "list", "--porcelain", "-z", timeout=15.0)
        if listed.returncode != 0:
            return 0, "worktree list failed"
        for rec in _parse_worktree_list(listed.stdout)[1:]:
            meta_by_path[rec["path"]] = rec
    except (OSError, subprocess.SubprocessError):
        return 0, "worktree list failed"

    snap_state = _active_thread_snapshot()
    check = _worktree_safety_check(repo_root, wt_path, meta_by_path.get(_real(wt_path)), snap_state)
    if not check["safe"]:
        return 0, str(check["reason"])

    # Final lock-held in-use check right before git worktree remove (never hold store.lock during subprocess)
    with store.lock:
        live_ids, live_paths, live_used = _active_thread_refs(store.state)
    real_wt = _real(wt_path)
    if (
        real_wt.name.casefold() in live_ids
        or any(ap == real_wt or _inside(ap, real_wt) for ap in live_paths)
        or real_wt.as_posix().casefold() in live_used
        or f".worktrees/{real_wt.name}".casefold() in live_used
    ):
        return 0, "active thread"

    try:
        rm = _git(repo_root, "worktree", "remove", str(wt_path), timeout=30.0)
    except (OSError, subprocess.SubprocessError) as exc:
        return 0, f"git worktree remove failed ({type(exc).__name__})"
    if rm.returncode != 0:
        err = rm.stderr.decode("utf-8", errors="replace").strip() or "git worktree remove refused"
        return 0, err[:200]
    return (size if not wt_path.exists() else max(0, size - _scan_bounded(wt_path)[1])), ""


def _remove_artifact_or_cache_item(item: Mapping[str, Any]) -> tuple[int, str]:
    from . import cleanup

    p = pathlib.Path(str(item["path"]))
    cat = str(item["category"])
    size = int(item.get("bytes") or 0)
    if _is_link(p):
        return 0, "symlink or junction"
    rp = _real(p)
    allow_inside = cat == "artifacts" or item.get("scope") == "repo"
    prot = _path_protected_from_removal(rp, allow_inside_here=allow_inside, allow_data_scratch=(cat == "artifacts"))
    if prot:
        return 0, prot
    if _contains_git(rp):
        return 0, "contains git repository"
    if cleanup._lock_held(rp):
        return 0, "board lock held"

    with store.lock:
        if cat == "tool_caches" and item.get("scope") == "shared" and store.procs:
            return 0, "local run active"
        _, live_paths, live_used = _active_thread_refs(store.state)
    if any(ap == rp or _inside(ap, rp) for ap in live_paths) or rp.as_posix().casefold() in live_used:
        return 0, "active thread"

    try:
        if p.is_file():
            try:
                os.chmod(p, 0o700)
            except OSError:
                pass
            p.unlink()
        elif p.is_dir():
            cleanup.rmtree(p)
        else:
            return 0, "missing"
    except OSError as exc:
        return 0, f"{type(exc).__name__}: {exc}"

    if not p.exists():
        return size, ""
    return max(0, size - _scan_bounded(p)[1]), ""


def _remove_agy_cli_item(item: Mapping[str, Any], pol: Mapping[str, Any]) -> tuple[int, str]:
    """Re-verify opt-in, credential, symlink, and active-thread guards before deleting CLI history."""
    from . import cleanup

    if not pol.get("agy_cli_cleanup", DEFAULT_AGY_CLI_CLEANUP):
        return 0, "opt-in disabled"
    p = pathlib.Path(str(item["path"]))
    section = str(item.get("section") or "")
    root_str = str(item.get("root") or "")
    section_root_str = str(item.get("sectionRoot") or "")
    size = int(item.get("bytes") or 0)
    if section not in AGY_CLI_SECTIONS or not root_str or not section_root_str:
        return 0, "invalid agy cli item"
    root_path = pathlib.Path(root_str)
    section_path = pathlib.Path(section_root_str)
    if _is_link(root_path) or _is_link(section_path) or _is_link(p):
        return 0, "symlink or junction"
    real_root = _real(root_path)
    real_section = _real(section_path)
    rp = _real(p)
    if real_section.parent != real_root or real_section.name != section or rp.parent != real_section:
        return 0, "outside agy cli section"
    prot = _path_protected_from_removal(rp, allow_inside_here=False)
    if prot:
        return 0, prot
    if _contains_git(rp):
        return 0, "contains git repository"
    if cleanup._lock_held(rp):
        return 0, "board lock held"
    if p.name.startswith("."):
        return 0, "hidden or dotfile"
    if _is_credential_or_auth_name(p.name):
        return 0, "credential or auth file"
    scanned_mtime = item.get("newestMtime")
    if p.is_dir():
        newest_now, _, _, trunc, has_nested_cred = _scan_bounded_budget(
            p, max_entries=int(pol["scan_entry_cap"]), detect_credentials=True
        )
        if has_nested_cred:
            return 0, "credential or auth file"
        if trunc:
            return 0, "scan truncated"
    else:
        try:
            newest_now = p.lstat().st_mtime
        except OSError:
            return 0, "missing"
    if isinstance(scanned_mtime, (int, float)) and newest_now > float(scanned_mtime) + 1e-6:
        return 0, "modified since scan"

    with store.lock:
        _, live_paths, live_used = _active_thread_refs(store.state)
        live_sids = _active_agy_session_ids(store.state)
    if _agy_entry_in_use(rp, p.name, live_sids, live_paths, live_used):
        return 0, "active thread"

    try:
        if p.is_file():
            try:
                os.chmod(p, 0o700)
            except OSError:
                pass
            p.unlink()
        elif p.is_dir():
            cleanup.rmtree(p)
        else:
            return 0, "missing"
    except OSError as exc:
        return 0, f"{type(exc).__name__}: {exc}"

    if not p.exists():
        return size, ""
    return max(0, size - _scan_bounded(p)[1]), ""


def prune(
    *,
    dry_run: bool = True,
    now: float | None = None,
    state: Mapping[str, Any] | None = None,
    temp_root: pathlib.Path | None = None,
    repo_roots: Iterable[pathlib.Path | str] | None = None,
    scratch_dirs: Iterable[pathlib.Path | str] | None = None,
    cache_paths: Mapping[str, Iterable[pathlib.Path | str]] | None = None,
    include_global_caches: bool = True,
    agy_cli_dir: pathlib.Path | str | None = None,
    categories: Iterable[str] | None = None,
    pressure_override: str | None = None,
    policy_override: Mapping[str, Any] | None = None,
    kept_by_boards: set[str] | None = None,
    log_result: bool = True,
    acquire_lock: bool = True,
) -> dict[str, Any]:
    """Run dry-run inventory or execute bounded, safety-guarded storage cleanup."""
    from . import cleanup

    if dry_run:
        report = inventory(
            now=now,
            state=state,
            temp_root=temp_root,
            repo_roots=repo_roots,
            scratch_dirs=scratch_dirs,
            cache_paths=cache_paths,
            include_global_caches=include_global_caches,
            agy_cli_dir=agy_cli_dir,
            categories=categories,
            pressure_override=pressure_override,
            policy_override=policy_override,
            kept_by_boards=kept_by_boards,
        )
        report["removed"] = []
        report["failed"] = []
        report["freedBytes"] = 0
        report["freedHuman"] = "0 B"
        return report

    got_lock = False
    if acquire_lock:
        got_lock = cleanup._lock.acquire(blocking=False)
        if not got_lock:
            report = inventory(
                now=now,
                state=state,
                temp_root=temp_root,
                repo_roots=repo_roots,
                scratch_dirs=scratch_dirs,
                cache_paths=cache_paths,
                include_global_caches=include_global_caches,
                agy_cli_dir=agy_cli_dir,
                categories=categories,
                pressure_override=pressure_override,
                policy_override=policy_override,
                kept_by_boards=kept_by_boards,
            )
            report["dryRun"] = False
            report["busy"] = True
            report["removed"] = []
            report["failed"] = []
            report["freedBytes"] = 0
            report["freedHuman"] = "0 B"
            return report

    try:
        report = inventory(
            now=now,
            state=state,
            temp_root=temp_root,
            repo_roots=repo_roots,
            scratch_dirs=scratch_dirs,
            cache_paths=cache_paths,
            include_global_caches=include_global_caches,
            agy_cli_dir=agy_cli_dir,
            categories=categories,
            pressure_override=pressure_override,
            policy_override=policy_override,
            kept_by_boards=kept_by_boards,
        )
        pol = storage_policy(policy_override)
        planned, _ = _select_bounded(report["categories"], pol)
        removed: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        freed = 0
        by_cat: dict[str, dict[str, int]] = {c: {"count": 0, "bytes": 0} for c in CATEGORIES}

        for item in planned:
            cat = str(item["category"])
            p = pathlib.Path(str(item["path"]))
            size = int(item.get("bytes") or 0)
            if cat == "worktrees":
                got, err = _remove_worktree_item(item)
            elif cat == "temp_dirs":
                got = cleanup._remove(p, size)
                err = "" if (got > 0 or not p.exists()) else "skipped by temp cleanup guard"
            elif cat == "agy_cli_history":
                got, err = _remove_agy_cli_item(item, pol)
            else:
                got, err = _remove_artifact_or_cache_item(item)

            if err:
                failed.append({"category": cat, "path": str(p), "reason": err})
                continue
            if got > 0 or not p.exists():
                freed += got
                by_cat[cat]["count"] += 1
                by_cat[cat]["bytes"] += got
                removed.append({
                    "category": cat,
                    "path": str(p),
                    "name": item.get("name", p.name),
                    "bytes": got,
                    "human": human(got),
                })

        report["dryRun"] = False
        report["removed"] = removed
        report["failed"] = failed
        report["freedBytes"] = freed
        report["freedHuman"] = human(freed)
        report["byCategory"] = by_cat

        if log_result and removed:
            entry = {
                "at": store.now(),
                "folders": len(removed),
                "bytes": freed,
                "boards": 0,
                "stopped": [],
                "names": [r["name"] for r in removed[:20]],
                "pressure": report["pressure"]["effectiveLevel"],
                "storage": {k: v for k, v in by_cat.items() if v["count"] > 0},
            }
            try:
                with open(cleanup.LOG, "a", encoding="utf-8", errors="backslashreplace") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except OSError:
                pass
        return report
    finally:
        if got_lock:
            cleanup._lock.release()


# ---- disk-pressure watch tick (integrated into orch.WATCHES, no duplicate cleanup loop) ------------------------------

def pressure_watch_tick(
    now: float | None = None,
    *,
    force: bool = False,
    paths: Iterable[pathlib.Path] | None = None,
    policy_override: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Lightweight periodic disk-pressure guard invoked via ``orch.WATCHES``.

    Checks volume free space at most once per ``pressure_check_interval_s`` (unless ``force=True``).
    When pressure reaches ``warn`` or ``critical``, triggers bounded cleanup through ``cleanup.run_once``
    (respecting cooldown and non-blocking lock) and emits a rate-limited ORCH event if pressure persists.
    """
    from . import cleanup, events, fsguard

    ts = time.time() if now is None else now
    pol = storage_policy(policy_override)
    if not force:
        if fsguard.is_test_data() or os.environ.get("BOARD_CLEANUP") == "0":
            return {"skipped": "disabled"}
        with _watch_lock:
            if ts - float(_watch_state["lastCheck"]) < float(pol["pressure_check_interval_s"]):
                return {"skipped": "interval"}
            _watch_state["lastCheck"] = ts
    else:
        with _watch_lock:
            _watch_state["lastCheck"] = ts

    before = disk_pressure(paths, policy=pol, now=ts)
    level = str(before["level"])
    if level == "ok":
        with _watch_lock:
            _watch_state["lastEventLevel"] = "ok"
        return {"level": "ok", "pressure": before, "cleaned": False, "notified": False}

    cleaned = False
    cleanup_entry: dict[str, Any] | None = None
    if pol["enabled"]:
        should_clean = False
        with _watch_lock:
            if ts - float(_watch_state["lastCleanup"]) >= float(pol["pressure_cleanup_cooldown_s"]):
                _watch_state["lastCleanup"] = ts
                should_clean = True
        if should_clean:
            cleanup_entry = cleanup.run_once(now=ts, include_storage=True, pressure=level, policy_override=pol)
            cleaned = cleanup_entry is not None

    after = disk_pressure(paths, policy=pol, now=ts) if cleaned else before
    after_level = str(after["level"])
    notified = False
    if after_level in ("warn", "critical"):
        should_notify = False
        with _watch_lock:
            escalated = _LEVEL_RANK[after_level] > _LEVEL_RANK.get(str(_watch_state.get("lastEventLevel") or "ok"), 0)
            cooled = ts - float(_watch_state["lastEvent"]) >= float(pol["pressure_event_cooldown_s"])
            if escalated or cooled:
                _watch_state["lastEvent"] = ts
                _watch_state["lastEventLevel"] = after_level
                should_notify = True
        if should_notify:
            freed_note = f" (freed {human(int(cleanup_entry.get('bytes') or 0))})" if cleanup_entry else ""
            line = f"Disk pressure {after_level}: {after['minFreeGb']:.2f} GB ({after['minFreePct']:.1f}%) free{freed_note}"
            ev_level = "now" if after_level == "critical" else "soon"
            notified = events.record_event("BOARD", "disk-pressure", line, level=ev_level, now_s=ts)

    return {
        "level": after_level,
        "pressure": after,
        "cleaned": cleaned,
        "cleanupEntry": cleanup_entry,
        "notified": notified,
    }
