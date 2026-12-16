"""Bounded local Windows staging verification helper for Linux cloud threads.

A Linux cloud session cannot run Windows-only checks (Win32 APIs, ACLs, restart scripts,
board_env, cmd/ps1 shims, or Windows worktree/process behavior). When a cloud branch touches
Windows-specific paths/code or the cloud agent explicitly requests verification before opening
or merging a PR, it commits and pushes its feature branch and emits:

    WINDOWS VERIFY REQUEST: owner/repo@branch <40-char-sha> [tests=tests/test_a.py,...] [mode=targeted|smoke]

Board then runs a bounded verification helper on the local host:
  1. Validates the configured staging checkout (never mutating the running Main checkout or
     the staging checkout's own working tree/branch).
  2. Fetches only the requested branch into the staging repo's object store, verifies the exact
     40-char commit SHA, and creates a clean detached worktree (`git worktree add --detach`).
  3. Runs targeted or smoke Windows pytest inside the detached worktree with scrubbed temporary
     `BOARD_DATA` and strict timeout/concurrency bounds.
  4. Always removes the detached worktree (`git worktree remove --force <path>`, never global
     `worktree prune`) and records a structured PASS/FAIL receipt persisted to disk and state.
  5. Reports the sanitized, fenced structured receipt back to the originating cloud thread.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
import json
import logging
import os
import pathlib
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import uuid

from . import config, fence, ownbranches, policy, store, textrules

# Explicit cloud-to-PC verification signal:
#   WINDOWS VERIFY REQUEST: owner/repo@feature/branch <40-char-sha> [tests=...] [mode=targeted|smoke]
REQUEST = re.compile(
    r"(?im)^[ \t>*_`-]*WINDOWS[ \t]+VERIFY[ \t]+REQUEST[*_`]*[ \t]*:[ \t*_`]*"
    r"([\w.-]+/[\w.-]+)@([^\s`*_#]+)[*_`]*[ \t]+[*_`]*([0-9a-f]{40})\b([^\r\n]*)"
)
PROTECTED = re.compile(r"^(?:main|master|staging|production|prod|release.*)$", re.I)
SAFE_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
SAFE_TEST_SPEC = re.compile(r"^tests/[A-Za-z0-9_./-]+\.py(?:::[A-Za-z0-9_.\[\]-]+)?$")
PR_URL_RE = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d{1,7})\b", re.I)
MAX_REQUESTS = 2
DEFAULT_TIMEOUT_S = 300
MIN_TIMEOUT_S = 10
MAX_TIMEOUT_S = 900
DEFAULT_MAX_TESTS = 12
OUTPUT_TAIL_CHARS = 3000
MAX_BY_SHA = 8

# Paths that always warrant Windows staging verification when modified by a cloud branch.
WINDOWS_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("windows-script", re.compile(r"(?i)\.(?:cmd|bat|ps1)$")),
    ("board-env", re.compile(r"(?i)^scripts/board_env\.py$")),
    ("test-shard", re.compile(r"(?i)^scripts/test_shard\.py$")),
    ("pre-pr-check", re.compile(r"(?i)^scripts/pre_pr_check\.py$")),
    ("windows-hook-or-runner", re.compile(r"(?i)^(?:policy_hook\.py|pi_gate\.py|[^/]*_runner\.py)$")),
    ("local-worktree", re.compile(r"(?i)^board/local_worktree\.py$")),
    ("engine-adapter", re.compile(r"(?i)^board/engines/")),
    ("winverify-module", re.compile(r"(?i)^board/winverify\.py$")),
    ("windows-named-file", re.compile(r"(?i)(?:^|[/._-])(?:win32|windows)(?:[/._-]|$)")),
    ("windows-restart-or-env-test", re.compile(
        r"(?i)^tests/(?:test_dual_environment_workflow|test_restart_.*|test_self_cleanup|test_local_worktree)\.py$"
    )),
)

# Unified-diff content patterns indicating Windows-specific code even in cross-platform modules.
WINDOWS_DIFF_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("win32-platform", re.compile(r"""sys\.platform\s*(?:==|!=|in)\s*(?:\([^)]*)?['"]win32['"]""")),
    ("nt-os", re.compile(r"""os\.name\s*(?:==|!=)\s*['"]nt['"]""")),
    ("windows-process-flags", re.compile(r"\b(?:CREATE_NO_WINDOW|CREATE_NEW_PROCESS_GROUP|DETACHED_PROCESS|NO_WINDOW|creationflags)\b")),
    ("windows-acl", re.compile(
        r"\b(?:icacls|GetFileSecurity|SetFileSecurity|ConvertSidToStringSid|win32security|advapi32|windows_acl|owner_sid)\b",
        re.I,
    )),
    ("windows-api", re.compile(r"\b(?:msvcrt|winreg|ctypes\.windll|kernel32|SO_EXCLUSIVEADDRUSE|winerror|WinError)\b")),
    ("windows-shell-restart", re.compile(
        r"\b(?:taskkill|powershell|pwsh|cmd\.exe|COMSPEC|Get-CimInstance|Get-NetTCPConnection|Win32_Process|restart-when-idle)\b",
        re.I,
    )),
    ("windows-paths", re.compile(r"\b(?:LOCALAPPDATA|is_unc)\b|\\\\\?\?\\\\unc", re.I)),
    ("board-env", re.compile(r"\bboard_env\b")),
)

# Targeted test mapping from changed Windows-sensitive source paths to focused test files.
TARGET_TEST_MAP: dict[str, tuple[str, ...]] = {
    "scripts/board_env.py": ("tests/test_dual_environment_workflow.py",),
    "scripts/restart-when-idle.ps1": ("tests/test_dual_environment_workflow.py", "tests/test_windows_codex_restart.py"),
    "scripts/start-staging.cmd": ("tests/test_dual_environment_workflow.py",),
    "scripts/update-staging.cmd": ("tests/test_dual_environment_workflow.py",),
    "scripts/promote-to-main.cmd": ("tests/test_dual_environment_workflow.py",),
    "scripts/test_shard.py": ("tests/test_dual_environment_workflow.py",),
    "scripts/pre_pr_check.py": ("tests/test_pre_pr_check.py",),
    "board/local_worktree.py": ("tests/test_local_worktree.py",),
    "board/cleanup.py": ("tests/test_self_cleanup.py",),
    "board/selfupdate.py": ("tests/test_self_update.py", "tests/test_selfupdate_canary_wave4a.py"),
    "board/app.py": ("tests/test_restart_continue_engines.py", "tests/test_windows_codex_restart.py"),
    "board/config.py": ("tests/test_windows_codex_restart.py", "tests/test_dual_environment_workflow.py"),
    "board/cloudmerge.py": ("tests/test_cloud_merge.py", "tests/test_windows_staging_verify.py"),
    "board/winverify.py": ("tests/test_windows_staging_verify.py",),
    "policy_hook.py": ("tests/test_policy_hook.py",),
    "pi_gate.py": ("tests/test_pi_engine.py",),
}

# Compact fallback smoke tests when a Board Windows change has no narrower mapping.
DEFAULT_BOARD_WINDOWS_SMOKE: tuple[str, ...] = (
    "tests/test_windows_codex_restart.py",
    "tests/test_dual_environment_workflow.py",
    "tests/test_local_worktree.py",
    "tests/test_self_cleanup.py",
    "tests/test_hook_runtime_imports.py",
    "tests/test_rights_shell_wrappers.py",
)

# Serialize local staging worktree verifications to keep PC resource usage bounded.
_VERIFY_LOCK = threading.Lock()
_ACTIVE_THREADS: set[str] = set()
_ACTIVE_GUARD = threading.Lock()

# Optional test hook for custom command execution; default runs real subprocess pytest.
RUNNER: Callable[[list[str], pathlib.Path, dict[str, str], float], tuple[int, str, bool]] | None = None


@dataclass(frozen=True)
class VerifyRequest:
    repo: str
    branch: str
    sha: str
    tests: tuple[str, ...] = ()
    mode: str = "targeted"


def _parse_bool(raw: Any, default: bool) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return default


def settings() -> dict[str, Any]:
    """Effective Windows staging verification settings from board-settings.json + env overrides."""
    raw = config.setting("windows_staging_verify", {})
    cfg = dict(raw) if isinstance(raw, dict) else {}
    env_dir = os.environ.get("BOARD_STAGING_DIR", "").strip()
    staging_raw = env_dir or str(cfg.get("staging_dir") or "").strip()
    enabled_default = bool(staging_raw)
    if "BOARD_WIN_VERIFY_ENABLED" in os.environ:
        is_enabled = _parse_bool(os.environ.get("BOARD_WIN_VERIFY_ENABLED"), enabled_default)
    elif "enabled" in cfg:
        is_enabled = _parse_bool(cfg.get("enabled"), enabled_default)
    else:
        is_enabled = enabled_default

    if "BOARD_WIN_VERIFY_AUTO" in os.environ:
        auto_trigger = _parse_bool(os.environ.get("BOARD_WIN_VERIFY_AUTO"), True)
    else:
        auto_trigger = _parse_bool(cfg.get("auto_trigger"), True)

    if "BOARD_WIN_VERIFY_MERGE_GATE" in os.environ:
        merge_gate = _parse_bool(os.environ.get("BOARD_WIN_VERIFY_MERGE_GATE"), True)
    else:
        merge_gate = _parse_bool(cfg.get("require_pass_for_merge"), True)

    if "BOARD_WIN_VERIFY_ALLOW_NON_WINDOWS" in os.environ:
        allow_non_win = _parse_bool(os.environ.get("BOARD_WIN_VERIFY_ALLOW_NON_WINDOWS"), False)
    else:
        allow_non_win = _parse_bool(cfg.get("allow_non_windows"), False)

    timeout_raw = os.environ.get("BOARD_WIN_VERIFY_TIMEOUT_S") or cfg.get("timeout_s") or DEFAULT_TIMEOUT_S
    try:
        timeout_s = max(MIN_TIMEOUT_S, min(MAX_TIMEOUT_S, int(timeout_raw)))
    except (TypeError, ValueError):
        timeout_s = DEFAULT_TIMEOUT_S

    max_tests_raw = cfg.get("max_tests", DEFAULT_MAX_TESTS)
    try:
        max_tests = max(1, min(60, int(max_tests_raw)))
    except (TypeError, ValueError):
        max_tests = DEFAULT_MAX_TESTS

    return {
        "enabled": bool(is_enabled and staging_raw),
        "staging_dir": staging_raw,
        "auto_trigger": bool(auto_trigger),
        "require_pass_for_merge": bool(merge_gate),
        "allow_non_windows": bool(allow_non_win),
        "timeout_s": timeout_s,
        "max_tests": max_tests,
        "python": str(cfg.get("python") or "").strip(),
    }


def staging_dir() -> pathlib.Path | None:
    raw = settings().get("staging_dir") or ""
    if not raw or config.is_unc(raw):
        return None
    return pathlib.Path(raw).expanduser().resolve()


def enabled() -> bool:
    return bool(settings().get("enabled"))


def auto_detect_enabled() -> bool:
    cfg = settings()
    return bool(cfg["enabled"] and cfg["auto_trigger"])


def require_pass_for_merge() -> bool:
    cfg = settings()
    return bool(cfg["enabled"] and cfg["require_pass_for_merge"])


def detect_windows_paths(paths: Iterable[str]) -> list[str]:
    """Return paths that match known Windows-specific scripts, hooks, engines, or tests."""
    matched: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        norm = str(raw or "").strip().replace("\\", "/").lstrip("./")
        if not norm or norm in seen:
            continue
        if any(pat.search(norm) for _, pat in WINDOWS_PATH_PATTERNS):
            seen.add(norm)
            matched.append(norm)
    return matched


def detect_windows_diff(diff_text: str) -> list[str]:
    """Return Windows-specific code marker names found in added or removed unified-diff lines."""
    markers: list[str] = []
    seen: set[str] = set()
    for line in (diff_text or "").splitlines():
        if not line or line.startswith(("+++ ", "--- ", "diff --git ", "index ", "@@ ")):
            continue
        if line[0] not in ("+", "-"):
            continue
        body = line[1:]
        for name, pat in WINDOWS_DIFF_PATTERNS:
            if name not in seen and pat.search(body):
                seen.add(name)
                markers.append(name)
    return markers


def needs_windows_verification(paths: Iterable[str], diff_text: str = "") -> dict[str, Any]:
    """Classify whether a branch's changed paths and/or diff require Windows staging verification."""
    norm_paths = [str(p or "").strip().replace("\\", "/").lstrip("./") for p in paths if str(p or "").strip()]
    win_paths = detect_windows_paths(norm_paths)
    markers = detect_windows_diff(diff_text)
    reasons: list[str] = []
    if win_paths:
        sample = ", ".join(win_paths[:5])
        suffix = f" (+{len(win_paths) - 5} more)" if len(win_paths) > 5 else ""
        reasons.append(f"Windows paths: {sample}{suffix}")
    if markers:
        reasons.append(f"Windows code markers: {', '.join(markers[:6])}")
    return {
        "required": bool(win_paths or markers),
        "paths": win_paths,
        "markers": markers,
        "reasons": reasons,
    }


def _safe_branch(branch: str) -> bool:
    b = (branch or "").strip()
    if not b or not SAFE_BRANCH.fullmatch(b):
        return False
    if b.startswith("-") or b.endswith(("/", ".", ".lock")) or ".." in b or "@{" in b or "//" in b:
        return False
    return not PROTECTED.match(b)


def _safe_test_spec(spec: str) -> str:
    cleaned = (spec or "").strip().strip("`'\"").replace("\\", "/")
    if not cleaned or ".." in cleaned or cleaned.startswith("-"):
        return ""
    return cleaned if SAFE_TEST_SPEC.fullmatch(cleaned) else ""


def parse(answer: str) -> list[VerifyRequest]:
    """Parse structured `WINDOWS VERIFY REQUEST:` lines from a cloud answer."""
    out: list[VerifyRequest] = []
    seen: set[tuple[str, str, str, tuple[str, ...], str]] = set()
    for m in REQUEST.finditer(answer or ""):
        repo = m.group(1).strip()
        branch = m.group(2).strip().rstrip(",;.")
        sha = m.group(3).lower()
        rest = (m.group(4) or "").strip()
        mode = "targeted"
        raw_tests: list[str] = []
        mode_m = re.search(r"(?i)\bmode\s*[:=]\s*(targeted|smoke)\b", rest)
        if mode_m:
            mode = mode_m.group(1).lower()
        tests_m = re.search(r"(?i)\btests\s*[:=]\s*([^\r\n]+)", rest)
        if tests_m:
            tail = tests_m.group(1).strip()
            tail = re.sub(r"(?i)\bmode\s*[:=]\s*(?:targeted|smoke)\b.*$", "", tail).strip()
            for tok in re.split(r"[,\s]+", tail):
                tok = tok.strip().strip("`'\"()[]")
                if not tok:
                    continue
                if tok.lower() == "smoke":
                    mode = "smoke"
                else:
                    raw_tests.append(tok)
        tests_tuple = tuple(dict.fromkeys(raw_tests))
        key = (repo, branch, sha, tests_tuple, mode)
        if key not in seen:
            seen.add(key)
            out.append(VerifyRequest(repo=repo, branch=branch, sha=sha, tests=tests_tuple, mode=mode))
    return out[:MAX_REQUESTS]


def _git(cwd: pathlib.Path, *args: str, timeout: float = 60.0) -> tuple[int, str]:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    try:
        r = subprocess.run(
            ["git", *config.GIT_SAFE, *args],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, str(exc)
    out = (r.stdout or "").strip() if r.returncode == 0 else ((r.stderr or "").strip() or (r.stdout or "").strip())
    return r.returncode, out


def _same_or_nested(a: pathlib.Path, b: pathlib.Path) -> bool:
    na = os.path.normcase(os.path.abspath(str(a)))
    nb = os.path.normcase(os.path.abspath(str(b)))
    return na == nb or na.startswith(nb.rstrip("\\/") + os.sep) or nb.startswith(na.rstrip("\\/") + os.sep)


def _git_common_dir(repo_dir: pathlib.Path) -> pathlib.Path | None:
    rc, out = _git(repo_dir, "rev-parse", "--git-common-dir", timeout=15.0)
    if rc != 0 or not out:
        return None
    p = pathlib.Path(out)
    return (p if p.is_absolute() else (repo_dir / p)).resolve()


def validate_staging_dir(
    staging: pathlib.Path | None,
    *,
    main_dir: pathlib.Path | None = None,
    thread_cwd: str = "",
) -> str:
    """Return '' when `staging` is a safe isolated staging checkout, else refusal reason.

    Strictly forbids mutating or anchoring to the running Main checkout (or any checkout
    sharing Main's git common-dir or explicitly configured for Main port 7820).
    """
    if staging is None:
        return ("no Windows staging checkout is configured: set `windows_staging_verify.staging_dir` "
                "in board-settings.json (or env `BOARD_STAGING_DIR`) to your isolated staging clone")
    if config.is_unc(str(staging)):
        return "configured staging_dir is a UNC network path and cannot be used"
    resolved = staging.expanduser().resolve()
    if not resolved.is_dir():
        return f"configured staging checkout does not exist: {resolved}"
    if not (resolved / ".git").exists():
        return f"configured staging directory is not a git repository: {resolved}"
    main_resolved = (main_dir or config.HERE).expanduser().resolve()
    if _same_or_nested(resolved, main_resolved):
        return f"refusing to run staging verification against the running Main checkout ({main_resolved})"
    if thread_cwd and not config.is_unc(thread_cwd):
        tcwd = pathlib.Path(thread_cwd).expanduser().resolve()
        if _same_or_nested(resolved, tcwd) and _same_or_nested(tcwd, main_resolved):
            return f"refusing to run staging verification against Main thread checkout ({tcwd})"
    staging_common = _git_common_dir(resolved)
    main_common = _git_common_dir(main_resolved) if (main_resolved / ".git").exists() else None
    if staging_common is None:
        return f"could not inspect git metadata of staging checkout: {resolved}"
    if main_common is not None and os.path.normcase(str(staging_common)) == os.path.normcase(str(main_common)):
        return f"refusing staging_dir {resolved}: it shares git storage with the running Main checkout ({main_resolved})"
    dotenv = resolved / ".env"
    if dotenv.is_file():
        try:
            env_vals = config.parse_dotenv(dotenv.read_text(encoding="utf-8-sig"))
        except OSError:
            env_vals = {}
        if env_vals.get("BOARD_PORT", "").strip() == "7820":
            return f"refusing staging_dir {resolved}: its .env targets Main port 7820"
    return ""


def _repo_matches_staging(staging: pathlib.Path, repo: str) -> bool:
    """Verify `staging` origin matches `repo` (owner/repo, case-insensitive)."""
    rc, remote_url = _git(staging, "remote", "get-url", "origin", timeout=15.0)
    if rc != 0 or not remote_url:
        return False
    ident = policy.repo_identity(str(staging))
    if ident:
        return ident == repo.lower()
    # Allow explicit bare-repo mirror URLs when origin is a local path whose folder matches.
    norm = remote_url.replace("\\", "/").rstrip("/")
    if norm.endswith(".git"):
        norm = norm[:-4]
    return norm.lower().endswith("/" + repo.lower()) or norm.lower().endswith("/" + repo.split("/", 1)[-1].lower())


def _has_pytest(py_exe: str) -> bool:
    try:
        r = subprocess.run(
            [py_exe, "-m", "pytest", "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _find_python(worktree: pathlib.Path, staging: pathlib.Path, configured: str = "") -> list[str]:
    candidates: list[str] = []
    if configured:
        p = pathlib.Path(configured).expanduser()
        if p.is_file():
            candidates.append(str(p))
    for base in (staging, worktree):
        venv_py = base / ".venv" / ("Scripts" if os.name == "nt" else "bin") / ("python.exe" if os.name == "nt" else "python")
        if venv_py.is_file():
            candidates.append(str(venv_py))
    candidates.append(sys.executable)
    for cand in dict.fromkeys(candidates):
        if _has_pytest(cand):
            return [cand]
    return [candidates[0]]


def _make_writable(root: pathlib.Path) -> None:
    if not root.exists():
        return
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = pathlib.Path(dirpath) / name
            with suppress(OSError):
                mode = path.stat().st_mode
                if not (mode & stat.S_IWRITE):
                    path.chmod(mode | stat.S_IWRITE)


def _remove_worktree(staging: pathlib.Path, wt_path: pathlib.Path) -> bool:
    """Remove only the exact detached worktree created for this run (never global prune)."""
    if not wt_path.exists():
        return True
    deadline = time.monotonic() + 5.0
    while True:
        rc, _out = _git(staging, "worktree", "remove", "--force", str(wt_path), timeout=30.0)
        if rc == 0 and not wt_path.exists():
            return True
        _make_writable(wt_path)
        if time.monotonic() >= deadline:
            break
        time.sleep(0.15)
    # Final fallback if git left an empty directory or unregistered folder behind.
    if wt_path.exists():
        _make_writable(wt_path)
        with suppress(OSError):
            shutil.rmtree(wt_path)
    _git(staging, "worktree", "remove", "--force", str(wt_path), timeout=15.0)
    return not wt_path.exists()


def _detect_default_base(staging: pathlib.Path) -> str:
    """Resolve the best available base commit ref in `staging` without mutating HEAD."""
    for candidate in ("refs/remotes/origin/main", "refs/remotes/origin/master", "refs/heads/main", "HEAD"):
        rc, sha = _git(staging, "rev-parse", "--verify", f"{candidate}^{{commit}}", timeout=15.0)
        if rc == 0 and sha:
            return sha
    return ""


def _diff_for_commit(staging: pathlib.Path, target_sha: str) -> tuple[list[str], str]:
    """Compute changed files and unified diff for `target_sha` relative to staging's base commit."""
    # Refresh origin/main best-effort without touching staging's checked-out branch/index.
    _git(staging, "fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main", timeout=45.0)
    base_ref = _detect_default_base(staging)
    if not base_ref:
        return [], ""
    rc_mb, mb = _git(staging, "merge-base", base_ref, target_sha, timeout=15.0)
    base = mb if rc_mb == 0 and mb else base_ref
    rc_names, names_out = _git(
        staging, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", base, target_sha, timeout=20.0
    )
    changed = [line.strip().replace("\\", "/") for line in names_out.splitlines() if line.strip()] if rc_names == 0 else []
    rc_diff, diff_out = _git(
        staging, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "-U1", base, target_sha, timeout=30.0
    )
    return changed, (diff_out if rc_diff == 0 else "")


def select_tests(
    worktree: pathlib.Path,
    changed_files: list[str],
    *,
    requested_tests: tuple[str, ...] = (),
    mode: str = "targeted",
    max_tests: int = DEFAULT_MAX_TESTS,
) -> tuple[list[str], str, str]:
    """Select bounded pytest targets inside `worktree`.

    Returns (selected_targets, effective_mode, error_reason).
    """
    if requested_tests:
        validated: list[str] = []
        for raw in requested_tests:
            spec = _safe_test_spec(raw)
            if not spec:
                return [], "explicit", f"invalid test target {raw!r}: must be a relative path under tests/*.py"
            file_part = spec.split("::", 1)[0]
            target_path = (worktree / file_part).resolve()
            wt_resolved = worktree.resolve()
            if not _same_or_nested(target_path, wt_resolved) or not target_path.is_file():
                return [], "explicit", f"requested test file not found in detached worktree: {file_part}"
            if spec not in validated:
                validated.append(spec)
        return validated[:max_tests], "explicit", ""

    if mode == "smoke":
        shard_script = worktree / "scripts" / "test_shard.py"
        if shard_script.is_file():
            # Keep bounded Windows smoke selection deterministic from the checked-out worktree.
            smoke_candidates = [p for p in DEFAULT_BOARD_WINDOWS_SMOKE if (worktree / p).is_file()]
            if smoke_candidates:
                return smoke_candidates[:max_tests], "smoke", ""
        if (worktree / "tests").is_dir():
            discovered = sorted(
                p.relative_to(worktree).as_posix()
                for p in (worktree / "tests").glob("test_*.py")
            )
            if discovered:
                return discovered[:max_tests], "smoke", ""
        return [], "smoke", "no test files found under tests/ in detached worktree"

    selected: list[str] = []

    def add_if_exists(rel: str) -> None:
        rel = rel.replace("\\", "/")
        if rel not in selected and (worktree / rel).is_file():
            selected.append(rel)

    for rel in changed_files:
        if rel.startswith("tests/") and not rel.startswith("tests/browser/") and rel.endswith(".py"):
            if pathlib.Path(rel).name.startswith("test_"):
                add_if_exists(rel)
        for mapped in TARGET_TEST_MAP.get(rel, ()):
            add_if_exists(mapped)
        # Stem-based matching for both Board modules and generic repositories.
        if rel.endswith(".py") and not rel.startswith("tests/"):
            stem = pathlib.Path(rel).stem
            if stem and stem != "__init__":
                add_if_exists(f"tests/test_{stem}.py")
                tests_dir = worktree / "tests"
                if tests_dir.is_dir():
                    for cand in sorted(tests_dir.glob(f"test_*{stem}*.py")):
                        add_if_exists(cand.relative_to(worktree).as_posix())

    if not selected:
        for rel in DEFAULT_BOARD_WINDOWS_SMOKE:
            add_if_exists(rel)
    if not selected and (worktree / "tests").is_dir():
        for cand in sorted((worktree / "tests").glob("test_*.py")):
            add_if_exists(cand.relative_to(worktree).as_posix())
    if not selected:
        return [], "targeted", "no runnable test files discovered under tests/ in detached worktree"
    return selected[:max_tests], "targeted", ""


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    else:
        with suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=3)
            return
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)
    with suppress(OSError, subprocess.TimeoutExpired):
        proc.kill()
        proc.wait(timeout=5)


def _run_pytest(cmd: list[str], cwd: pathlib.Path, env: dict[str, str], timeout_s: float) -> tuple[int, str, bool]:
    """Run pytest in `cwd` with bounded wall-clock timeout and clean process-tree teardown."""
    if RUNNER is not None:
        return RUNNER(cmd, cwd, env, timeout_s)
    popen_kw: dict[str, Any] = {
        "cwd": str(cwd),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        popen_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | 0x00000200
    else:
        popen_kw["start_new_session"] = True
    try:
        proc = subprocess.Popen(cmd, **popen_kw)
    except OSError as exc:
        return -1, f"could not start test runner: {exc}", False
    try:
        out, _ = proc.communicate(timeout=timeout_s)
        return int(proc.returncode or 0), out or "", False
    except subprocess.TimeoutExpired as exc:
        partial = exc.output if isinstance(exc.output, str) else ""
        _kill_process_tree(proc)
        return -1, partial + f"\n[winverify] timed out after {int(timeout_s)}s", True


def _summarize_pytest_output(output: str, exit_code: int | None, timed_out: bool) -> str:
    if timed_out:
        return "timed out"
    lines = [ln.strip() for ln in (output or "").splitlines() if ln.strip()]
    for ln in reversed(lines):
        if re.search(r"\b(?:passed|failed|error|errors|skipped|xfailed|no tests ran)\b", ln, re.I):
            return textrules.short(re.sub(r"^=+\s*|\s*=+$", "", ln), 200)
    if exit_code == 0:
        return "pytest exited 0"
    if lines:
        return textrules.short(lines[-1], 200)
    return f"pytest exited {exit_code}"


def _scrubbed_test_env(tmp_data: pathlib.Path) -> dict[str, str]:
    env = config.clean_env(strip_session=True)
    for k in list(env):
        if k.startswith("BOARD_"):
            env.pop(k, None)
    env.update(
        BOARD_DATA=str(tmp_data),
        BOARD_PORT="0",
        BOARD_SELF_UPDATE="0",
        BOARD_CLEANUP="0",
        BOARD_NO_BROWSER="1",
        BOARD_SETTINGS=str(tmp_data / "board-settings.json"),
        BOARD_AUTHORITY=str(tmp_data / "authority.md"),
        BOARD_POLICY="strict",
        PYTHONUNBUFFERED="1",
    )
    return env


def _make_receipt(
    *,
    run_id: str,
    tid: str,
    repo: str,
    branch: str,
    sha: str,
    trigger: str,
    mode: str,
    status_name: str,
    ok: bool,
    staging_path: pathlib.Path | None,
    wt_path: pathlib.Path | None,
    worktree_cleaned: bool,
    detection: dict[str, Any],
    changed_files: list[str],
    selected_tests: list[str],
    command: list[str],
    exit_code: int | None,
    duration_s: float,
    summary: str,
    output_tail: str,
    reason: str,
    started_at: str,
    finished_at: str,
) -> dict[str, Any]:
    return {
        "id": run_id,
        "thread": tid,
        "repo": repo,
        "branch": branch,
        "sha": sha,
        "trigger": trigger,
        "mode": mode,
        "status": status_name,
        "ok": ok,
        "platform": sys.platform,
        "stagingDir": str(staging_path) if staging_path else "",
        "worktreePath": str(wt_path) if wt_path else "",
        "worktreeCleaned": worktree_cleaned,
        "detection": detection,
        "changedFiles": changed_files[:60],
        "selectedTests": selected_tests,
        "command": command,
        "exitCode": exit_code,
        "durationSec": round(duration_s, 2),
        "summary": summary,
        "outputTail": output_tail[-OUTPUT_TAIL_CHARS:] if output_tail else "",
        "reason": reason,
        "startedAt": started_at,
        "finishedAt": finished_at,
    }


def _thread_allows_repo(t: dict[str, Any], repo: str) -> bool:
    cwd = str(t.get("cwd") or "")
    ident = policy.repo_identity(cwd) if cwd else ""
    if ident and ident == repo.lower():
        return True
    from . import cloud
    for url in cloud.repos(t):
        if url.lower().rstrip("/").endswith("/" + repo.lower()):
            return True
    return False


def verify_branch(
    tid: str,
    repo: str,
    branch: str,
    sha: str = "",
    *,
    tests: tuple[str, ...] = (),
    mode: str = "targeted",
    trigger: str = "request",
    staging: pathlib.Path | None = None,
    main_dir: pathlib.Path | None = None,
    run_id: str = "",
) -> dict[str, Any]:
    """Execute one bounded local Windows staging verification in a clean detached worktree.

    Never holds `store.lock` during git or pytest subprocess I/O. Never mutates Main or
    the staging checkout's working tree/branch. Always cleans up its detached worktree.
    """
    run_id = run_id or ("wv-" + uuid.uuid4().hex[:8])
    started_at = store.now()
    t0 = time.monotonic()
    cfg = settings()
    target_staging = staging if staging is not None else staging_dir()
    sha = (sha or "").strip().lower()
    empty_detection = {"required": False, "paths": [], "markers": [], "reasons": []}

    def fail_early(status_name: str, reason: str, *, verified_sha: str = "", changed: list[str] | None = None,
                   detection: dict[str, Any] | None = None, wt: pathlib.Path | None = None,
                   cleaned: bool = True) -> dict[str, Any]:
        return _make_receipt(
            run_id=run_id,
            tid=tid,
            repo=repo,
            branch=branch,
            sha=verified_sha or sha,
            trigger=trigger,
            mode=mode,
            status_name=status_name,
            ok=False,
            staging_path=target_staging,
            wt_path=wt,
            worktree_cleaned=cleaned,
            detection=detection or empty_detection,
            changed_files=changed or [],
            selected_tests=[],
            command=[],
            exit_code=None,
            duration_s=time.monotonic() - t0,
            summary=reason,
            output_tail="",
            reason=reason,
            started_at=started_at,
            finished_at=store.now(),
        )

    with store.lock:
        t = dict(store.state["threads"].get(tid) or {})
    if not t or tid == "ORCH":
        return fail_early("refused", "the board does not know this thread")
    if trigger != "api" and not t.get("cloud"):
        return fail_early("refused", "only cloud threads use the remote Windows staging verification helper")
    if not _safe_branch(branch):
        return fail_early("refused", f"branch {branch!r} is protected or invalid; push a feature branch first")
    if ownbranches.claimed_elsewhere(tid, branch):
        return fail_early("refused", f"branch {branch!r} belongs to another thread")
    if sys.platform != "win32" and not cfg["allow_non_windows"]:
        return fail_early(
            "refused",
            f"local Board host is {sys.platform}, not Windows (win32); Windows staging verification requires a Windows host",
        )
    staging_err = validate_staging_dir(target_staging, main_dir=main_dir, thread_cwd=str(t.get("cwd") or ""))
    if staging_err or target_staging is None:
        return fail_early("refused", staging_err or "no Windows staging checkout is configured")
    if not _thread_allows_repo(t, repo):
        return fail_early("refused", f"repository {repo} is not bound to thread {tid}")
    if not _repo_matches_staging(target_staging, repo):
        return fail_early("refused", f"configured staging checkout {target_staging} does not match repository {repo}")
    if sha and not re.fullmatch(r"[0-9a-f]{40}", sha):
        return fail_early("refused", f"invalid commit sha {sha!r}: expected full 40-character hex SHA")

    with _VERIFY_LOCK:
        # Fetch only the requested branch into FETCH_HEAD (never touches staging working tree or HEAD).
        rc_fetch, out_fetch = _git(target_staging, "fetch", "--no-tags", "origin", f"refs/heads/{branch}", timeout=90.0)
        if rc_fetch != 0:
            return fail_early("error", f"git fetch origin {branch} failed in staging: {textrules.short(out_fetch, 220)}")
        rc_head, fetched_sha = _git(target_staging, "rev-parse", "--verify", "FETCH_HEAD^{commit}", timeout=15.0)
        if rc_head != 0 or not fetched_sha:
            return fail_early("error", f"could not resolve fetched commit for {branch}: {textrules.short(out_fetch, 200)}")
        fetched_sha = fetched_sha.lower()
        if sha and fetched_sha != sha:
            return fail_early(
                "refused",
                f"origin/{branch} is at {fetched_sha[:10]}, not requested {sha[:10]}: push your commit and request again",
                verified_sha=fetched_sha,
            )

        changed_files, diff_text = _diff_for_commit(target_staging, fetched_sha)
        detection = needs_windows_verification(changed_files, diff_text)

        safe_tid = re.sub(r"[^A-Za-z0-9_-]", "_", tid)[:24] or "thread"
        wt_root = target_staging / ".worktrees"
        wt_root.mkdir(parents=True, exist_ok=True)
        wt_path = wt_root / f"wv-{safe_tid}-{run_id}"

        rc_add, out_add = _git(target_staging, "worktree", "add", "--detach", str(wt_path), fetched_sha, timeout=60.0)
        if rc_add != 0:
            cleaned = _remove_worktree(target_staging, wt_path)
            return fail_early(
                "error",
                f"could not create detached staging worktree: {textrules.short(out_add, 220)}",
                verified_sha=fetched_sha,
                changed=changed_files,
                detection=detection,
                wt=wt_path,
                cleaned=cleaned,
            )

        selected: list[str] = []
        cmd: list[str] = []
        exit_code: int | None = None
        output = ""
        timed_out = False
        effective_mode = mode
        reason = ""
        status_name = "error"
        ok = False
        cleaned = False
        try:
            rc_wt_head, wt_head = _git(wt_path, "rev-parse", "--verify", "HEAD^{commit}", timeout=15.0)
            if rc_wt_head != 0 or wt_head.lower() != fetched_sha:
                reason = f"detached worktree HEAD mismatch ({wt_head[:10]} != {fetched_sha[:10]})"
                status_name = "error"
            else:
                selected, effective_mode, sel_err = select_tests(
                    wt_path,
                    changed_files,
                    requested_tests=tests,
                    mode=mode,
                    max_tests=int(cfg["max_tests"]),
                )
                if sel_err:
                    reason = sel_err
                    status_name = "refused"
                else:
                    py_cmd = _find_python(wt_path, target_staging, str(cfg.get("python") or ""))
                    cmd = [*py_cmd, "-m", "pytest", *selected, "-q", "-p", "no:cacheprovider"]
                    with tempfile.TemporaryDirectory(prefix="board-winverify-data-") as tmp_dir:
                        env = _scrubbed_test_env(pathlib.Path(tmp_dir))
                        exit_code, output, timed_out = _run_pytest(cmd, wt_path, env, float(cfg["timeout_s"]))
                    if timed_out:
                        status_name = "timeout"
                        reason = f"Windows staging verification timed out after {cfg['timeout_s']}s"
                        ok = False
                    elif exit_code == 0:
                        status_name = "passed"
                        ok = True
                        reason = ""
                    else:
                        status_name = "failed"
                        ok = False
                        reason = _summarize_pytest_output(output, exit_code, False)
        finally:
            cleaned = _remove_worktree(target_staging, wt_path)

        summary = _summarize_pytest_output(output, exit_code, timed_out) if cmd else (reason or status_name)
        return _make_receipt(
            run_id=run_id,
            tid=tid,
            repo=repo,
            branch=branch,
            sha=fetched_sha,
            trigger=trigger,
            mode=effective_mode,
            status_name=status_name,
            ok=ok,
            staging_path=target_staging,
            wt_path=wt_path,
            worktree_cleaned=cleaned,
            detection=detection,
            changed_files=changed_files,
            selected_tests=selected,
            command=cmd,
            exit_code=exit_code,
            duration_s=time.monotonic() - t0,
            summary=summary,
            output_tail=output,
            reason=reason,
            started_at=started_at,
            finished_at=store.now(),
        )


def _persist_receipt_jsonl(tid: str, receipt: dict[str, Any]) -> None:
    safe_tid = re.sub(r"[^A-Za-z0-9_-]", "_", tid) or "thread"
    folder = config.DATA / "win-verify"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{safe_tid}.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(receipt, ensure_ascii=True) + "\n")


def record_receipt(tid: str, receipt: dict[str, Any], *, run_id: str = "") -> None:
    """Persist receipt to disk and update thread state under store.lock."""
    with suppress(OSError):
        _persist_receipt_jsonl(tid, receipt)
    compact = {
        k: receipt[k]
        for k in (
            "id", "repo", "branch", "sha", "trigger", "mode", "status", "ok", "platform",
            "worktreeCleaned", "detection", "changedFiles", "selectedTests", "exitCode",
            "durationSec", "summary", "reason", "startedAt", "finishedAt",
        )
        if k in receipt
    }
    sha = str(receipt.get("sha") or "").lower()
    with store.lock:
        t = store.state["threads"].get(tid)
        if t is not None:
            waiting = t.get("waitingWinVerify")
            if isinstance(waiting, dict) and (not run_id or waiting.get("id") == run_id):
                t.pop("waitingWinVerify", None)
                if t.get("status") == "working" and tid not in store.procs and t.get("run") != "running":
                    t["status"] = "need"
                if str(t.get("needs") or "").startswith(("running Windows staging verification", "checking Windows staging verification")):
                    t["needs"] = ""
            t["winVerify"] = compact
            if sha:
                by_sha = dict(t.get("winVerifyBySha") or {}) if isinstance(t.get("winVerifyBySha"), dict) else {}
                by_sha[sha] = {
                    "id": receipt.get("id", ""),
                    "repo": receipt.get("repo", ""),
                    "branch": receipt.get("branch", ""),
                    "ok": bool(receipt.get("ok")),
                    "status": str(receipt.get("status") or ""),
                    "summary": str(receipt.get("summary") or ""),
                    "finishedAt": str(receipt.get("finishedAt") or ""),
                }
                if len(by_sha) > MAX_BY_SHA:
                    keep = list(by_sha.keys())[-MAX_BY_SHA:]
                    by_sha = {k: by_sha[k] for k in keep}
                t["winVerifyBySha"] = by_sha
            t["updated"] = store.now()
    store.log_decision({
        "thread": tid,
        "decision": f"win-verify-{receipt.get('status', 'unknown')}",
        "source": "rule",
        "repo": receipt.get("repo", ""),
        "branch": receipt.get("branch", ""),
        "sha": sha,
        "ok": bool(receipt.get("ok")),
        "run_id": receipt.get("id", ""),
        "duration_s": receipt.get("durationSec", 0.0),
        "worktree_cleaned": bool(receipt.get("worktreeCleaned")),
        "summary": textrules.short(str(receipt.get("summary") or ""), 200),
    })
    store.save_and_push()


def receipt_for(tid: str, repo: str, sha: str) -> dict[str, Any] | None:
    """Return the recorded verification receipt summary for (tid, repo, sha), or None."""
    sha = (sha or "").strip().lower()
    if not sha:
        return None
    with store.lock:
        t = store.state["threads"].get(tid) or {}
        by_sha = t.get("winVerifyBySha")
        if isinstance(by_sha, dict) and sha in by_sha and isinstance(by_sha[sha], dict):
            entry = dict(by_sha[sha])
            if not repo or str(entry.get("repo") or "").lower() == repo.lower():
                return entry
        latest = t.get("winVerify")
        if isinstance(latest, dict) and str(latest.get("sha") or "").lower() == sha:
            if not repo or str(latest.get("repo") or "").lower() == repo.lower():
                return dict(latest)
    return None


def reply_text(receipt: dict[str, Any]) -> str:
    """Format a structured, fenced pass/fail verification receipt for the originating cloud thread."""
    status_tag = "PASS" if receipt.get("ok") else str(receipt.get("status") or "FAIL").upper()
    tests_str = ", ".join(receipt.get("selectedTests") or ()) or "(none)"
    lines = [
        f"WINDOWS VERIFY RECEIPT: {status_tag}",
        f"id: {receipt.get('id', '')}",
        f"repo: {receipt.get('repo', '')}",
        f"branch: {receipt.get('branch', '')}",
        f"sha: {receipt.get('sha', '')}",
        f"platform: {receipt.get('platform', '')}",
        f"mode: {receipt.get('mode', '')}",
        f"worktree_cleaned: {'true' if receipt.get('worktreeCleaned') else 'false'}",
        f"duration_s: {receipt.get('durationSec', 0.0)}",
        f"tests: {tests_str}",
        f"summary: {receipt.get('summary', '')}",
    ]
    det = receipt.get("detection") or {}
    if isinstance(det, dict) and det.get("reasons"):
        lines.append("detected: " + "; ".join(str(r) for r in det["reasons"]))
    if receipt.get("reason") and not receipt.get("ok"):
        lines.append(f"reason: {receipt['reason']}")
    tail = str(receipt.get("outputTail") or "").strip()
    if tail:
        marker = fence.new_marker()
        lines.append("")
        lines.append(fence.block("Windows staging verification output", tail[-OUTPUT_TAIL_CHARS:], marker))
    lines.append("")
    sha_short = str(receipt.get("sha") or "")[:10] or "(unknown)"
    if receipt.get("ok"):
        lines.append(
            f"Windows staging verification passed for head {sha_short}. "
            "You may now open or update the pull request and request merge with a MERGE REQUEST line when CI is green."
        )
    elif receipt.get("status") == "refused":
        lines.append(
            f"Windows staging verification was refused: {receipt.get('reason') or receipt.get('summary')}. "
            "Address the refusal condition and emit a new WINDOWS VERIFY REQUEST line when ready."
        )
    else:
        lines.append(
            f"Windows staging verification failed for head {sha_short}. "
            "Fix the Windows failure on your feature branch, commit and push the new head, and emit a new "
            f"`WINDOWS VERIFY REQUEST: {receipt.get('repo', '')}@{receipt.get('branch', '')} <new-40-char-sha>` line."
        )
    return "\n".join(lines)


def merge_gate_reason(tid: str, repo: str, pr: int, sha: str, info: dict[str, Any]) -> str:
    """Defense-in-depth gate for cloudmerge: block merging unverified or failed Windows changes."""
    if not require_pass_for_merge():
        return ""
    sha = (sha or "").strip().lower()
    with store.lock:
        t = dict(store.state["threads"].get(tid) or {})
    waiting = t.get("waitingWinVerify")
    if isinstance(waiting, dict) and str(waiting.get("sha") or "").lower() in ("", sha):
        return (f"Windows staging verification is currently running for head {sha[:10]}; "
                "wait for its WINDOWS VERIFY RECEIPT before merging")
    rec = receipt_for(tid, repo, sha)
    if rec is not None:
        if rec.get("ok"):
            return ""
        if rec.get("status") in ("failed", "timeout", "error"):
            return (f"Windows staging verification {rec['status']} for head {sha[:10]} "
                    f"({textrules.short(str(rec.get('summary') or ''), 140)}); fix and re-verify before merging")
    target_staging = staging_dir()
    branch = str(info.get("headRefName") or "")
    if target_staging is None or not _safe_branch(branch):
        return ""
    if validate_staging_dir(target_staging, thread_cwd=str(t.get("cwd") or "")) or not _repo_matches_staging(target_staging, repo):
        return ""
    rc_fetch, _ = _git(target_staging, "fetch", "--no-tags", "origin", f"refs/heads/{branch}", timeout=60.0)
    if rc_fetch != 0:
        return ""
    rc_head, fetched_sha = _git(target_staging, "rev-parse", "--verify", "FETCH_HEAD^{commit}", timeout=15.0)
    if rc_head != 0 or fetched_sha.lower() != sha:
        return ""
    changed, diff_text = _diff_for_commit(target_staging, sha)
    det = needs_windows_verification(changed, diff_text)
    if not det["required"]:
        return ""
    reasons = "; ".join(det["reasons"])
    return (f"pull request #{pr} head {sha[:10]} modifies Windows-specific code ({reasons}) and has no passing "
            f"Windows staging verification receipt; emit `WINDOWS VERIFY REQUEST: {repo}@{branch} {sha}` and wait "
            "for a PASS receipt before MERGE REQUEST")


def _candidate_branch_for_auto(tid: str, t: dict[str, Any], answer: str) -> tuple[str, str]:
    """Best-effort (repo, branch) for auto-detection on a finishing cloud turn."""
    cwd = str(t.get("cwd") or "")
    repo = policy.repo_identity(cwd) if cwd else ""
    if not repo:
        m_pr = PR_URL_RE.search(answer or "")
        if m_pr:
            repo = m_pr.group(1)
    if not repo:
        return "", ""
    own = sorted(b for b in ownbranches.of(tid) if _safe_branch(b))
    if own:
        return repo, own[-1]
    return "", ""


def _should_auto_check(tid: str, t: dict[str, Any], msg: dict[str, Any]) -> tuple[str, str]:
    """Return (repo, branch) when a finished cloud turn should be checked for Windows changes."""
    if not auto_detect_enabled() or not t.get("cloud"):
        return "", ""
    answer = str(msg.get("answer") or "")
    if not answer:
        return "", ""
    from . import cloudmerge
    summ = textrules.parse_summary(answer)
    wants_completion = (
        bool(cloudmerge.parse(answer))
        or (summ.get("goal_reached") or "").lower().startswith("yes")
        or bool(PR_URL_RE.search(answer))
    )
    if not wants_completion:
        return "", ""
    return _candidate_branch_for_auto(tid, t, answer)


def _claim_thread(tid: str) -> bool:
    with _ACTIVE_GUARD:
        if tid in _ACTIVE_THREADS:
            return False
        _ACTIVE_THREADS.add(tid)
        return True


def _release_thread(tid: str) -> None:
    with _ACTIVE_GUARD:
        _ACTIVE_THREADS.discard(tid)


def _work_requests(tid: str, reqs: list[VerifyRequest], run_id: str) -> None:
    from . import threads
    parts: list[str] = []
    try:
        for idx, req in enumerate(reqs):
            rid = run_id if idx == 0 else ("wv-" + uuid.uuid4().hex[:8])
            try:
                receipt = verify_branch(
                    tid, req.repo, req.branch, req.sha,
                    tests=req.tests, mode=req.mode, trigger="request", run_id=rid,
                )
            except Exception as exc:
                receipt = _make_receipt(
                    run_id=rid, tid=tid, repo=req.repo, branch=req.branch, sha=req.sha,
                    trigger="request", mode=req.mode, status_name="error", ok=False,
                    staging_path=staging_dir(), wt_path=None, worktree_cleaned=True,
                    detection={"required": False, "paths": [], "markers": [], "reasons": []},
                    changed_files=[], selected_tests=[], command=[], exit_code=None,
                    duration_s=0.0, summary=f"helper error ({type(exc).__name__})",
                    output_tail="", reason=f"the board hit an error ({type(exc).__name__}: {exc})",
                    started_at=store.now(), finished_at=store.now(),
                )
            record_receipt(tid, receipt, run_id=run_id)
            parts.append(reply_text(receipt))
    finally:
        with store.lock:
            t = store.state["threads"].get(tid)
            if t and isinstance(t.get("waitingWinVerify"), dict) and t["waitingWinVerify"].get("id") == run_id:
                t.pop("waitingWinVerify", None)
        _release_thread(tid)
        store.save_and_push()
    if parts:
        threads.enqueue(tid, "\n\n".join(parts), auto=True, by_orch=True, orch_kind="win-verify")


def _work_auto_check(tid: str, msg: dict[str, Any], repo: str, branch: str, run_id: str) -> None:
    from . import cloudmerge, decisions, status, threads
    sent_receipt = False
    try:
        cfg = settings()
        target_staging = staging_dir()
        if (
            target_staging is not None
            and (sys.platform == "win32" or cfg["allow_non_windows"])
            and not validate_staging_dir(target_staging)
            and _repo_matches_staging(target_staging, repo)
        ):
            rc_fetch, _ = _git(target_staging, "fetch", "--no-tags", "origin", f"refs/heads/{branch}", timeout=60.0)
            rc_head, fetched_sha = (
                _git(target_staging, "rev-parse", "--verify", "FETCH_HEAD^{commit}", timeout=15.0)
                if rc_fetch == 0 else (1, "")
            )
            fetched_sha = fetched_sha.lower() if rc_head == 0 else ""
            if fetched_sha and receipt_for(tid, repo, fetched_sha) is None:
                changed, diff_text = _diff_for_commit(target_staging, fetched_sha)
                det = needs_windows_verification(changed, diff_text)
                if det["required"]:
                    receipt = verify_branch(
                        tid, repo, branch, fetched_sha,
                        trigger="auto", mode="targeted", staging=target_staging, run_id=run_id,
                    )
                    record_receipt(tid, receipt, run_id=run_id)
                    threads.enqueue(tid, reply_text(receipt), auto=True, by_orch=True, orch_kind="win-verify")
                    sent_receipt = True
    except Exception as exc:
        logging.getLogger(__name__).warning("winverify auto-check failed for %s (%s)", tid, type(exc).__name__)
    finally:
        resume_decide = False
        run_cloudmerge = False
        with store.lock:
            t = store.state["threads"].get(tid)
            if t and isinstance(t.get("waitingWinVerify"), dict) and t["waitingWinVerify"].get("id") == run_id:
                t.pop("waitingWinVerify", None)
                if not sent_receipt:
                    if str(t.get("needs") or "").startswith("checking Windows staging verification"):
                        t["needs"] = ""
                    if t.get("status") != "done" and tid not in store.procs and t.get("run") != "running":
                        if cloudmerge.parse(str(msg.get("answer") or "")):
                            run_cloudmerge = True
                        elif (
                            status.is_latest(tid, msg)
                            and not any(m["thread"] == tid and m["state"] == "queued" for m in store.state["messages"])
                        ):
                            t["deciding"] = True
                            t["status"] = "working"
                            t["needs"] = status.DECIDING_NOTE
                            resume_decide = True
            _release_thread(tid)
        store.save_and_push()
        if run_cloudmerge:
            with store.lock:
                cloudmerge.handle(tid, msg)
        elif resume_decide:
            summ = textrules.parse_summary(str(msg.get("answer") or ""))
            threading.Thread(target=decisions.decide_next, args=(tid, msg, summ), daemon=True).start()


def handle(tid: str, msg: dict[str, Any]) -> bool:
    """Inspect a finished cloud run under `store.lock`; dispatch Windows staging verification if triggered.

    Returns True when a verification helper (or auto-check) was dispatched for this message.
    """
    if msg.get("state") != "answered" or msg.get("review") or msg.get("winVerifyAsked"):
        return False
    t = store.state["threads"].get(tid)
    if not t or tid == "ORCH" or not t.get("cloud"):
        return False
    reqs = parse(str(msg.get("answer") or ""))
    if reqs:
        if not _claim_thread(tid):
            return False
        run_id = "wv-" + uuid.uuid4().hex[:8]
        first = reqs[0]
        msg["winVerifyAsked"] = True
        t["waitingWinVerify"] = {
            "id": run_id,
            "repo": first.repo,
            "branch": first.branch,
            "sha": first.sha,
            "trigger": "request",
            "startedAt": store.now(),
        }
        t["status"] = "working"
        t["needs"] = f"running Windows staging verification for {first.branch} ({first.sha[:10]})…"
        threading.Thread(target=_work_requests, args=(tid, reqs, run_id), daemon=True).start()
        return True

    repo, branch = _should_auto_check(tid, t, msg)
    if not repo or not branch:
        return False
    if not _claim_thread(tid):
        return False
    run_id = "wv-" + uuid.uuid4().hex[:8]
    msg["winVerifyAsked"] = True
    t["waitingWinVerify"] = {
        "id": run_id,
        "repo": repo,
        "branch": branch,
        "sha": "",
        "trigger": "auto",
        "startedAt": store.now(),
    }
    t["status"] = "working"
    t["needs"] = f"checking Windows staging verification for {branch}…"
    threading.Thread(target=_work_auto_check, args=(tid, msg, repo, branch, run_id), daemon=True).start()
    return True


def trigger_api(
    tid: str,
    repo: str,
    branch: str,
    sha: str = "",
    *,
    tests: list[str] | None = None,
    mode: str = "targeted",
    notify: bool = True,
) -> tuple[int, dict[str, Any]]:
    """HTTP API entry point (`POST /api/threads/win-verify`) to start bounded verification asynchronously."""
    if mode not in ("targeted", "smoke"):
        return 400, {"error": "mode must be 'targeted' or 'smoke'"}
    if not repo or "/" not in repo:
        return 400, {"error": "repo must be in owner/repo format"}
    if not _safe_branch(branch):
        return 400, {"error": f"branch {branch!r} is protected or invalid"}
    if sha and not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
        return 400, {"error": "sha must be a 40-character hex commit SHA"}
    test_tuple = tuple(tests or ())
    with store.lock:
        t = store.state["threads"].get(tid)
        if not t or tid == "ORCH":
            return 404, {"error": "no such thread"}
        if t.get("waitingWinVerify"):
            return 409, {"error": "Windows staging verification is already running for this thread"}
        if not _claim_thread(tid):
            return 409, {"error": "Windows staging verification is already running for this thread"}
        run_id = "wv-" + uuid.uuid4().hex[:8]
        t["waitingWinVerify"] = {
            "id": run_id,
            "repo": repo,
            "branch": branch,
            "sha": sha.lower(),
            "trigger": "api",
            "startedAt": store.now(),
        }
        t["status"] = "working"
        t["needs"] = f"running Windows staging verification for {branch}…"
    store.save_and_push()

    def _run() -> None:
        from . import threads
        receipt: dict[str, Any] | None = None
        try:
            receipt = verify_branch(
                tid, repo, branch, sha.lower(),
                tests=test_tuple, mode=mode, trigger="api", run_id=run_id,
            )
            record_receipt(tid, receipt, run_id=run_id)
        finally:
            with store.lock:
                cur = store.state["threads"].get(tid)
                if cur and isinstance(cur.get("waitingWinVerify"), dict) and cur["waitingWinVerify"].get("id") == run_id:
                    cur.pop("waitingWinVerify", None)
                    if cur.get("status") == "working" and tid not in store.procs and cur.get("run") != "running":
                        cur["status"] = "need"
                        if str(cur.get("needs") or "").startswith("running Windows staging verification"):
                            cur["needs"] = ""
            _release_thread(tid)
            store.save_and_push()
        if notify and receipt is not None:
            threads.enqueue(tid, reply_text(receipt), auto=True, by_orch=True, orch_kind="win-verify")

    threading.Thread(target=_run, daemon=True).start()
    return 202, {"ok": True, "id": run_id, "thread": tid, "repo": repo, "branch": branch, "sha": sha.lower()}


def status_view(tid: str) -> dict[str, Any]:
    """Snapshot for `GET /api/threads/win-verify?thread=<tid>`. Call under `store.lock`."""
    cfg = settings()
    t = store.state["threads"].get(tid)
    if not t:
        return {"error": "no such thread"}
    return {
        "thread": tid,
        "configured": bool(cfg["enabled"]),
        "stagingDir": str(cfg["staging_dir"]),
        "platform": sys.platform,
        "waiting": t.get("waitingWinVerify") if isinstance(t.get("waitingWinVerify"), dict) else None,
        "latest": t.get("winVerify") if isinstance(t.get("winVerify"), dict) else None,
        "bySha": dict(t.get("winVerifyBySha") or {}) if isinstance(t.get("winVerifyBySha"), dict) else {},
    }
