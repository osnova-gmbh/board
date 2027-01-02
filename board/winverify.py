"""Bounded local Windows staging verification helper for Linux cloud threads.

A Linux cloud session cannot run Windows-only checks (Win32 APIs, ACLs, restart scripts,
board_env, cmd/ps1 shims, or Windows worktree/process behavior). When a cloud branch touches
Windows-specific paths/code or the cloud agent explicitly requests verification before opening
or merging a PR, it commits and pushes its feature branch and emits:

    WINDOWS VERIFY REQUEST: owner/repo@branch <40-char-sha> [tests=tests/test_a.py,...] [mode=targeted|smoke]

Security invariants enforced here:
  1. Enablement & read-only enforcement: disabled config, read-only (`plan`), probe, and review
     threads are always refused before any git or runner I/O.
  2. Proven branch ownership: branches must not be protected, must not be claimed by another
     thread, and must be proven owned by the requesting thread (via `ownbranches.saved_push_evidence`
     for native cloud providers or `ownbranches.of` for non-native threads).
  3. Isolated staging checkout: never mutates the running Main checkout, any checkout sharing
     Main's git common-dir, UNC paths, port 7820, or the staging checkout's own working tree/HEAD.
  4. Trusted runners & isolated execution: never executes interpreters from inside the untrusted
     worktree; builds pytest env from a strict minimal allowlist with isolated HOME/TEMP/BOARD_DATA
     and blackholed non-loopback proxy variables; bounds captured stdout/stderr in memory.
  5. Meaningful coverage & fail-closed gating: requires exit code 0 with >= 1 passed test, keeps
     required auto-mapped Windows tests when Windows paths/diff are present, and fails closed on
     verification errors, diff/fetch errors, or worktree cleanup failures.
  6. Safe cleanup & sanitized receipts: never follows symlinks or Windows junctions/reparse points
     during cleanup; redacts secrets and fences all untrusted receipt details with `board/fence.py`.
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

from . import fence, ownbranches, policy, store, textrules
from .core import config
from .engines.caps import ANTIGRAVITY, CODEX

# Explicit cloud-to-PC verification signal:
#   WINDOWS VERIFY REQUEST: owner/repo@feature_branch <40-char-sha> [tests=...] [mode=targeted|smoke]
# Underscores are valid anywhere in branch names (e.g., _win_fix, feat/win_acl_fix).
REQUEST = re.compile(
    r"(?im)^[ \t>*_`-]*WINDOWS[ \t]+VERIFY[ \t]+REQUEST[*_`]*[ \t]*:[ \t*`]*"
    r"([\w.-]+/[\w.-]+)@([A-Za-z0-9_][A-Za-z0-9._/-]*)[*`]*[ \t]+[*`]*([0-9a-f]{40,64})\b([^\r\n]*)"
)
PROTECTED = re.compile(r"^(?:main|master|staging|production|prod|release.*)$", re.I)
SAFE_BRANCH = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}$")
SAFE_TEST_SPEC = re.compile(r"^tests/[A-Za-z0-9_./-]+\.py(?:::[A-Za-z0-9_.\[\]-]+)?$")
PR_URL_RE = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d{1,7})\b", re.I)
MAX_REQUESTS = 2
DEFAULT_TIMEOUT_S = 300
MIN_TIMEOUT_S = 10
MAX_TIMEOUT_S = 900
DEFAULT_MAX_TESTS = 12
OUTPUT_TAIL_CHARS = 3000
MAX_CAPTURE_BYTES = 64 * 1024
CAPTURE_HEAD_BYTES = 16 * 1024
CAPTURE_TAIL_BYTES = MAX_CAPTURE_BYTES - CAPTURE_HEAD_BYTES
MAX_BY_SHA = 8
FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

# Strict allowlist of non-secret OS runtime variables passed into the isolated pytest runner.
SAFE_HOST_ENV_KEYS: frozenset[str] = frozenset({
    "PATH",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "SYSTEMDRIVE",
    "OS",
    "PROCESSOR_ARCHITECTURE",
    "NUMBER_OF_PROCESSORS",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "TZ",
})

# Secret patterns redacted before storing or returning untrusted test/git output.
SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED:PRIVATE_KEY]"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{20,})\b"), "[REDACTED:GH_TOKEN]"),
    (re.compile(r"\b(?:sk-ant-[A-Za-z0-9_-]{12,}|sk-[A-Za-z0-9_-]{16,})\b"), "[REDACTED:API_KEY]"),
    (re.compile(r"\b(?:AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16}|whsec_[A-Za-z0-9+/=_-]{12,})\b"), "[REDACTED:SECRET]"),
    (re.compile(r"(?i)\bBearer[ \t]+[A-Za-z0-9._~+/=-]{8,}"), "Bearer [REDACTED]"),
    (re.compile(r"(?im)^([ \t]*(?:Authorization|Cookie|Set-Cookie|X-Api-Key|Proxy-Authorization)[ \t]*:)[ \t]*[^\r\n]+"), r"\1 [REDACTED]"),
    (re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|session[_-]?token)(\s*[:=]\s*['\"]?)([^\s'\",;]{6,})"), r"\1\2[REDACTED]"),
)

# Paths that always warrant Windows staging verification when modified by a cloud branch.
WINDOWS_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("windows-script", re.compile(r"(?i)\.(?:cmd|bat|ps1)$")),
    ("board-env", re.compile(r"(?i)^scripts/board_env\.py$")),
    ("test-shard", re.compile(r"(?i)^scripts/test_shard\.py$")),
    ("pre-pr-check", re.compile(r"(?i)^scripts/pre_pr_check\.py$")),
    ("windows-hook-or-runner", re.compile(r"(?i)^(?:board/gates/(?:policy_hook|pi_gate)\.py|(?:board/runners/)?[^/]*_runner\.py)$")),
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
    "board/fsguard.py": ("tests/test_self_cleanup.py",),
    "board/selfupdate.py": ("tests/test_self_update.py", "tests/test_selfupdate_canary_wave4a.py"),
    "board/app.py": ("tests/test_restart_continue_engines.py", "tests/test_windows_codex_restart.py"),
    "board/config.py": ("tests/test_windows_codex_restart.py", "tests/test_dual_environment_workflow.py"),
    "board/core/app.py": ("tests/test_restart_continue_engines.py", "tests/test_windows_codex_restart.py"),
    "board/core/config.py": ("tests/test_windows_codex_restart.py", "tests/test_dual_environment_workflow.py"),
    "board/cloudmerge.py": ("tests/test_cloud_merge.py", "tests/test_cloud_merge_repeated_requests.py",
                           "tests/test_cloud_merge_repeated_refusals.py", "tests/test_windows_staging_verify.py"),
    "board/winverify.py": ("tests/test_windows_staging_verify.py",),
    "board/gates/policy_hook.py": ("tests/test_policy_hook.py",),
    "board/gates/pi_gate.py": ("tests/test_pi_engine.py",),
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


def _redact_secrets(text: str) -> str:
    """Redact common credential/token/cookie/private-key patterns and control characters."""
    out = str(text or "")
    for pat, repl in SECRET_PATTERNS:
        out = pat.sub(repl, out)
    # Strip ASCII control characters other than newline/tab.
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", out)


def _single_line_safe(value: object, limit: int = 200) -> str:
    cleaned = " ".join(_redact_secrets(str(value or "")).split())
    return cleaned[:limit]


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
            if len(out) == MAX_REQUESTS:
                break
    return out


def _git(cwd: pathlib.Path, *args: str, timeout: float = 60.0) -> tuple[int, str]:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    # A Board started by a hook can inherit pointers into the live checkout.
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE"):
        env.pop(key, None)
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


def _is_within(child: pathlib.Path, parent: pathlib.Path) -> bool:
    nc = os.path.normcase(os.path.abspath(str(child)))
    np = os.path.normcase(os.path.abspath(str(parent))).rstrip("\\/")
    return nc == np or nc.startswith(np + os.sep)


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
    if (main_resolved / ".git").exists() and main_common is None:
        return "could not inspect git metadata of the running Main checkout"
    if _is_within(staging_common, main_resolved) or (main_common and _same_or_nested(staging_common, main_common)):
        return f"refusing staging_dir {resolved}: it shares git storage with the running Main checkout ({main_resolved})"
    dotenv = resolved / ".env"
    if dotenv.is_file():
        try:
            env_vals = config.parse_dotenv(dotenv.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError):
            return "could not read staging .env to exclude Main port"
        if env_vals.get("BOARD_PORT", "").strip() == "7820":
            return f"refusing staging_dir {resolved}: its .env targets Main port 7820"
    return ""


def _staging_repo_identity(staging: pathlib.Path) -> tuple[str, str]:
    """Return (repo_identity, remote_url) for `staging` origin, or ('', '') on failure."""
    rc, remote_url = _git(staging, "remote", "get-url", "origin", timeout=15.0)
    if rc != 0 or not remote_url:
        return "", ""
    ident = policy.repo_identity(str(staging))
    return ident.lower(), remote_url


def _repo_matches_staging(staging: pathlib.Path, repo: str) -> bool:
    """Verify `staging` origin matches `repo` (owner/repo, case-insensitive)."""
    ident, remote_url = _staging_repo_identity(staging)
    if not remote_url:
        return False
    if ident:
        return ident == repo.lower()
    return False


def _is_link_or_reparse(path: pathlib.Path) -> bool:
    """True if `path` is a POSIX symlink or Windows symlink/junction/reparse point."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = int(getattr(st, "st_file_attributes", 0) or 0)
    return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)


def _unlink_link_only(path: pathlib.Path) -> None:
    """Remove a symlink or Windows directory junction without touching its target."""
    try:
        os.unlink(path)
        return
    except OSError:
        pass
    # On Windows, directory junctions are removed with os.rmdir (never descending into target).
    with suppress(OSError):
        os.rmdir(path)


def _has_pytest(py_exe: str) -> bool:
    try:
        r = subprocess.run(
            [py_exe, "-I", "-m", "pytest", "--version"],
            env=config.clean_env(strip_session=True),
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _trusted_runner_candidate(raw: str, *, worktree: pathlib.Path, staging: pathlib.Path) -> str:
    """Validate that a Python runner executable is trusted and never lives inside the untrusted worktree."""
    if not raw or config.is_unc(raw):
        return ""
    if config.refused_exe(raw):
        return ""
    p = pathlib.Path(raw).expanduser()
    try:
        resolved = p.resolve(strict=True)
    except OSError:
        return ""
    if not resolved.is_file() or config.is_unc(str(resolved)) or config.refused_exe(str(resolved)):
        return ""
    wt_resolved = worktree.resolve()
    wt_root = (staging / ".worktrees").resolve()
    # Never run an interpreter located inside the untrusted detached worktree or worktrees folder.
    if _is_within(p, wt_resolved) or _is_within(resolved, wt_resolved) or _is_within(p, wt_root) or _is_within(resolved, wt_root):
        return ""
    # Preserve the validated venv symlink path (argv[0]) so Python activates its trusted pyvenv.cfg.
    return os.path.abspath(str(p))


def _find_trusted_python(worktree: pathlib.Path, staging: pathlib.Path, configured: str = "") -> tuple[list[str], str]:
    """Resolve a trusted Python interpreter with pytest, NEVER reading from inside `worktree`."""
    raw_candidates: list[str] = []
    if configured:
        cand = _trusted_runner_candidate(configured, worktree=worktree, staging=staging)
        if not cand:
            return [], f"configured windows_staging_verify.python is untrusted or invalid: {configured!r}"
        raw_candidates.append(cand)
    staging_venv = staging / ".venv" / ("Scripts" if os.name == "nt" else "bin") / ("python.exe" if os.name == "nt" else "python")
    if staging_venv.exists() and not _is_link_or_reparse(staging / ".venv"):
        cand = _trusted_runner_candidate(str(staging_venv), worktree=worktree, staging=staging)
        if cand:
            raw_candidates.append(cand)
    sys_cand = _trusted_runner_candidate(sys.executable, worktree=worktree, staging=staging)
    if sys_cand:
        raw_candidates.append(sys_cand)
    for cand in dict.fromkeys(raw_candidates):
        if _has_pytest(cand):
            return [cand], ""
    return [], "no trusted Python interpreter with pytest is available for Windows staging verification"


def _safe_scrub_links_and_writable(root: pathlib.Path) -> None:
    """Remove links/junctions inside `root` without following targets, and make real files writable."""
    if not os.path.lexists(root) or _is_link_or_reparse(root):
        return
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        base = pathlib.Path(dirpath)
        if _is_link_or_reparse(base):
            dirnames[:] = []
            continue
        keep_dirs: list[str] = []
        for d in dirnames:
            dpath = base / d
            if _is_link_or_reparse(dpath):
                _unlink_link_only(dpath)
                continue
            with suppress(OSError):
                st = os.lstat(dpath)
                if not (st.st_mode & stat.S_IWRITE):
                    os.chmod(dpath, st.st_mode | stat.S_IWRITE)
            keep_dirs.append(d)
        dirnames[:] = keep_dirs
        for name in filenames:
            fpath = base / name
            if _is_link_or_reparse(fpath):
                _unlink_link_only(fpath)
                continue
            with suppress(OSError):
                st = os.lstat(fpath)
                if st.st_nlink == 1 and not stat.S_ISLNK(st.st_mode) and not (st.st_mode & stat.S_IWRITE):
                    os.chmod(fpath, st.st_mode | stat.S_IWRITE)


def _unregistered(staging: pathlib.Path, wt_path: pathlib.Path) -> bool:
    rc, listing = _git(staging, "worktree", "list", "--porcelain", "-z", timeout=15.0)
    return rc == 0 and not any(
        pathlib.Path(field[9:]) == wt_path for field in listing.split("\0") if field.startswith("worktree ")
    )


def _remove_worktree(staging: pathlib.Path, wt_path: pathlib.Path) -> bool:
    """Remove only the exact detached worktree created for this run (never global prune or link traversal)."""
    wt_root = staging / ".worktrees"
    if _is_link_or_reparse(wt_root):
        return False
    # Windows TEMP can use a short account name while staging_dir() resolves
    # to the long path. Resolve parents only, never follow the worktree leaf.
    wt_root = wt_root.resolve()
    if wt_path.parent.resolve() != wt_root or wt_path.name in ("", ".", ".."):
        return False
    wt_path = wt_root / wt_path.name
    if not os.path.lexists(wt_path):
        # The test process may already have removed the directory, leaving Git metadata.
        _git(staging, "worktree", "remove", "--force", str(wt_path), timeout=15.0)
        return _unregistered(staging, wt_path)
    if _is_link_or_reparse(wt_path):
        _unlink_link_only(wt_path)
        _git(staging, "worktree", "remove", "--force", str(wt_path), timeout=15.0)
        return not os.path.lexists(wt_path) and _unregistered(staging, wt_path)

    deadline = time.monotonic() + 5.0
    while True:
        _safe_scrub_links_and_writable(wt_path)
        rc, _out = _git(staging, "worktree", "remove", "--force", str(wt_path), timeout=30.0)
        if rc == 0 and not os.path.lexists(wt_path):
            return _unregistered(staging, wt_path)
        if time.monotonic() >= deadline:
            break
        time.sleep(0.15)
    if os.path.lexists(wt_path) and not _is_link_or_reparse(wt_path):
        _safe_scrub_links_and_writable(wt_path)
        with suppress(OSError):
            shutil.rmtree(wt_path)
    _git(staging, "worktree", "remove", "--force", str(wt_path), timeout=15.0)
    return not os.path.lexists(wt_path) and _unregistered(staging, wt_path)


def _fetch_head(staging: pathlib.Path, branch: str) -> tuple[str, str]:
    """Pin each fetch to a private ref. Concurrent checks never share FETCH_HEAD."""
    ref = "refs/board-winverify/" + uuid.uuid4().hex
    try:
        rc, output = _git(staging, "fetch", "--no-tags", "--no-write-fetch-head", "--refmap=",
                          "origin", f"refs/heads/{branch}:{ref}", timeout=60.0)
        if rc:
            return "", f"could not fetch {branch} in staging: {_single_line_safe(output, 160)}"
        rc, sha = _git(staging, "rev-parse", "--verify", f"{ref}^{{commit}}", timeout=15.0)
        if rc or not re.fullmatch(r"[a-f0-9]{40,64}", sha):
            return "", f"could not resolve fetched commit for {branch}"
        return sha, ""
    finally:
        _git(staging, "update-ref", "-d", ref, timeout=15.0)


def _diff_for_commit(staging: pathlib.Path, target_sha: str) -> tuple[list[str], str, str]:
    """Require a fresh base and real common ancestor, including in shallow clones."""
    base_ref, error = _fetch_head(staging, "main")
    if error:
        return [], "", error
    rc_mb, base = _git(staging, "merge-base", base_ref, target_sha, timeout=15.0)
    if rc_mb or not base:
        return [], "", "could not determine merge base with origin/main"
    rc_names, names_out = _git(
        staging, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z", base, target_sha, timeout=20.0
    )
    if rc_names != 0:
        return [], "", f"git diff --name-only failed in staging: {_single_line_safe(names_out, 180)}"
    changed = [line for line in names_out.split("\0") if line]
    rc_diff, diff_out = _git(
        staging, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "-U1", base, target_sha, timeout=30.0
    )
    if rc_diff != 0:
        return changed, "", f"git diff failed in staging: {_single_line_safe(diff_out, 180)}"
    return changed, diff_out, ""


def _auto_targeted_tests(worktree: pathlib.Path, changed_files: list[str]) -> list[str]:
    selected: list[str] = []

    def add_if_exists(rel: str) -> None:
        rel = rel.replace("\\", "/")
        cand = worktree / rel
        if (_safe_test_spec(rel) == rel and rel not in selected and cand.is_file()
                and not _is_link_or_reparse(cand) and _is_within(cand.resolve(), worktree.resolve())):
            selected.append(rel)

    for rel in changed_files:
        if rel.startswith("tests/") and not rel.startswith("tests/browser/") and rel.endswith(".py"):
            if pathlib.Path(rel).name.startswith("test_"):
                add_if_exists(rel)
        for mapped in TARGET_TEST_MAP.get(rel, ()):
            add_if_exists(mapped)
        if rel.endswith(".py") and not rel.startswith("tests/"):
            stem = pathlib.Path(rel).stem
            if stem and stem != "__init__":
                add_if_exists(f"tests/test_{stem}.py")
                tests_dir = worktree / "tests"
                if tests_dir.is_dir():
                    for cand in sorted(tests_dir.glob(f"test_*{stem}*.py")):
                        add_if_exists(cand.relative_to(worktree).as_posix())
    return selected


def select_tests(
    worktree: pathlib.Path,
    changed_files: list[str],
    *,
    requested_tests: tuple[str, ...] = (),
    mode: str = "targeted",
    max_tests: int = DEFAULT_MAX_TESTS,
    windows_required: bool = False,
) -> tuple[list[str], str, str]:
    """Select bounded pytest targets inside `worktree`.

    When `windows_required` is True, required auto-mapped Windows tests for the changed
    files are always preserved even if the cloud agent also requested extra tests.
    """
    wt_resolved = worktree.resolve()
    if _is_link_or_reparse(worktree / "tests"):
        return [], mode, "tests directory is a link or reparse point"
    auto_selected = _auto_targeted_tests(worktree, changed_files)
    if windows_required and len(auto_selected) > max_tests:
        return [], mode, "required targets exceed max_tests; narrow the change or raise the configured limit"

    if len(requested_tests) > max_tests:
        return [], mode, "requested tests exceed max_tests"
    if requested_tests:
        validated: list[str] = []
        for raw in requested_tests:
            spec = _safe_test_spec(raw)
            if not spec:
                return [], "explicit", f"invalid test target {raw!r}: must be a relative path under tests/*.py"
            file_part = spec.split("::", 1)[0]
            raw_path = worktree / file_part
            if _is_link_or_reparse(raw_path):
                return [], "explicit", f"requested test file is a symlink/reparse point: {file_part}"
            target_path = raw_path.resolve()
            if not _is_within(target_path, wt_resolved) or not target_path.is_file():
                return [], "explicit", f"requested test file not found in detached worktree: {file_part}"
            if spec not in validated:
                validated.append(spec)
        if windows_required:
            # Never let a cloud request drop auto-mapped Windows coverage for changed Windows files.
            required_base = auto_selected or [
                p for p in DEFAULT_BOARD_WINDOWS_SMOKE if (worktree / p).is_file() and not _is_link_or_reparse(worktree / p)
            ]
            merged = list(dict.fromkeys([*required_base, *validated]))
            if len(merged) > max_tests:
                return [], mode, "combined test selection exceeds max_tests"
            return merged, "explicit+targeted" if required_base else "explicit", ""
        return validated[:max_tests], "explicit", ""

    if mode == "smoke":
        smoke_candidates = [
            p for p in DEFAULT_BOARD_WINDOWS_SMOKE if (worktree / p).is_file() and not _is_link_or_reparse(worktree / p)
        ]
        if smoke_candidates:
            required = auto_selected if windows_required else []
            return list(dict.fromkeys([*required, *smoke_candidates]))[:max_tests], "smoke", ""
        if windows_required and auto_selected:
            return auto_selected, "targeted", ""
        if (worktree / "tests").is_dir():
            discovered = sorted(
                p.relative_to(worktree).as_posix()
                for p in (worktree / "tests").glob("test_*.py")
                if p.is_file() and not _is_link_or_reparse(p) and _safe_test_spec(p.relative_to(worktree).as_posix())
            )
            if discovered:
                return discovered[:max_tests], "smoke", ""
        return [], "smoke", "no test files found under tests/ in detached worktree"

    selected = list(auto_selected)
    if not selected:
        for rel in DEFAULT_BOARD_WINDOWS_SMOKE:
            cand = worktree / rel
            if cand.is_file() and not _is_link_or_reparse(cand):
                selected.append(rel)
    if not selected and (worktree / "tests").is_dir():
        for cand in sorted((worktree / "tests").glob("test_*.py")):
            if cand.is_file() and not _is_link_or_reparse(cand) and _safe_test_spec(cand.relative_to(worktree).as_posix()):
                selected.append(cand.relative_to(worktree).as_posix())
    if not selected:
        return [], "targeted", "no runnable test files discovered under tests/ in detached worktree"
    return selected[:max_tests], "targeted", ""


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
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
    """Run pytest in `cwd` with bounded wall-clock timeout, bounded stdout capture, and clean teardown."""
    if RUNNER is not None:
        return RUNNER(cmd, cwd, env, timeout_s)
    popen_kw: dict[str, Any] = {
        "cwd": str(cwd),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
    }
    if os.name == "nt":
        popen_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | 0x00000200
    else:
        popen_kw["start_new_session"] = True
    try:
        proc = subprocess.Popen(cmd, **popen_kw)
    except OSError as exc:
        return -1, f"could not start test runner: {exc}", False

    head = bytearray()
    tail = bytearray()
    truncated = False

    def _drain() -> None:
        nonlocal truncated
        stream = proc.stdout
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                if len(head) < CAPTURE_HEAD_BYTES:
                    take = CAPTURE_HEAD_BYTES - len(head)
                    head.extend(chunk[:take])
                    rem = chunk[take:]
                else:
                    rem = chunk
                if rem:
                    tail.extend(rem)
                    if len(tail) > CAPTURE_TAIL_BYTES:
                        del tail[:-CAPTURE_TAIL_BYTES]
                        truncated = True
        finally:
            with suppress(OSError):
                stream.close()

    reader = threading.Thread(target=_drain, daemon=True)
    reader.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_tree(proc)
    reader.join(timeout=5.0)
    if truncated:
        raw_bytes = bytes(head) + b"\n...[output truncated]...\n" + bytes(tail)
    else:
        raw_bytes = bytes(head) + bytes(tail)
    text = raw_bytes.decode("utf-8", errors="replace")
    if timed_out:
        return -1, text + f"\n[winverify] timed out after {int(timeout_s)}s", True
    return int(proc.returncode or 0), text, False


def _parse_pytest_counts(output: str) -> dict[str, int]:
    """Extract pass/fail/error/skip counts from pytest's summary line."""
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    lines = [ln.strip() for ln in (output or "").splitlines() if ln.strip()]
    for ln in reversed(lines):
        if re.search(r"\b(?:passed|failed|error|errors|skipped|xfailed|no tests ran)\b", ln, re.I):
            for key, pat in (
                ("passed", r"\b(\d+)\s+passed\b"),
                ("failed", r"\b(\d+)\s+failed\b"),
                ("errors", r"\b(\d+)\s+errors?\b"),
                ("skipped", r"\b(\d+)\s+skipped\b"),
            ):
                m = re.search(pat, ln, re.I)
                if m:
                    counts[key] = int(m.group(1))
            break
    return counts


def _summarize_pytest_output(output: str, exit_code: int | None, timed_out: bool) -> str:
    if timed_out:
        return "timed out"
    lines = [ln.strip() for ln in (output or "").splitlines() if ln.strip()]
    for ln in reversed(lines):
        if re.search(r"\b(?:passed|failed|error|errors|skipped|xfailed|no tests ran)\b", ln, re.I):
            return _single_line_safe(re.sub(r"^=+\s*|\s*=+$", "", ln), 200)
    if exit_code == 0:
        return "pytest exited 0"
    if lines:
        return _single_line_safe(lines[-1], 200)
    return f"pytest exited {exit_code}"


def _scrubbed_test_env(tmp_root: pathlib.Path) -> dict[str, str]:
    """Construct a minimal allowlisted environment isolated from host credentials, files, and outbound network."""
    tmp_home = tmp_root / "home"
    tmp_data = tmp_root / "board-data"
    tmp_tmp = tmp_root / "tmp"
    tmp_cfg = tmp_root / "config"
    tmp_cache = tmp_root / "cache"
    for d in (tmp_home, tmp_data, tmp_tmp, tmp_cfg, tmp_cache):
        d.mkdir(parents=True, exist_ok=True)
    empty_gitconfig = tmp_root / "gitconfig"
    empty_gitconfig.write_text("", encoding="utf-8")

    env: dict[str, str] = {}
    for key in SAFE_HOST_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val

    env.update(
        HOME=str(tmp_home),
        USERPROFILE=str(tmp_home),
        APPDATA=str(tmp_cfg),
        LOCALAPPDATA=str(tmp_cache),
        XDG_CONFIG_HOME=str(tmp_cfg),
        XDG_CACHE_HOME=str(tmp_cache),
        XDG_DATA_HOME=str(tmp_home),
        TMP=str(tmp_tmp),
        TEMP=str(tmp_tmp),
        TMPDIR=str(tmp_tmp),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=str(empty_gitconfig),
        GIT_TERMINAL_PROMPT="0",
        GCM_INTERACTIVE="never",
        GIT_SSH_COMMAND="false",
        HTTP_PROXY="http://127.0.0.1:1",
        HTTPS_PROXY="http://127.0.0.1:1",
        ALL_PROXY="http://127.0.0.1:1",
        http_proxy="http://127.0.0.1:1",
        https_proxy="http://127.0.0.1:1",
        all_proxy="http://127.0.0.1:1",
        NO_PROXY="127.0.0.1,localhost,::1",
        no_proxy="127.0.0.1,localhost,::1",
        PYTHONNOUSERSITE="1",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUNBUFFERED="1",
        BOARD_DATA=str(tmp_data),
        BOARD_PORT="0",
        BOARD_SELF_UPDATE="0",
        BOARD_CLEANUP="0",
        BOARD_NO_BROWSER="1",
        BOARD_SETTINGS=str(tmp_data / "board-settings.json"),
        BOARD_AUTHORITY=str(tmp_data / "authority.md"),
        BOARD_POLICY="strict",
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
    passed_count: int,
    skipped_count: int,
    duration_s: float,
    summary: str,
    output_tail: str,
    reason: str,
    started_at: str,
    finished_at: str,
) -> dict[str, Any]:
    redacted_output = _redact_secrets(output_tail)[-OUTPUT_TAIL_CHARS:] if output_tail else ""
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
        "passedCount": passed_count,
        "skippedCount": skipped_count,
        "durationSec": round(duration_s, 2),
        "summary": _single_line_safe(summary, 220),
        "outputTail": redacted_output,
        "reason": _single_line_safe(reason, 260),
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


def _thread_is_read_only(t: dict[str, Any]) -> bool:
    from . import agents
    return bool(agents.read_only(t) or t.get("kind") in ("probe", "review"))


def _proven_branch_owner(tid: str, t: dict[str, Any], repo: str, branch: str) -> tuple[bool, str]:
    """Prove `branch` belongs to `tid`, matching Board's ownership boundary."""
    if ownbranches.claimed_elsewhere(tid, branch):
        return False, f"branch {branch!r} belongs to another thread"
    from . import cloud
    if t.get("cloud") and cloud.provider(t) in (CODEX, ANTIGRAVITY):
        if ownbranches.saved_push_evidence(tid, repo, branch):
            return True, ""
        return False, (
            f"branch {branch!r} has no matching saved successful origin-push evidence for thread {tid} "
            f"in {repo}; push the branch from a command-reporting run first"
        )
    if branch in ownbranches.of(tid):
        return True, ""
    return False, f"branch {branch!r} is not proven to belong to thread {tid}"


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
    the staging checkout's working tree/branch. Always cleans up its detached worktree and
    fails closed on any refusal, verification error, missing coverage, or cleanup failure.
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
            passed_count=0,
            skipped_count=0,
            duration_s=time.monotonic() - t0,
            summary=reason,
            output_tail="",
            reason=reason,
            started_at=started_at,
            finished_at=store.now(),
        )

    if not cfg["enabled"]:
        return fail_early(
            "refused",
            "Windows staging verification is disabled: enable `windows_staging_verify` and set `staging_dir` in board-settings.json",
        )
    with store.lock:
        t = dict(store.state["threads"].get(tid) or {})
    if not t or tid == "ORCH":
        return fail_early("refused", "the board does not know this thread")
    if _thread_is_read_only(t):
        return fail_early("refused", "read-only, probe, or review threads cannot run Windows staging verification")
    if trigger != "api" and not t.get("cloud"):
        return fail_early("refused", "only cloud threads use the remote Windows staging verification helper")
    if not _safe_branch(branch):
        return fail_early("refused", f"branch {branch!r} is protected or invalid; push a feature branch first")
    owned, own_why = _proven_branch_owner(tid, t, repo, branch)
    if not owned:
        return fail_early("refused", own_why)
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
    if sha and not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        return fail_early("refused", f"invalid commit sha {sha!r}: expected full 40-character hex SHA")

    with _VERIFY_LOCK:
        fetched_sha, fetch_error = _fetch_head(target_staging, branch)
        if fetch_error:
            return fail_early("error", fetch_error)
        if sha and fetched_sha != sha:
            return fail_early(
                "refused",
                f"origin/{branch} is at {fetched_sha[:10]}, not requested {sha[:10]}: push your commit and request again",
                verified_sha=fetched_sha,
            )

        changed_files, diff_text, diff_err = _diff_for_commit(target_staging, fetched_sha)
        if diff_err:
            return fail_early("error", diff_err, verified_sha=fetched_sha, changed=changed_files)
        detection = needs_windows_verification(changed_files, diff_text)

        safe_tid = re.sub(r"[^A-Za-z0-9_-]", "_", tid)[:24] or "thread"
        wt_root = target_staging / ".worktrees"
        if _is_link_or_reparse(wt_root):
            return fail_early("refused", "staging .worktrees directory is a symlink/reparse point", verified_sha=fetched_sha)
        wt_root.mkdir(parents=True, exist_ok=True)
        wt_path = wt_root / f"wv-{safe_tid}-{run_id}"

        if wt_path.parent != wt_root or os.path.lexists(wt_path):
            return fail_early("refused", "unsafe or occupied staging worktree path", verified_sha=fetched_sha)
        rc_add, out_add = _git(target_staging, "worktree", "add", "--detach", str(wt_path), fetched_sha, timeout=60.0)
        if rc_add != 0:
            cleaned = _remove_worktree(target_staging, wt_path)
            return fail_early(
                "error",
                f"could not create detached staging worktree: {_single_line_safe(out_add, 220)}",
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
        passed_count = 0
        skipped_count = 0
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
                    windows_required=bool(detection["required"]),
                )
                if sel_err:
                    reason = sel_err
                    status_name = "refused"
                else:
                    py_cmd, py_err = _find_trusted_python(wt_path, target_staging, str(cfg.get("python") or ""))
                    if py_err or not py_cmd:
                        reason = py_err or "no trusted Python interpreter available"
                        status_name = "error"
                    else:
                        # Load the trusted pytest package before allowing project imports.
                        bootstrap = "import pytest, sys; sys.path.insert(0, '.'); sys.exit(pytest.main())"
                        cmd = [*py_cmd, "-I", "-B", "-c", bootstrap, *selected, "-q", "-p", "no:cacheprovider"]
                        with tempfile.TemporaryDirectory(prefix="board-winverify-run-") as tmp_dir:
                            env = _scrubbed_test_env(pathlib.Path(tmp_dir))
                            exit_code, output, timed_out = _run_pytest(cmd, wt_path, env, float(cfg["timeout_s"]))
                        counts = _parse_pytest_counts(output)
                        passed_count = counts["passed"]
                        skipped_count = counts["skipped"]
                        if timed_out:
                            status_name = "timeout"
                            reason = f"Windows staging verification timed out after {cfg['timeout_s']}s"
                            ok = False
                        elif exit_code == 0 and passed_count >= 1:
                            status_name = "passed"
                            ok = True
                            reason = ""
                        elif exit_code == 0 or exit_code == 5:
                            status_name = "failed"
                            ok = False
                            reason = (
                                f"no tests passed ({passed_count} passed, {skipped_count} skipped); "
                                "meaningful Windows test coverage is required"
                            )
                        else:
                            status_name = "failed"
                            ok = False
                            reason = _summarize_pytest_output(output, exit_code, False)
        finally:
            cleaned = _remove_worktree(target_staging, wt_path)

        # Fail closed when detached worktree cleanup fails, even if pytest passed.
        if not cleaned:
            ok = False
            status_name = "error"
            cleanup_err = "detached staging worktree cleanup failed; manual inspection required"
            reason = f"{reason}; {cleanup_err}" if reason else cleanup_err

        summary = _summarize_pytest_output(output, exit_code, timed_out) if (cmd and ok) else (reason or _summarize_pytest_output(output, exit_code, timed_out))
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
            passed_count=passed_count,
            skipped_count=skipped_count,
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


def record_receipt(tid: str, receipt: dict[str, Any], *, run_id: str = "", final: bool = True) -> None:
    """Persist redacted receipt to disk and update thread state under store.lock."""
    try:
        _persist_receipt_jsonl(tid, receipt)
    except OSError as exc:
        logging.getLogger(__name__).warning("winverify receipt write failed for %s (%s)", tid, type(exc).__name__)
    compact = {
        k: receipt[k]
        for k in (
            "id", "repo", "branch", "sha", "trigger", "mode", "status", "ok", "platform",
            "worktreeCleaned", "detection", "changedFiles", "selectedTests", "exitCode",
            "passedCount", "skippedCount", "durationSec", "summary", "reason", "startedAt", "finishedAt",
        )
        if k in receipt
    }
    sha = str(receipt.get("sha") or "").lower()
    with store.lock:
        t = store.state["threads"].get(tid)
        if t is not None:
            waiting = t.get("waitingWinVerify")
            if final and isinstance(waiting, dict) and (not run_id or waiting.get("id") == run_id):
                t.pop("waitingWinVerify", None)
                if t.get("status") == "working" and tid not in store.procs and t.get("run") != "running":
                    t["status"] = "need"
                if str(t.get("needs") or "").startswith(("running Windows staging verification", "checking Windows staging verification")):
                    t["needs"] = ""
            t["winVerify"] = compact
            if sha:
                by_sha = dict(t.get("winVerifyBySha") or {}) if isinstance(t.get("winVerifyBySha"), dict) else {}
                by_sha.pop(sha, None)
                by_sha[sha] = {
                    "id": receipt.get("id", ""),
                    "repo": receipt.get("repo", ""),
                    "branch": receipt.get("branch", ""),
                    "ok": bool(receipt.get("ok")),
                    "status": str(receipt.get("status") or ""),
                    "platform": str(receipt.get("platform") or ""),
                    "worktreeCleaned": bool(receipt.get("worktreeCleaned")),
                    "passedCount": int(receipt.get("passedCount") or 0),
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
        "passed_count": int(receipt.get("passedCount") or 0),
        "summary": _single_line_safe(receipt.get("summary"), 200),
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


def _receipt_is_valid_pass(rec: dict[str, Any] | None, *, allow_non_windows: bool) -> bool:
    if not isinstance(rec, dict) or not rec.get("ok"):
        return False
    if rec.get("status") != "passed" or rec.get("worktreeCleaned") is not True:
        return False
    if int(rec.get("passedCount") or 0) < 1:
        return False
    plat = str(rec.get("platform") or "")
    return plat == "win32" or allow_non_windows


def reply_text(receipt: dict[str, Any]) -> str:
    """Format a structured receipt with all untrusted content redacted and fenced."""
    status_tag = "PASS" if receipt.get("ok") else str(receipt.get("status") or "FAIL").upper()
    tests_str = ", ".join(receipt.get("selectedTests") or ()) or "(none)"
    lines = [
        f"WINDOWS VERIFY RECEIPT: {status_tag}",
        f"id: {_single_line_safe(receipt.get('id'), 40)}",
        f"repo: {_single_line_safe(receipt.get('repo'), 120)}",
        f"branch: {_single_line_safe(receipt.get('branch'), 200)}",
        f"sha: {_single_line_safe(receipt.get('sha'), 40)}",
        f"platform: {_single_line_safe(receipt.get('platform'), 32)}",
        f"mode: {_single_line_safe(receipt.get('mode'), 32)}",
        f"worktree_cleaned: {'true' if receipt.get('worktreeCleaned') else 'false'}",
        f"duration_s: {receipt.get('durationSec', 0.0)}",
        f"passed_count: {int(receipt.get('passedCount') or 0)}",

    ]

    # All untrusted/external content (summary, reason, detected paths/markers, command output)
    # is redacted and placed strictly inside a single spotlighted fence block.
    untrusted_parts = [f"tests: {_single_line_safe(tests_str, 400)}"]
    if receipt.get("summary"):
        untrusted_parts.append("summary: " + _single_line_safe(receipt.get("summary"), 240))
    det = receipt.get("detection") or {}
    if isinstance(det, dict) and det.get("reasons"):
        untrusted_parts.append("detected: " + _single_line_safe("; ".join(str(r) for r in det["reasons"]), 300))
    if receipt.get("reason") and not receipt.get("ok"):
        untrusted_parts.append("reason: " + _single_line_safe(receipt.get("reason"), 280))
    tail = _redact_secrets(str(receipt.get("outputTail") or "")).strip()
    if tail:
        untrusted_parts.append("output:\n" + tail[-OUTPUT_TAIL_CHARS:])

    marker = fence.new_marker()
    lines.extend(["", fence.RULE, fence.block("Windows staging verification details", "\n".join(untrusted_parts), marker)])

    lines.append("")
    sha_short = _single_line_safe(receipt.get("sha"), 10) or "(unknown)"
    if receipt.get("ok"):
        lines.append(
            f"Windows staging verification passed for head {sha_short}. "
            "You may now open or update the pull request and request merge with a MERGE REQUEST line when CI is green."
        )
    elif receipt.get("status") == "refused":
        lines.append(
            "Windows staging verification was refused (see fenced details above). "
            "Address the refusal condition and emit a new WINDOWS VERIFY REQUEST line when ready."
        )
    else:
        lines.append(
            f"Windows staging verification failed for head {sha_short} (see fenced details above). "
            "Fix the Windows failure on your feature branch, commit and push the new head, and emit a new "
            f"`WINDOWS VERIFY REQUEST: {_single_line_safe(receipt.get('repo'), 120)}@{_single_line_safe(receipt.get('branch'), 200)} <new-40-char-sha>` line."
        )
    return "\n".join(lines)


def merge_gate_reason(tid: str, repo: str, pr: int, sha: str, info: dict[str, Any]) -> str:
    """Defense-in-depth fail-closed gate for cloudmerge when Windows staging verification is enabled."""
    if not require_pass_for_merge():
        return ""
    cfg = settings()
    sha = (sha or "").strip().lower()
    with store.lock:
        t = dict(store.state["threads"].get(tid) or {})
    waiting = t.get("waitingWinVerify")
    if isinstance(waiting, dict) and str(waiting.get("sha") or "").lower() in ("", sha):
        return (f"Windows staging verification is currently running for head {sha[:10]}; "
                "wait for its WINDOWS VERIFY RECEIPT before merging")
    target_staging = staging_dir()
    staging_err = validate_staging_dir(target_staging, thread_cwd=str(t.get("cwd") or ""))
    if staging_err or target_staging is None:
        return f"Windows staging verification gate cannot verify PR #{pr}: {staging_err or 'staging_dir not configured'}"
    ident, remote_url = _staging_repo_identity(target_staging)
    if not remote_url:
        return f"Windows staging verification gate could not read staging origin remote for PR #{pr}"
    if ident and ident != repo.lower():
        return ""  # staging checkout is for a different repository
    if not ident:
        return "Windows staging verification gate could not identify staging origin"

    rec = receipt_for(tid, repo, sha)
    if _receipt_is_valid_pass(rec, allow_non_windows=bool(cfg["allow_non_windows"])):
        return ""
    if rec is not None and rec.get("status") in ("failed", "timeout", "error", "refused"):
        return (f"Windows staging verification {rec['status']} for head {sha[:10]} "
                f"({_single_line_safe(rec.get('summary'), 140)}); fix and re-verify before merging")

    branch = str(info.get("headRefName") or "")
    if not _safe_branch(branch):
        return f"Windows staging verification gate refused invalid or protected branch {branch!r} for PR #{pr}"
    fetched_sha, fetch_error = _fetch_head(target_staging, branch)
    if fetch_error:
        return f"Windows staging verification gate {fetch_error}"
    if fetched_sha != sha:
        return (f"Windows staging verification gate found origin/{branch} at {fetched_sha[:10] or '(unknown)'}, "
                f"not PR head {sha[:10]}; wait for fetch sync and retry")
    changed, diff_text, diff_err = _diff_for_commit(target_staging, sha)
    if diff_err:
        return f"Windows staging verification gate could not inspect diff for head {sha[:10]}: {diff_err}"
    det = needs_windows_verification(changed, diff_text)
    if not det["required"]:
        return ""
    reasons = "; ".join(det["reasons"])
    return (f"pull request #{pr} head {sha[:10]} modifies Windows-specific code ({reasons}) and has no passing "
            f"Windows staging verification receipt; emit `WINDOWS VERIFY REQUEST: {repo}@{branch} {sha}` and wait "
            "for a PASS receipt before MERGE REQUEST")


def _candidate_branch_for_auto(tid: str, t: dict[str, Any], answer: str) -> tuple[str, str]:
    """Select the actual branch referenced in `answer` (if owned) else the newest pushed owned branch."""
    cwd = str(t.get("cwd") or "")
    repo = policy.repo_identity(cwd) if cwd else ""
    if not repo:
        m_pr = PR_URL_RE.search(answer or "")
        if m_pr:
            repo = m_pr.group(1)
    if not repo:
        return "", ""

    # Preserve chronological order: newest pushed first, then newest created (never alphabetical!).
    ordered = list(dict.fromkeys([
        *(b for b in ownbranches.pushed_newest(tid, 20) if _safe_branch(b)),
        *(b for b in ownbranches.newest(tid, 20) if _safe_branch(b)),
    ]))
    if not ordered:
        return "", ""

    # If the answer explicitly names one or more of this thread's owned branches, pick the last mentioned.
    best_branch = ""
    best_pos = -1
    ans = answer or ""
    for b in ordered:
        pat = re.compile(r"(?<![A-Za-z0-9_./-])" + re.escape(b) + r"(?![A-Za-z0-9_./-])")
        for m in pat.finditer(ans):
            if m.start() >= best_pos:
                best_pos = m.start()
                best_branch = b
    if best_branch:
        return repo, best_branch
    return repo, ordered[0]


def _should_auto_check(tid: str, t: dict[str, Any], msg: dict[str, Any]) -> tuple[str, str]:
    """Return (repo, branch) when a finished cloud turn should be checked for Windows changes."""
    if not auto_detect_enabled() or not t.get("cloud") or _thread_is_read_only(t):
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


def _work_requests(tid: str, reqs: list[VerifyRequest], run_id: str,
                   trigger: str = "request", notify: bool = True) -> None:
    from . import threads
    parts: list[str] = []
    try:
        for idx, req in enumerate(reqs):
            rid = run_id if idx == 0 else ("wv-" + uuid.uuid4().hex[:8])
            try:
                receipt = verify_branch(
                    tid, req.repo, req.branch, req.sha,
                    tests=req.tests, mode=req.mode, trigger=trigger, run_id=rid,
                )
            except Exception as exc:
                receipt = _make_receipt(
                    run_id=rid, tid=tid, repo=req.repo, branch=req.branch, sha=req.sha,
                    trigger=trigger, mode=req.mode, status_name="error", ok=False,
                    staging_path=None, wt_path=None, worktree_cleaned=False,
                    detection={"required": False, "paths": [], "markers": [], "reasons": []},
                    changed_files=[], selected_tests=[], command=[], exit_code=None,
                    passed_count=0, skipped_count=0, duration_s=0.0,
                    summary=f"helper error ({type(exc).__name__})",
                    output_tail="", reason=f"the board hit an error ({type(exc).__name__}: {exc})",
                    started_at=store.now(), finished_at=store.now(),
                )
            record_receipt(tid, receipt, run_id=run_id, final=idx == len(reqs) - 1)
            parts.append(reply_text(receipt))
    finally:
        with store.lock:
            t = store.state["threads"].get(tid)
            if t and isinstance(t.get("waitingWinVerify"), dict) and t["waitingWinVerify"].get("id") == run_id:
                t.pop("waitingWinVerify", None)
        _release_thread(tid)
        store.save_and_push()
    if notify and parts:
        threads.enqueue(tid, "\n\n".join(parts), auto=True, by_orch=True, orch_kind="win-verify")


def _work_auto_check(tid: str, msg: dict[str, Any], repo: str, branch: str, run_id: str) -> None:
    try:
        _auto_check(tid, msg, repo, branch, run_id)
    finally:
        _release_thread(tid)
        with store.lock:
            t = store.state["threads"].get(tid)
            if t and (t.get("waitingWinVerify") or {}).get("id") == run_id:
                t.pop("waitingWinVerify", None)
                t.update(status="need", needs="Windows staging verification interrupted")
                store.save_and_push()


def _auto_check(tid: str, msg: dict[str, Any], repo: str, branch: str, run_id: str) -> None:
    from . import cloudmerge, status, threads
    from .plugins.core.orchestration import decisions
    sent_receipt = False
    allow_passthrough = False
    fail_reason = ""
    fail_status = "error"
    fetched_sha = ""
    try:
        cfg = settings()
        target_staging = staging_dir()
        staging_err = validate_staging_dir(target_staging)
        if staging_err or target_staging is None:
            fail_reason = staging_err or "no Windows staging checkout is configured"
            fail_status = "refused"
        else:
            ident, remote_url = _staging_repo_identity(target_staging)
            if not remote_url:
                fail_reason = "could not read staging origin remote"
            elif not ident:
                fail_reason = "could not identify staging origin"
            elif ident != repo.lower():
                # Staging checkout is for a different repo: pass through cleanly.
                allow_passthrough = True
            else:
                with store.lock:
                    t_snap = dict(store.state["threads"].get(tid) or {})
                owned, own_why = _proven_branch_owner(tid, t_snap, repo, branch)
                if not owned:
                    fail_reason = own_why
                    fail_status = "refused"
                elif sys.platform != "win32" and not cfg["allow_non_windows"]:
                    fail_reason = (
                        f"local Board host is {sys.platform}, not Windows (win32); "
                        "Windows staging verification requires a Windows host"
                    )
                    fail_status = "refused"
                else:
                    fetched_sha, fail_reason = _fetch_head(target_staging, branch)
                    if fetched_sha:
                        existing = receipt_for(tid, repo, fetched_sha)
                        if _receipt_is_valid_pass(existing, allow_non_windows=bool(cfg["allow_non_windows"])):
                            allow_passthrough = True
                        else:
                            changed, diff_text, diff_err = _diff_for_commit(target_staging, fetched_sha)
                            if diff_err:
                                fail_reason = diff_err
                            else:
                                det = needs_windows_verification(changed, diff_text)
                                if det["required"]:
                                    receipt = verify_branch(
                                        tid, repo, branch, fetched_sha,
                                        trigger="auto", mode="targeted", staging=target_staging, run_id=run_id,
                                    )
                                    record_receipt(tid, receipt, run_id=run_id)
                                    threads.enqueue(tid, reply_text(receipt), auto=True, by_orch=True, orch_kind="win-verify")
                                    sent_receipt = True
                                else:
                                    allow_passthrough = True
    except Exception as exc:
        logging.getLogger(__name__).warning("winverify auto-check failed for %s (%s)", tid, type(exc).__name__)
        fail_reason = f"Windows staging auto-check failed ({type(exc).__name__}: {exc})"

    if not sent_receipt and not allow_passthrough and fail_reason:
        err_receipt = _make_receipt(
            run_id=run_id, tid=tid, repo=repo, branch=branch, sha=fetched_sha,
            trigger="auto", mode="targeted", status_name=fail_status, ok=False,
            staging_path=None, wt_path=None, worktree_cleaned=False,
            detection={"required": False, "paths": [], "markers": [], "reasons": []},
            changed_files=[], selected_tests=[], command=[], exit_code=None,
            passed_count=0, skipped_count=0, duration_s=0.0,
            summary=fail_reason, output_tail="", reason=fail_reason,
            started_at=store.now(), finished_at=store.now(),
        )
        record_receipt(tid, err_receipt, run_id=run_id)
        threads.enqueue(tid, reply_text(err_receipt), auto=True, by_orch=True, orch_kind="win-verify")
        sent_receipt = True

    resume_decide = False
    with store.lock:
        t = store.state["threads"].get(tid)
        if t and isinstance(t.get("waitingWinVerify"), dict) and t["waitingWinVerify"].get("id") == run_id:
            t.pop("waitingWinVerify", None)
            if allow_passthrough and not sent_receipt:
                if str(t.get("needs") or "").startswith("checking Windows staging verification"):
                    t["needs"] = ""
                if (t.get("status") != "done" and not t.get("hold") and status.is_latest(tid, msg)
                        and t.get("run") != "running" and not any(
                            m["thread"] == tid and m["state"] == "queued" for m in store.state["messages"])):
                    cloudmerge.handle(tid, msg)
                    if not msg.get("mergeAsked") and not msg.get("repairPr"):
                        t["deciding"] = True
                        t["status"] = "working"
                        t["needs"] = status.DECIDING_NOTE
                        resume_decide = True
    store.save_and_push()
    if resume_decide:
        summ = textrules.parse_summary(str(msg.get("answer") or ""))
        threading.Thread(target=decisions.decide_next, args=(tid, msg, summ), daemon=True).start()


def handle(tid: str, msg: dict[str, Any]) -> bool:
    """Inspect a finished cloud run under `store.lock`; dispatch Windows staging verification if triggered.

    Returns True when a verification helper (or auto-check) was dispatched for this message.
    """
    if msg.get("winVerifyAsked"):
        return True
    if msg.get("state") != "answered" or msg.get("review"):
        return False
    t = store.state["threads"].get(tid)
    if not t or t.get("status") == "done" or tid == "ORCH" or not t.get("cloud") or _thread_is_read_only(t):
        return False
    if t.get("waitingWinVerify"):
        return True
    reqs = parse(str(msg.get("answer") or ""))
    if reqs:
        if not _claim_thread(tid):
            return True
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
        return True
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
    if not enabled():
        return 409, {"error": "Windows staging verification is disabled or staging_dir is not configured"}
    if mode not in ("targeted", "smoke"):
        return 400, {"error": "mode must be 'targeted' or 'smoke'"}
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        return 400, {"error": "repo must be in owner/repo format"}
    if not _safe_branch(branch):
        return 400, {"error": f"branch {branch!r} is protected or invalid"}
    if sha and not re.fullmatch(r"[0-9a-fA-F]{40,64}", sha):
        return 400, {"error": "sha must be a 40-character hex commit SHA"}
    test_tuple = tuple(tests or ())
    if len(test_tuple) > settings()["max_tests"] or any(not _safe_test_spec(spec) for spec in test_tuple):
        return 400, {"error": "invalid or excessive test targets"}
    with store.lock:
        t = store.state["threads"].get(tid)
        if not t or tid == "ORCH":
            return 404, {"error": "no such thread"}
        if _thread_is_read_only(t):
            return 403, {"error": "read-only, probe, or review threads cannot run Windows staging verification"}
        t_snap = dict(t)
    owned, own_why = _proven_branch_owner(tid, t_snap, repo, branch)
    if not owned:
        return 403, {"error": own_why}
    with store.lock:
        t = store.state["threads"].get(tid)
        if not t or tid == "ORCH":
            return 404, {"error": "no such thread"}
        if t.get("status") == "done" or t.get("run") == "running" or tid in store.procs:
            return 409, {"error": "verification requires an idle, open thread"}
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

    request = VerifyRequest(repo, branch, sha.lower(), test_tuple, mode)
    threading.Thread(target=_work_requests, args=(tid, [request], run_id, "api", notify), daemon=True).start()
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
