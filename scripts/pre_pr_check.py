"""Pre-PR verification gate: static checks, AST/module-graph test discovery, and tree-SHA pass cache.

Compares HEAD (and any dirty working-tree edits) against origin/main (via git merge-base),
runs independent static gates concurrently (ruff, pinned native + win32 mypy with separate
cache dirs, JS syntax + ESLint when installed, encoding, working-tree test quality, strict
telemetry), discovers affected tests using Python AST enclosing-context and reverse
import/call-site propagation, runs them with pytest, and records `.git/pre-pr-pass.json`
keyed by HEAD tree SHA on an untruncated clean pass.
"""
from __future__ import annotations

import argparse
import ast
import dataclasses
import datetime
import hashlib
import importlib.util
import json
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import textwrap
import time
import urllib.parse
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PINNED_MYPY = "2.5.0"
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
SKIP_TEST_DIRS = frozenset({"browser", "fixtures", "__pycache__"})
SKIP_PROD_DIRS = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    "__pycache__",
    ".worktrees",
    ".scratch",
    "backups",
    "data",
    "docs",
    "board-skills",
    "tests",
    "uat-artifacts",
    "prompts",
})
UI_ROOT_MODULES = frozenset({"board.web", "board.pagefiles", "board.payload", "board.core.web", "board.core.payload"})
STRICT_TELEMETRY_TEST = "tests/test_signals_telemetry_review_wave5b.py"
STRICT_TELEMETRY_TRIGGER_FILES = frozenset({
    "AGENTS.md",
    "CLAUDE.md",
    "board/policy.py",
    "board/agents.py",
    "board/gates/policy_hook.py",
    STRICT_TELEMETRY_TEST,
})
ENCODING_CHECK_PREFIXES = ("static/", "board/", "prompts/", "scripts/")
TEST_QUALITY_PREFIXES = ("board/", "static/", "tests/")
HIGH_FANOUT_IMPORTER_THRESHOLD = 10
GENERIC_FILENAMES = frozenset({
    "__init__.py",
    "conftest.py",
    "README.md",
    "SKILL.md",
    "LICENSE",
    ".gitignore",
    ".gitattributes",
    "index.html",
    "prototype.html",
    "comparison.svg",
    "package.json",
    "pyproject.toml",
})
JS_CHECK_TRIGGER_FILES = frozenset({"static/board.js", "eslint.config.mjs", "package.json", "package-lock.json"})
CODE_SUFFIXES = (".py", ".js", ".mjs", ".ts", ".css", ".html", ".htm", ".sh", ".ps1", ".cmd", ".bat")
GENERIC_SYMBOLS = frozenset({
    "main", "init", "setup", "teardown", "setUp", "tearDown", "setUpClass", "tearDownClass",
    "run", "start", "stop", "open", "close", "load", "save", "read", "write", "send", "post",
    "get", "put", "delete", "update", "check", "parse", "format", "render", "build", "create",
    "remove", "clean", "cleanup", "reset", "clear", "handle", "helper", "wrapper", "inner",
    "outer", "value", "values", "items", "state", "status", "error", "errors", "result",
    "results", "config", "store", "thread", "threads", "message", "messages", "client",
    "server", "request", "response", "handler", "do_GET", "do_POST", "do_HEAD", "do_OPTIONS",
})
ROUTE_RE = re.compile(r"/(?:api|webhooks)/[A-Za-z0-9_./-]+")
HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$")
CAMEL_RE = re.compile(r"[a-z][A-Z]")
MYPY_PIN_RE = re.compile(r"\bmypy==([0-9][0-9A-Za-z._-]*)")
DEFAULT_MAX_TESTS = 0
MAX_CALL_HOPS = 2
DIRECT_IMPORTER_FANOUT_LIMIT = 20
ACTIVE_MARKER_PREFIX = "pre-pr-active-"


@dataclasses.dataclass
class DiscoveryResult:
    changed_files: list[str]
    test_files: list[str]
    browser_tests: list[str]
    ui_changed: bool
    reasons: dict[str, list[str]]
    modules: list[str]
    routes: list[str]
    symbols: list[str]
    functional_files: list[str] = dataclasses.field(default_factory=list)
    ui_reason: str = ""


@dataclasses.dataclass
class DiffSignals:
    routes: set[str]
    symbols: set[str]
    module_symbols: dict[str, set[str]]
    module_level_edits: set[str]
    propagate_symbols: dict[str, set[str]] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class FileAstInfo:
    rel_path: str
    tree: ast.Module | None
    imported_modules: set[str]
    imported_test_files: set[str]
    sym_refs: dict[tuple[str, str], set[int]]


def git_safe_prefix() -> list[str]:
    hooks_null = "NUL" if os.name == "nt" else "/dev/null"
    return [
        "git",
        "-c", "core.fsmonitor=false",
        "-c", f"core.hooksPath={hooks_null}",
        "-c", "core.pager=cat",
        "-c", "submodule.recurse=false",
        "-c", "status.submoduleSummary=false",
        "-c", "gpg.program=false",
        "-c", "core.sshCommand=false",
        "-c", "credential.helper=",
        "--no-pager",
    ]


def _run_git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*git_safe_prefix(), *args],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def pinned_mypy_version(root: Path = ROOT) -> str:
    workflow = root / ".github" / "workflows" / "checks.yml"
    if workflow.is_file():
        try:
            text = workflow.read_text(encoding="utf-8")
        except OSError:
            text = ""
        m = MYPY_PIN_RE.search(text)
        if m:
            return m.group(1)
    return PINNED_MYPY


def resolve_base(root: Path, base: str | None = None) -> tuple[str, str]:
    """Return (base_ref_for_tools, merge_base_sha) comparing HEAD against its base branch.

    With no --base (the pre-push hook passes none): the branch's base is whichever of origin/staging and origin/main
    HEAD has the fewest own commits on top of (a tie goes to origin/main). Feature branches target staging first, and
    a hook that always compared against origin/main missed the pass cache recorded with --base origin/staging and
    re-ran a different, larger test set (~35 min) before every push."""
    if not base:
        best: tuple[int, int, str, str] | None = None
        for rank, ref in enumerate(("origin/main", "origin/staging")):
            if _run_git(root, "rev-parse", "--verify", f"{ref}^{{commit}}", check=False).returncode != 0:
                continue
            mb = _run_git(root, "merge-base", ref, "HEAD", check=False)
            if mb.returncode != 0 or not mb.stdout.strip():
                continue
            ahead = _run_git(root, "rev-list", "--count", f"{mb.stdout.strip()}..HEAD", check=False)
            try:
                count = int(ahead.stdout.strip())
            except ValueError:
                continue
            if best is None or (count, rank) < (best[0], best[1]):
                best = (count, rank, ref, mb.stdout.strip())
        if best is not None:
            return best[2], best[3]
    candidates = [base] if base else ["origin/main", "main", "HEAD~1"]
    for ref in candidates:
        if not ref:
            continue
        verify = _run_git(root, "rev-parse", "--verify", f"{ref}^{{commit}}", check=False)
        if verify.returncode != 0:
            continue
        mb = _run_git(root, "merge-base", ref, "HEAD", check=False)
        if mb.returncode == 0 and mb.stdout.strip():
            return ref, mb.stdout.strip()
        return ref, verify.stdout.strip()
    return EMPTY_TREE, EMPTY_TREE


def git_dir_path(root: Path) -> Path:
    raw = _run_git(root, "rev-parse", "--git-dir").stdout.strip()
    path = Path(raw)
    return path if path.is_absolute() else (root / path).resolve()


def head_shas(root: Path) -> tuple[str, str]:
    """Return (head_commit_sha, head_tree_sha)."""
    head = _run_git(root, "rev-parse", "HEAD").stdout.strip()
    tree = _run_git(root, "rev-parse", "HEAD^{tree}").stdout.strip()
    return head, tree


CACHE_DIR_PARTS = frozenset({
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    "__pycache__",
    "test-results",
    "playwright-report",
    "htmlcov",
})


def _is_cache_path(rel_path: str) -> bool:
    path = Path(rel_path)
    if any(part in CACHE_DIR_PARTS for part in path.parts):
        return True
    name = path.name
    return name == ".coverage" or name.startswith(".coverage.") or name.endswith((".pyc", ".pyo"))


def working_tree_clean(root: Path) -> bool:
    out = _run_git(root, "status", "--porcelain", "--untracked-files=normal").stdout
    for line in out.splitlines():
        if not line.strip():
            continue
        is_untracked = line.startswith("?? ")
        rel = line[3:].strip().strip('"').replace("\\", "/")
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1]
        if is_untracked and _is_cache_path(rel):
            continue
        return False
    return True


def tracked_working_tree_clean(root: Path) -> bool:
    """True when tracked files in the index and working tree match HEAD."""
    diff = _run_git(root, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z", "HEAD", check=False)
    if diff.returncode != 0:
        return False
    return not any(p for p in diff.stdout.split("\0") if p and not _is_cache_path(p))


RECEIPT_SCHEMA = 2
EVIDENCE_SCHEMA = "pre-pr-evidence/1"
# Bump when test selection changes, so a receipt earned under the old selector never proves the new one.
SELECTOR_VERSION = "focused-2"
KEY_FIELDS = ("tree", "base", "os", "python", "dependencies", "selector", "workflow", "mypy")
DEPENDENCY_FILES = ("pyproject.toml", "uv.lock", "package.json", "package-lock.json")
WORKFLOW_FILES = (".github/workflows/checks.yml", ".githooks/pre-push")
GATES = ("local", "remote")
EVIDENCE_RESULTS = ("passed", "failed", "rejected")
DOMAIN_CHECK_LIMIT = 8
WINDOWS_PATH_RE = re.compile(
    r"^(board/gates/(policy_hook|pi_gate)\.py|(board/runners/)?[^/]*_runner\.py|board/(local_worktree|winverify|cloudmerge)\.py"
    r"|tests/test_cloud_merge\.py|board/engines/|scripts/(test_shard|board_env)\.py|.*\.(cmd|ps1)$)"
)


@dataclasses.dataclass
class RunLog:
    """What the pytest steps of one run observed: counts, failed ids, warnings. A pass must not erase them."""

    steps: list[dict[str, Any]] = dataclasses.field(default_factory=list)

    def total(self, key: str) -> int:
        return sum(int(s.get(key, 0)) for s in self.steps)

    def failed_ids(self) -> list[str]:
        return [fid for s in self.steps for fid in s.get("failed_ids", [])]


@dataclasses.dataclass
class Requested:
    """The coverage one run asks for, resolved before any cache lookup."""

    unit: dict[str, str]
    browser: dict[str, str]
    full: bool
    full_browser: bool


def pass_cache_path(root: Path) -> Path:
    return git_dir_path(root) / "pre-pr-pass.json"


def failure_record_path(root: Path) -> Path:
    return git_dir_path(root) / "pre-pr-failures.json"


def evidence_path(root: Path) -> Path:
    return git_dir_path(root) / "pre-pr-evidence.json"


def _read_json_object(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_pass_cache(root: Path) -> dict[str, Any] | None:
    return _read_json_object(pass_cache_path(root))


def _sha256_files(root: Path, rels: tuple[str, ...]) -> str:
    digest = hashlib.sha256()
    for rel in rels:
        path = root / rel
        digest.update(rel.encode() + b"\0")
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(b"<absent>")
        digest.update(b"\0")
    return digest.hexdigest()


def test_blobs(root: Path) -> dict[str, str]:
    """Git blob id of every test file at HEAD: the manifest entry a receipt is bound to."""
    proc = _run_git(root, "ls-tree", "-r", "HEAD", "--", "tests", check=False)
    blobs: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        meta, _, rel = line.partition("\t")
        parts = meta.split()
        if len(parts) == 3 and rel.endswith(".py"):
            blobs[rel] = parts[2]
    return blobs


def test_manifest(root: Path, tests: list[str]) -> dict[str, str]:
    blobs = test_blobs(root)
    return {t: blobs.get(t, "") for t in sorted(set(tests))}


def manifest_digest(manifest: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(sorted(manifest.items())).encode()).hexdigest()


def coverage_key(root: Path, *, tree_sha: str, base_sha: str, mypy_version: str) -> dict[str, str]:
    """Everything a pass depends on besides the tests themselves."""
    return {
        "tree": tree_sha,
        "base": base_sha,
        "os": f"{platform.system()}-{platform.machine()}",
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "dependencies": _sha256_files(root, DEPENDENCY_FILES),
        "selector": SELECTOR_VERSION,
        "workflow": _sha256_files(root, WORKFLOW_FILES),
        "mypy": mypy_version,
    }


def build_requested(
    root: Path,
    *,
    unit_tests: list[str],
    browser_tests: list[str],
    full: bool,
    full_browser: bool,
) -> Requested:
    return Requested(
        unit=test_manifest(root, unit_tests),
        browser=test_manifest(root, browser_tests),
        full=full,
        full_browser=full_browser,
    )


def write_pass_cache(
    root: Path,
    *,
    key: dict[str, str],
    head_sha: str,
    covered: Requested,
    observations: dict[str, Any],
    prior_failed_attempts: list[dict[str, Any]],
) -> Path:
    path = pass_cache_path(root)
    payload = {
        "schema": RECEIPT_SCHEMA,
        "scope": "local",
        "result": "passed",
        "complete": True,
        "cancelled": False,
        "skipped_required": [],
        "key": key,
        "head_sha": head_sha,
        "covered": {
            "unit": covered.unit,
            "browser": covered.browser,
            "full_unit": covered.full,
            "full_browser": covered.full_browser,
        },
        "observations": observations,
        "prior_failed_attempts": prior_failed_attempts,
        "passed_at": datetime.datetime.now(datetime.UTC).isoformat(),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def evaluate_receipt(
    receipt: dict[str, Any] | None,
    *,
    key: dict[str, str],
    requested: Requested,
    gate: str = "local",
) -> tuple[bool, str]:
    """Decide whether a stored receipt proves the requested coverage. Returns (accepted, reason)."""
    if gate == "remote":
        return False, "a local pass cannot satisfy a remote gate; only the remote run of that gate can"
    if not receipt:
        return False, "no receipt"
    if receipt.get("schema") != RECEIPT_SCHEMA:
        return False, f"receipt schema {receipt.get('schema')!r} is not {RECEIPT_SCHEMA} (legacy receipts prove no coverage)"
    if receipt.get("scope") != "local":
        return False, f"receipt scope {receipt.get('scope')!r} is not a local run"
    if receipt.get("result") != "passed":
        return False, f"receipt result is {receipt.get('result')!r}, not passed"
    if receipt.get("cancelled"):
        return False, "receipt records a cancelled run"
    if receipt.get("complete") is not True:
        return False, "receipt records an incomplete run"
    if receipt.get("skipped_required"):
        return False, f"receipt skipped required tests: {', '.join(map(str, receipt['skipped_required'][:5]))}"
    stored_key = receipt.get("key")
    if not isinstance(stored_key, dict):
        return False, "receipt has no coverage key"
    stale = [f for f in KEY_FIELDS if stored_key.get(f) != key.get(f)]
    if stale:
        return False, f"stale proof: {', '.join(stale)} changed since the run"
    covered = receipt.get("covered")
    if not isinstance(covered, dict):
        return False, "receipt has no coverage"
    for kind, want, flag in (
        ("unit", requested.unit, requested.full),
        ("browser", requested.browser, requested.full_browser),
    ):
        have = covered.get(kind)
        if not isinstance(have, dict):
            return False, f"receipt has no {kind} coverage"
        if flag and not covered.get(f"full_{kind}"):
            return False, f"full {kind} coverage requested; the receipt covers {len(have)} of {len(want)} test file(s)"
        missing = sorted(t for t, blob in want.items() if have.get(t) != blob)
        if missing:
            shown = ", ".join(missing[:3]) + (f" and {len(missing) - 3} more" if len(missing) > 3 else "")
            return False, f"receipt covers {len(want) - len(missing)} of {len(want)} requested {kind} test file(s); missing or changed: {shown}"
    return True, "receipt covers every requested test"


def cache_is_valid(root: Path, *, key: dict[str, str], requested: Requested, gate: str = "local") -> tuple[bool, str]:
    if not working_tree_clean(root):
        return False, "working tree has uncommitted changes"
    return evaluate_receipt(read_pass_cache(root), key=key, requested=requested, gate=gate)


def record_failure(root: Path, *, key: dict[str, str], label: str, log: RunLog) -> None:
    """Remember a failed attempt for this tree so a later passing rerun cannot erase it."""
    record = _read_json_object(failure_record_path(root)) or {}
    stored = record.get("attempts")
    attempts: list[Any] = stored if isinstance(stored, list) else []
    if record.get("tree") != key["tree"] or record.get("base") != key["base"]:
        attempts = []
    attempts.append({
        "step": label,
        "failed": log.failed_ids()[:20],
        "warnings": log.total("warnings"),
        "at": datetime.datetime.now(datetime.UTC).isoformat(),
    })
    payload = {"tree": key["tree"], "base": key["base"], "attempts": attempts[-10:]}
    try:
        failure_record_path(root).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def prior_failed_attempts(root: Path, key: dict[str, str]) -> list[dict[str, Any]]:
    record = _read_json_object(failure_record_path(root))
    if not record or record.get("tree") != key["tree"] or record.get("base") != key["base"]:
        return []
    attempts = record.get("attempts")
    return [a for a in attempts if isinstance(a, dict)] if isinstance(attempts, list) else []


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        process_query_limited_information = 0x1000
        still_active = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _active_marker_path(root: Path, pid: int, token: str) -> Path:
    return git_dir_path(root) / f"{ACTIVE_MARKER_PREFIX}{pid}-{token}.json"


def _register_active_run(root: Path) -> tuple[str, Path]:
    token = secrets.token_hex(16)
    pid = os.getpid()
    marker = _active_marker_path(root, pid, token)
    marker.parent.mkdir(parents=True, exist_ok=True)
    payload = {"pid": pid, "token": token, "root": str(root.resolve())}
    marker.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    return f"{pid}:{token}", marker


def _is_active_recursive_invocation(root: Path) -> bool:
    """True only when invoked inside a live parent pre_pr_check process with a verified marker token."""
    resolved = str(root.resolve())
    active_roots = [p for p in os.environ.get("BOARD_PRE_PR_ROOT", "").split(os.pathsep) if p]
    if resolved not in active_roots:
        return False
    raw_token_env = os.environ.get("BOARD_PRE_PR_TOKEN", "").strip()
    if not raw_token_env:
        return False
    try:
        token_map = json.loads(raw_token_env)
    except ValueError:
        return False
    if not isinstance(token_map, dict):
        return False
    val = token_map.get(resolved)
    if not isinstance(val, str) or ":" not in val:
        return False
    pid_str, token = val.split(":", 1)
    if not pid_str.isdigit() or not re.fullmatch(r"[0-9a-f]{32}", token):
        return False
    pid = int(pid_str)
    if pid == os.getpid() or not _pid_is_alive(pid):
        return False
    marker = _active_marker_path(root, pid, token)
    if not marker.is_file():
        return False
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (
        isinstance(data, dict)
        and data.get("pid") == pid
        and data.get("token") == token
        and data.get("root") == resolved
    )


def collect_tracked_changed_files(root: Path, merge_base: str) -> set[str]:
    net = _run_git(
        root, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z", merge_base, check=False
    )
    return {p for p in net.stdout.split("\0") if p and not _is_cache_path(p)} if net.returncode == 0 else set()


def collect_changed_files(root: Path, merge_base: str) -> list[str]:
    paths = collect_tracked_changed_files(root, merge_base)
    untracked = _run_git(root, "ls-files", "--others", "--exclude-standard", "-z", check=False)
    if untracked.returncode == 0:
        paths.update(p for p in untracked.stdout.split("\0") if p and not _is_cache_path(p))
    return sorted(p.replace("\\", "/") for p in paths)


def collect_diff_text(root: Path, merge_base: str) -> str:
    net = _run_git(
        root, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "-U5", merge_base, check=False
    )
    return net.stdout if net.returncode == 0 and net.stdout else ""


def _git_show_file(root: Path, rev: str, rel_path: str) -> str | None:
    if not rev or rev == EMPTY_TREE:
        return None
    proc = _run_git(root, "show", f"{rev}:{rel_path}", check=False)
    return proc.stdout if proc.returncode == 0 else None


def all_unit_test_files(root: Path) -> list[str]:
    tests_dir = root / "tests"
    if not tests_dir.is_dir():
        return []
    found: list[str] = []
    for path in tests_dir.rglob("*.py"):
        rel = path.relative_to(tests_dir)
        if any(part in SKIP_TEST_DIRS for part in rel.parts[:-1]):
            continue
        if path.name.startswith("test_") or path.name.endswith("_test.py"):
            found.append(path.relative_to(root).as_posix())
    return sorted(found)


def all_browser_test_files(root: Path) -> list[str]:
    browser_dir = root / "tests" / "browser"
    if not browser_dir.is_dir():
        return []
    found: list[str] = []
    for path in browser_dir.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        if path.name.startswith("test_") or path.name.endswith("_test.py"):
            found.append(path.relative_to(root).as_posix())
    return sorted(found)


def all_test_python_files(root: Path) -> list[str]:
    tests_dir = root / "tests"
    if not tests_dir.is_dir():
        return []
    found: list[str] = []
    for path in tests_dir.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        found.append(path.relative_to(root).as_posix())
    return sorted(found)


def all_production_python_files(root: Path) -> dict[str, Path]:
    """Map production module name -> file path across the repository (excluding tests/caches/docs)."""
    found: dict[str, Path] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_PROD_DIRS and not d.startswith("."))
        base = Path(dirpath)
        for fname in sorted(filenames):
            if not fname.endswith(".py"):
                continue
            full = base / fname
            rel = full.relative_to(root).as_posix()
            mod = module_name_for_path(rel)
            if mod:
                found[mod] = full
    return found


def _core_alias(name: str, known_mods: set[str]) -> str:
    """board.<n> is a shim that is the same module as board.core.<n> (board/core/__init__.py alias): an import of the old
    name counts as an import of the moved module, so a change in board/core/<n>.py selects the tests of board.<n>."""
    if name.startswith("board.") and name.count(".") == 1:
        moved = "board.core." + name[len("board."):]
        if moved in known_mods:
            return moved
    return name


# Modules whose code moved into a package while the old name stays (a shim that is the same module object): the moved
# file is analysed under the name callers import, so a change to it reaches their tests (board/store/__init__.py).
MODULE_ALIASES = {
    "board.store.core": "board.store",
    "board.store.db": "board.db",
    "board.store.threads": "board.threads",
    "board.store.orders": "board.orders",
    "board.store.senders": "board.senders",
    "board.store.ids": "board.thread_ids",
}


def canonical_module(name: str) -> str:
    """The name callers use for a module (MODULE_ALIASES), also for a dotted name below it."""
    for moved, name_used in MODULE_ALIASES.items():
        if name == moved or name.startswith(moved + "."):
            return name_used + name[len(moved):]
    return name


def module_name_for_path(rel_path: str) -> str | None:
    if not rel_path.endswith(".py"):
        return None
    parts = list(Path(rel_path).parts)
    if not parts or parts[0] == "tests":
        return None
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts[-1] = parts[-1][:-3]
    if not parts or not all(p.isidentifier() for p in parts):
        return None
    if len(parts) == 3 and parts[:2] == ["board", "security"]:
        return f"board.{parts[2]}"      # moved modules keep their old name (board/<mod>.py is a shim for them): callers import that
    return canonical_module(".".join(parts))


def _is_app_source(rel_path: str) -> bool:
    """True for runtime application source files whose diff hunks should yield route/symbol signals."""
    if rel_path.startswith(("tests/", "scripts/", "docs/", ".github/", ".githooks/", "prompts/", "board-skills/")):
        return False
    return rel_path.endswith(".py") or rel_path.startswith("static/")


def _clean_route(raw: str) -> str:
    return raw.rstrip(".,;:)'\"`]}?")


def _extract_routes_from_ast(node: ast.AST) -> set[str]:
    routes: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            for route in ROUTE_RE.findall(sub.value):
                cleaned = _clean_route(route)
                if cleaned:
                    routes.add(cleaned)
    return routes


def _stmt_span(stmt: ast.stmt) -> tuple[int, int]:
    start = getattr(stmt, "lineno", 0) or 0
    end = getattr(stmt, "end_lineno", start) or start
    return start, end


def _block_end(stmts: list[ast.stmt], fallback: int) -> int:
    if not stmts:
        return fallback
    return max(_stmt_span(s)[1] for s in stmts)


def _enclosing_context_ast(tree: ast.Module, line_no: int) -> tuple[set[str], set[str], bool]:
    """Return (enclosing_symbols, enclosing_routes, is_module_level_edit) for `line_no` using exact AST spans.

    Has no line-distance cutoff and is immune to column-0 multiline string continuations.
    Records enclosing functions/methods (not container classes when inside a regular method, unless the edit
    is on the class body outside methods or inside `__init__`/`__new__`) and routes guarding `if`/`elif`/`match`
    branches or decorators containing `line_no`.
    """
    symbols: set[str] = set()
    routes: set[str] = set()
    inside_def = False

    def visit(stmts: list[ast.stmt], enclosing_class: str | None, inside_callable: bool) -> None:
        nonlocal inside_def
        for st in stmts:
            start, end = _stmt_span(st)
            if not (start <= line_no <= end):
                continue
            if isinstance(st, ast.ClassDef):
                for dec in st.decorator_list:
                    routes.update(_extract_routes_from_ast(dec))
                in_method = False
                for child in st.body:
                    c_start, c_end = _stmt_span(child)
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and c_start <= line_no <= c_end:
                        in_method = True
                        break
                if not in_method:
                    symbols.add(st.name)
                    inside_def = True
                visit(st.body, st.name, inside_callable)
            elif isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inside_def = True
                symbols.add(st.name)
                if enclosing_class and st.name in {"__init__", "__new__", "__post_init__"}:
                    symbols.add(enclosing_class)
                for dec in st.decorator_list:
                    routes.update(_extract_routes_from_ast(dec))
                visit(st.body, None, True)
            elif isinstance(st, ast.If):
                body_end = _block_end(st.body, start)
                if start <= line_no <= body_end:
                    routes.update(_extract_routes_from_ast(st.test))
                    visit(st.body, enclosing_class, inside_callable)
                else:
                    visit(st.orelse, enclosing_class, inside_callable)
            elif isinstance(st, ast.Match):
                for case in st.cases:
                    if not case.body:
                        continue
                    c_start = _stmt_span(case.body[0])[0]
                    c_end = _block_end(case.body, c_start)
                    p_start = getattr(case.pattern, "lineno", c_start) or c_start
                    if p_start <= line_no <= c_end:
                        routes.update(_extract_routes_from_ast(case.pattern))
                        if case.guard is not None:
                            routes.update(_extract_routes_from_ast(case.guard))
                        visit(case.body, enclosing_class, inside_callable)
            elif isinstance(st, (ast.For, ast.AsyncFor, ast.While)):
                visit(st.body, enclosing_class, inside_callable)
                visit(st.orelse, enclosing_class, inside_callable)
            elif isinstance(st, (ast.With, ast.AsyncWith)):
                visit(st.body, enclosing_class, inside_callable)
            elif isinstance(st, ast.Try):
                visit(st.body, enclosing_class, inside_callable)
                for handler in st.handlers:
                    visit(handler.body, enclosing_class, inside_callable)
                visit(st.orelse, enclosing_class, inside_callable)
                visit(st.finalbody, enclosing_class, inside_callable)
            elif not inside_callable and isinstance(st, ast.Assign):
                for tgt in st.targets:
                    if isinstance(tgt, ast.Name):
                        symbols.add(tgt.id)
                        inside_def = True
            elif not inside_callable and isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
                symbols.add(st.target.id)
                inside_def = True

    visit(tree.body, None, False)
    return symbols, routes, not inside_def


def _parse_python_file(path: Path) -> ast.Module | None:
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        return ast.parse(text, filename=str(path))
    except SyntaxError:
        return None


def _attr_chain(node: ast.AST) -> list[str] | None:
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        parts.reverse()
        return parts
    return None


_AST_INFO_CACHE: dict[tuple[str, int, int, bool, int, int], FileAstInfo] = {}


def _analyze_python_file(
    path: Path,
    rel_path: str,
    known_mods: set[str],
    test_stem_to_rel: dict[str, str],
    *,
    parse_embedded_snippets: bool = False,
) -> FileAstInfo:
    try:
        st = path.stat()
    except OSError:
        return FileAstInfo(rel_path, None, set(), set(), {})
    cache_key = (str(path.resolve()), st.st_mtime_ns, st.st_size, parse_embedded_snippets, len(known_mods), len(test_stem_to_rel))
    cached = _AST_INFO_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return FileAstInfo(rel_path, None, set(), set(), {})
    try:
        tree = ast.parse(text, filename=rel_path)
    except SyntaxError:
        return FileAstInfo(rel_path, None, set(), set(), {})

    rel_parts = Path(rel_path).parts
    pkg_parts = list(rel_parts[:-1])
    trees: list[ast.Module] = [tree]
    if parse_embedded_snippets:
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and ("import " in node.value or "from " in node.value)
            ):
                snippet = textwrap.dedent(node.value)
                try:
                    trees.append(ast.parse(snippet))
                except SyntaxError:
                    pass

    test_rel_values = set(test_stem_to_rel.values())
    imported_modules: set[str] = set()
    imported_test_files: set[str] = set()
    sym_refs: dict[tuple[str, str], set[int]] = defaultdict(set)

    for tree_idx, tr in enumerate(trees):
        mod_aliases: dict[str, set[str]] = defaultdict(set)
        sym_aliases: dict[str, set[tuple[str, str]]] = defaultdict(set)
        star_mods: set[str] = set()
        for node in ast.walk(tr):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = canonical_module(_core_alias(alias.name, known_mods))
                    asname = alias.asname or alias.name.split(".")[0]
                    if name in known_mods:
                        imported_modules.add(name)
                        if alias.asname or "." not in name:
                            mod_aliases[asname].add(name)
                    elif "." in name:
                        prefix = name
                        while "." in prefix:
                            prefix = prefix.rsplit(".", 1)[0]
                            if prefix in known_mods:
                                imported_modules.add(prefix)
                                break
                    top = name.split(".")[0]
                    if top in test_stem_to_rel:
                        imported_test_files.add(test_stem_to_rel[top])
                    if name.startswith("tests."):
                        sub = name[len("tests."):].split(".")[0]
                        if sub in test_stem_to_rel:
                            imported_test_files.add(test_stem_to_rel[sub])
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if node.level and tree_idx == 0:
                    trim = node.level - 1
                    base = pkg_parts[: len(pkg_parts) - trim] if trim <= len(pkg_parts) else []
                    full = ".".join([*base, *([mod] if mod else [])])
                else:
                    full = mod
                full = canonical_module(_core_alias(full, known_mods))
                if full in known_mods:
                    imported_modules.add(full)
                if full:
                    full_as_test = "tests/" + full.replace(".", "/") + ".py"
                    if full_as_test in test_rel_values:
                        imported_test_files.add(full_as_test)
                    top = full.split(".")[0]
                    if top in test_stem_to_rel:
                        imported_test_files.add(test_stem_to_rel[top])
                    if full.startswith("tests."):
                        sub = full[len("tests."):].split(".")[0]
                        if sub in test_stem_to_rel:
                            imported_test_files.add(test_stem_to_rel[sub])
                for alias in node.names:
                    if alias.name == "*":
                        if full in known_mods:
                            star_mods.add(full)
                        continue
                    asname = alias.asname or alias.name
                    cand = canonical_module(_core_alias(f"{full}.{alias.name}" if full else alias.name, known_mods))
                    if cand in known_mods:
                        imported_modules.add(cand)
                        mod_aliases[asname].add(cand)
                    elif full in known_mods:
                        sym_aliases[asname].add((full, alias.name))
                    if full == "tests" and alias.name in test_stem_to_rel:
                        imported_test_files.add(test_stem_to_rel[alias.name])

        if not (mod_aliases or sym_aliases or star_mods or imported_modules):
            continue

        for node in ast.walk(tr):
            lineno = (getattr(node, "lineno", 0) or 0) if tree_idx == 0 else 0
            if isinstance(node, ast.Attribute):
                chain = _attr_chain(node)
                if chain and len(chain) >= 2:
                    if chain[0] in mod_aliases and len(chain) == 2:
                        for mod in mod_aliases[chain[0]]:
                            sym_refs[(mod, chain[1])].add(lineno)
                    else:
                        prefix_mod = ".".join(chain[:-1])
                        if prefix_mod in known_mods:
                            sym_refs[(prefix_mod, chain[-1])].add(lineno)
                        elif len(chain) >= 3 and chain[0] in mod_aliases:
                            for mod in mod_aliases[chain[0]]:
                                sym_refs[(mod, chain[1])].add(lineno)
            elif isinstance(node, ast.Name):
                for mod, orig in sym_aliases.get(node.id, ()):
                    sym_refs[(mod, orig)].add(lineno)
                for mod in star_mods:
                    sym_refs[(mod, node.id)].add(lineno)

    info = FileAstInfo(
        rel_path=rel_path,
        tree=tree,
        imported_modules=imported_modules,
        imported_test_files=imported_test_files,
        sym_refs=dict(sym_refs),
    )
    if len(_AST_INFO_CACHE) >= 4096:
        _AST_INFO_CACHE.clear()
    _AST_INFO_CACHE[cache_key] = info
    return info


def _is_compound_symbol(name: str) -> bool:
    """True for compound multi-word symbols safe for bare text fallback outside AST call-site matching."""
    if len(name) < 6 or name.startswith("_") or name in GENERIC_SYMBOLS:
        return False
    has_sep = "_" in name
    is_camel = bool(CAMEL_RE.search(name))
    return has_sep or is_camel


_is_distinctive_symbol = _is_compound_symbol


def _strip_docstrings(tree: ast.AST) -> None:
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                if len(node.body) == 1:
                    node.body[0] = ast.Pass()
                else:
                    node.body.pop(0)


def _ast_referenced_names(node: ast.AST, top_def_names: set[str]) -> set[str]:
    names: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            names.add(sub.id)
        elif isinstance(sub, ast.Attribute):
            names.add(sub.attr)
        elif isinstance(sub, ast.Constant) and isinstance(sub.value, str) and sub.value in top_def_names:
            names.add(sub.value)
    return names


def _has_non_constant_defaults(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for default in [*fn.args.defaults, *fn.args.kw_defaults]:
        if default is not None and not isinstance(default, ast.Constant):
            return True
    return False


def _python_change_summary(old_src: str, new_src: str) -> tuple[str, set[str]]:
    """Classify a Python file edit as 'non_functional', ('isolated_defs', closure), or 'module'."""
    try:
        old_tree = ast.parse(old_src)
        new_tree = ast.parse(new_src)
    except SyntaxError:
        return "module", set()

    _strip_docstrings(old_tree)
    _strip_docstrings(new_tree)

    if ast.dump(old_tree, include_attributes=False) == ast.dump(new_tree, include_attributes=False):
        return "non_functional", set()

    old_funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    old_other: list[str] = []
    for stmt in old_tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if stmt.name in old_funcs:
                return "module", set()
            old_funcs[stmt.name] = stmt
        else:
            old_other.append(ast.dump(stmt, include_attributes=False))

    new_funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    new_classes: dict[str, ast.ClassDef] = {}
    new_other_nodes: list[ast.stmt] = []
    new_other: list[str] = []
    for stmt in new_tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if stmt.name in new_funcs:
                return "module", set()
            new_funcs[stmt.name] = stmt
        else:
            new_other.append(ast.dump(stmt, include_attributes=False))
            new_other_nodes.append(stmt)
            if isinstance(stmt, ast.ClassDef):
                new_classes[stmt.name] = stmt

    if old_other != new_other:
        return "module", set()
    if any(name not in new_funcs for name in old_funcs):
        return "module", set()

    changed_defs: set[str] = set()
    for name, new_fn in new_funcs.items():
        old_fn = old_funcs.get(name)
        if old_fn is None:
            if new_fn.decorator_list or _has_non_constant_defaults(new_fn):
                return "module", set()
            changed_defs.add(name)
            continue
        if ast.dump(old_fn, include_attributes=False) == ast.dump(new_fn, include_attributes=False):
            continue
        old_decs = [ast.dump(d, include_attributes=False) for d in old_fn.decorator_list]
        new_decs = [ast.dump(d, include_attributes=False) for d in new_fn.decorator_list]
        old_defs = [ast.dump(d, include_attributes=False) for d in old_fn.args.defaults]
        new_defs = [ast.dump(d, include_attributes=False) for d in new_fn.args.defaults]
        old_kw = [ast.dump(d, include_attributes=False) if d is not None else "None" for d in old_fn.args.kw_defaults]
        new_kw = [ast.dump(d, include_attributes=False) if d is not None else "None" for d in new_fn.args.kw_defaults]
        if old_decs != new_decs or old_defs != new_defs or old_kw != new_kw:
            return "module", set()
        changed_defs.add(name)

    if not changed_defs:
        return "non_functional", set()

    top_def_names = set(new_funcs)
    mod_level_names: set[str] = set()
    for stmt in new_other_nodes:
        if isinstance(stmt, ast.ClassDef):
            for dec in stmt.decorator_list:
                mod_level_names.update(_ast_referenced_names(dec, top_def_names))
            for base in stmt.bases:
                mod_level_names.update(_ast_referenced_names(base, top_def_names))
        else:
            mod_level_names.update(_ast_referenced_names(stmt, top_def_names))
    for fn in new_funcs.values():
        for dec in fn.decorator_list:
            mod_level_names.update(_ast_referenced_names(dec, top_def_names))
        for d in [*fn.args.defaults, *fn.args.kw_defaults]:
            if d is not None:
                mod_level_names.update(_ast_referenced_names(d, top_def_names))

    class_refs = {cname: _ast_referenced_names(cnode, top_def_names) for cname, cnode in new_classes.items()}
    func_refs = {fname: _ast_referenced_names(fnode, top_def_names) for fname, fnode in new_funcs.items()}

    closure = set(changed_defs)
    while True:
        if closure & mod_level_names:
            return "module", set()
        if any(closure & refs for refs in class_refs.values()):
            return "module", set()
        added = {fname for fname, refs in func_refs.items() if fname not in closure and (closure & refs)}
        if not added:
            break
        closure.update(added)

    return "isolated_defs", closure


def _strip_css_comments_ws(src: str) -> str:
    """Strip CSS /* ... */ comments and collapse non-string whitespace."""
    out: list[str] = []
    i = 0
    n = len(src)
    in_space = False
    while i < n:
        ch = src[i]
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                c = src[i]
                out.append(c)
                i += 1
                if c == "\\" and i < n:
                    out.append(src[i])
                    i += 1
                elif c == quote:
                    break
            in_space = False
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            end = src.find("*/", i + 2)
            if end < 0:
                return src
            i = end + 2
            if not in_space:
                out.append(" ")
                in_space = True
            continue
        if ch.isspace():
            if not in_space:
                out.append(" ")
                in_space = True
            i += 1
            continue
        out.append(ch)
        in_space = False
        i += 1
    return "".join(out).strip()


_JS_REGEX_PREV = frozenset("=([{,:;!&|?+-*%^~<>")
_JS_REGEX_KEYWORDS = frozenset({"return", "case", "throw", "typeof", "in", "of", "delete", "void", "new", "else", "do"})


def _strip_js_comments_ws(src: str) -> str:
    """Conservatively strip JS comments and blank lines outside strings, templates, and regex literals."""
    out: list[str] = []
    i = 0
    n = len(src)
    prev_sig = ""
    prev_word = ""
    while i < n:
        ch = src[i]
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(ch)
            i += 1
            closed = False
            while i < n:
                c = src[i]
                out.append(c)
                i += 1
                if c == "\\" and i < n:
                    out.append(src[i])
                    i += 1
                elif c == quote:
                    closed = True
                    break
            if not closed:
                return src
            prev_sig = quote
            prev_word = ""
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            nl = src.find("\n", i + 2)
            i = n if nl < 0 else nl
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            end = src.find("*/", i + 2)
            if end < 0:
                return src
            out.append(" ")
            i = end + 2
            continue
        if ch == "/" and (not prev_sig or prev_sig in _JS_REGEX_PREV or prev_word in _JS_REGEX_KEYWORDS):
            j = i + 1
            in_class = False
            closed = False
            while j < n:
                c = src[j]
                if c == "\n":
                    break
                if c == "\\" and j + 1 < n:
                    j += 2
                    continue
                if c == "[":
                    in_class = True
                elif c == "]":
                    in_class = False
                elif c == "/" and not in_class:
                    j += 1
                    closed = True
                    break
                j += 1
            if closed:
                out.append(src[i:j])
                i = j
                prev_sig = "/"
                prev_word = ""
                continue
        if ch.isalpha() or ch in ("_", "$"):
            j = i + 1
            while j < n and (src[j].isalnum() or src[j] in ("_", "$")):
                j += 1
            word = src[i:j]
            out.append(word)
            prev_sig = word[-1]
            prev_word = word
            i = j
            continue
        out.append(ch)
        if not ch.isspace():
            prev_sig = ch
            prev_word = ""
        i += 1
    lines = [" ".join(line.split()) for line in "".join(out).splitlines()]
    return "\n".join(line for line in lines if line)


_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


def _strip_html_comments_ws(src: str) -> str:
    """Strip HTML comments outside script/style/pre/textarea blocks and ignore blank lines."""
    lower = src.lower()
    if any(tag in lower for tag in ("<script", "<style", "<pre", "<textarea")):
        parts = re.split(
            r"(<(?:script|style|pre|textarea)\b[^>]*>.*?</(?:script|style|pre|textarea)>)",
            src,
            flags=re.IGNORECASE | re.DOTALL,
        )
        cleaned = [p if idx % 2 == 1 else _HTML_COMMENT_RE.sub("", p) for idx, p in enumerate(parts)]
        src_no_comments = "".join(cleaned)
    else:
        src_no_comments = _HTML_COMMENT_RE.sub("", src)
    return "\n".join(line.strip() for line in src_no_comments.splitlines() if line.strip())


def _split_diff_by_file(diff: str) -> dict[str, list[str]]:
    by_file: dict[str, list[str]] = {}
    current = ""
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            current = parts[3][2:] if len(parts) >= 4 and parts[3].startswith("b/") else ""
            continue
        if line.startswith("+++ b/"):
            current = line[6:].strip()
            continue
        if current and line.startswith(("+", "-")) and not line.startswith(("+++ ", "--- ")):
            by_file.setdefault(current, []).append(line[1:])
    return by_file


def _diff_lines_are_comment_only(rel_path: str, changed_lines: list[str]) -> bool:
    if not changed_lines:
        return False
    if rel_path.endswith(".py"):
        return all((not body.strip()) or body.lstrip().startswith("#") for body in changed_lines)
    if rel_path.endswith((".js", ".mjs", ".ts")):
        return all(
            (not body.strip()) or body.lstrip().startswith("//") or (body.strip().startswith("/*") and body.strip().endswith("*/"))
            for body in changed_lines
        )
    if rel_path.endswith(".css"):
        return all((not body.strip()) or (body.strip().startswith("/*") and body.strip().endswith("*/")) for body in changed_lines)
    if rel_path.endswith((".html", ".htm")):
        return all(
            (not body.strip()) or (body.strip().startswith("<!--") and body.strip().endswith("-->"))
            for body in changed_lines
        )
    return False


def _classify_file_change(
    root: Path,
    merge_base: str,
    rel_path: str,
    *,
    synthetic_diff: bool,
    diff_lines_by_file: dict[str, list[str]],
) -> tuple[str, set[str]]:
    """Classify a changed file as 'non_functional', ('isolated_defs', closure), or 'functional'."""
    if synthetic_diff:
        lines = diff_lines_by_file.get(rel_path)
        if lines and _diff_lines_are_comment_only(rel_path, lines):
            return "non_functional", set()
        return "functional", set()

    file_path = root / rel_path
    if not file_path.is_file():
        return "functional", set()
    old_src = _git_show_file(root, merge_base, rel_path)
    if old_src is None:
        return "functional", set()
    try:
        new_src = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "functional", set()

    if rel_path.endswith(".py"):
        kind, closure = _python_change_summary(old_src, new_src)
        return ("functional", set()) if kind == "module" else (kind, closure)
    if rel_path.endswith((".js", ".mjs", ".ts")):
        if _strip_js_comments_ws(old_src) == _strip_js_comments_ws(new_src):
            return "non_functional", set()
        return "functional", set()
    if rel_path.endswith(".css"):
        if _strip_css_comments_ws(old_src) == _strip_css_comments_ws(new_src):
            return "non_functional", set()
        return "functional", set()
    if rel_path.endswith((".html", ".htm")):
        if _strip_html_comments_ws(old_src) == _strip_html_comments_ws(new_src):
            return "non_functional", set()
        return "functional", set()
    return "functional", set()


def _ambiguous_repo_filenames(root: Path) -> set[str]:
    """Return basenames that appear in more than one tracked/present non-test file in the repository."""
    counts: dict[str, int] = {}
    tracked = _run_git(root, "ls-files", "-z", check=False)
    if tracked.returncode == 0 and tracked.stdout:
        paths = [p for p in tracked.stdout.split("\0") if p]
    else:
        paths = [p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() and ".git" not in p.parts]
    for p in paths:
        if p.startswith("tests/"):
            continue
        name = Path(p).name
        counts[name] = counts.get(name, 0) + 1
    return {name for name, cnt in counts.items() if cnt > 1}


def _repo_anchored_path_pattern(rel_path: str) -> re.Pattern[str]:
    """Match explicit repo-root references like (ROOT / 'README.md') or (HERE / 'server.py')."""
    escaped = re.escape(rel_path)
    return re.compile(
        rf"(?:\b(?:ROOT|HERE|REPO)\b|parents\[\d+\]|parent)\s*/\s*['\"]{escaped}['\"]"
        rf"|os\.path\.join\([^)\n]*['\"]{escaped}['\"]"
    )


def _nested_path_join_pattern(rel_path: str) -> re.Pattern[str] | None:
    """Match Path-join segments like (HERE / 'board' / 'engines' / 'cloud.py') without matching bare basename."""
    parts = Path(rel_path).parts
    if len(parts) < 2:
        return None
    parent, name = re.escape(parts[-2]), re.escape(parts[-1])
    return re.compile(rf"['\"]{parent}['\"]\s*(?:/|,)\s*['\"]{name}['\"]")


def extract_diff_targets(
    root: Path,
    diff: str,
    *,
    skip_files: set[str] | None = None,
) -> DiffSignals:
    """Extract routes, symbols, and per-module edited symbols from unified diff hunks using Python AST."""
    routes: set[str] = set()
    symbols: set[str] = set()
    module_symbols: dict[str, set[str]] = defaultdict(set)
    propagate_symbols: dict[str, set[str]] = defaultdict(set)
    module_level_edits: set[str] = set()

    current_file = ""
    scan_file = False
    cur_new_line = 0
    changed_lines_by_file: dict[str, set[int]] = defaultdict(set)
    hunk_header_ctx = ""
    hunk_has_code = False

    def flush_hunk_routes() -> None:
        if hunk_header_ctx and hunk_has_code:
            for route in ROUTE_RE.findall(hunk_header_ctx):
                cleaned = _clean_route(route)
                if cleaned:
                    routes.add(cleaned)

    for line in diff.splitlines():
        if line.startswith("diff --git "):
            flush_hunk_routes()
            hunk_header_ctx = ""
            hunk_has_code = False
            parts = line.split()
            current_file = parts[3][2:] if len(parts) >= 4 and parts[3].startswith("b/") else ""
            scan_file = _is_app_source(current_file) and (not skip_files or current_file not in skip_files)
            cur_new_line = 0
            continue
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            scan_file = _is_app_source(current_file) and (not skip_files or current_file not in skip_files)
            continue
        if not scan_file or not current_file:
            continue
        hunk = HUNK_HEADER_RE.match(line)
        if hunk:
            flush_hunk_routes()
            cur_new_line = int(hunk.group(1))
            hunk_header_ctx = hunk.group(2).strip()
            hunk_has_code = False
            continue
        if line.startswith(("+++ ", "--- ")):
            continue
        if line.startswith(" ") or line == "":
            if cur_new_line:
                cur_new_line += 1
            continue
        if not line.startswith(("+", "-")):
            continue
        line_no = cur_new_line
        body = line[1:]
        if line.startswith("+") and cur_new_line:
            cur_new_line += 1
        stripped = body.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        if current_file.endswith((".js", ".mjs", ".ts")) and (
            stripped.startswith("//") or (stripped.startswith("/*") and stripped.endswith("*/"))
        ):
            continue
        hunk_has_code = True
        if current_file.endswith(".py") and line_no > 0:
            changed_lines_by_file[current_file].add(line_no)
        for route in ROUTE_RE.findall(body):
            cleaned = _clean_route(route)
            if cleaned:
                routes.add(cleaned)

    flush_hunk_routes()

    for rel_path, line_nos in changed_lines_by_file.items():
        tree = _parse_python_file(root / rel_path)
        mod = module_name_for_path(rel_path)
        if tree is None:
            if mod:
                module_level_edits.add(mod)
            continue
        max_line = max((_stmt_span(s)[1] for s in tree.body), default=0)
        for line_no in sorted(line_nos):
            probe_line = min(line_no, max_line) if max_line > 0 else line_no
            enc_syms, enc_routes, is_mod_level = _enclosing_context_ast(tree, probe_line)
            routes.update(enc_routes)
            symbols.update(enc_syms)
            if mod:
                module_symbols[mod].update(enc_syms)
                if not enc_routes:
                    propagate_symbols[mod].update(enc_syms)
                if is_mod_level:
                    module_level_edits.add(mod)

    return DiffSignals(
        routes=routes,
        symbols=symbols,
        module_symbols=dict(module_symbols),
        module_level_edits=module_level_edits,
        propagate_symbols=dict(propagate_symbols),
    )


def extract_diff_signals(
    root: Path,
    diff: str,
    *,
    skip_files: set[str] | None = None,
) -> tuple[set[str], set[str]]:
    """Extract (routes, symbols) from unified diff hunks in runtime application source files."""
    signals = extract_diff_targets(root, diff, skip_files=skip_files)
    return signals.routes, signals.symbols


def _intra_file_reference_lines(tree: ast.Module, sym: str) -> set[int]:
    """Find line numbers inside `tree` where `sym` is referenced as a name or `self.<sym>` attribute."""
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == sym:
            if getattr(node, "lineno", 0):
                lines.add(node.lineno)
        elif (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in {"self", "cls"}
            and node.attr == sym
            and (getattr(node, "lineno", 0) or 0) > 0
        ):
            lines.add(node.lineno)
    return lines


def _reason_priority(reasons: list[str]) -> tuple[int, int]:
    """Return sort key (best_tier, -high_signal_count) — lower is higher priority.

    Tier 0: directly changed test file
    Tier 1: exact symbol/call-site match or HTTP route match (including caller-propagated routes)
    Tier 2: direct module/helper import, file path, or filename match
    Tier 3: transitive caller/importer import or text reference
    """
    best = 4
    high_signal = 0
    for r in reasons:
        if r == "changed test file":
            best = 0
            high_signal += 4
        elif r.startswith(("symbol ", "route ")):
            best = min(best, 1)
            high_signal += 2
        elif r.startswith(("imports ", "helper ", "path ", "file ")):
            best = min(best, 2)
            high_signal += 1
        elif r.startswith(("caller ", "via ", "references ")):
            best = min(best, 3)
    return best, -high_signal


def _is_high_priority_test(reasons: list[str]) -> bool:
    return _reason_priority(reasons)[0] <= 1


LIGHT_TIER = 1   # changed or new tests, and tests that call a changed symbol or route; imports and text mentions are left to the wide run
TOUCHED_TIER = 0  # --touched (the pre-push hook): only the test files the change itself edits or creates


def light_tests(test_files: list[str], reasons: dict[str, list[str]], tier: int = LIGHT_TIER) -> list[str]:
    """The light selection (--light): the tests a change touches or creates, the tests that call a changed symbol or
    route (also through a caller, "symbol X (calls Y)"), and the tests that use a changed test helper or conftest.
    Module imports, path and name mentions, and import-only or text-reference chains are left to the wide run of the
    promotion to main, and the evidence names them as a deferred risk: on 22 Dec a three-file change selected about
    300 files through imports alone, and a test that only mentions a workflow's file name was pulled into a change of
    that workflow. A changed helper is code those tests run, so its users stay in: a broken fixture must fail here.
    With tier TOUCHED_TIER (--touched, the pre-push hook) only the changed or new test files and the users of a changed
    test helper run: the callers of a changed symbol or route are left to CI of the pull request."""
    return [t for t in test_files
            if _reason_priority(reasons.get(t, []))[0] <= tier
            or any(r.startswith("helper ") for r in reasons.get(t, []))]


def light_left_risk(affected: list[str], selected: list[str]) -> str:
    """The deferred risk of a light run: the affected test files it leaves to the wide run of main, never silently."""
    left = [t for t in affected if t not in set(selected)]
    if not left:
        return ""
    return (f"light run: {len(left)} of {len(affected)} affected test file(s) are left to the wide run of the "
            f"promotion to main ({', '.join(left[:4])}{', ...' if len(left) > 4 else ''})")


def discover_affected_tests(
    root: Path,
    merge_base: str,
    *,
    changed: list[str] | None = None,
    diff: str | None = None,
    ui_only: bool = False,
) -> DiscoveryResult:
    synthetic_diff = diff is not None
    changed_list = sorted(set(changed if changed is not None else collect_changed_files(root, merge_base)))
    if not changed_list:
        return DiscoveryResult(
            changed_files=[],
            test_files=[],
            browser_tests=[],
            ui_changed=False,
            reasons={},
            modules=[],
            routes=[],
            symbols=[],
            functional_files=[],
        )
    if merge_base == EMPTY_TREE and not synthetic_diff:
        # No base commit to compare against (a shallow clone without the base, a repository without history): every
        # file is new, so every test file is a changed one and every browser test is affected. Analysing the imports
        # of the whole repository would only say the same, and takes minutes on a loaded CI runner.
        every_unit = all_unit_test_files(root)
        return DiscoveryResult(
            changed_files=changed_list,
            test_files=[] if ui_only else every_unit,
            browser_tests=sorted(all_browser_test_files(root)),
            ui_changed=True,
            reasons={} if ui_only else {t: ["changed test file"] for t in every_unit},
            modules=[],
            routes=[],
            symbols=[],
            functional_files=changed_list,
            ui_reason="no base commit to compare against: every file is new",
        )
    diff_str = diff if diff is not None else collect_diff_text(root, merge_base)
    diff_lines_by_file = _split_diff_by_file(diff_str) if synthetic_diff else {}

    file_kinds: dict[str, tuple[str, set[str]]] = {}
    non_functional_files: set[str] = set()
    functional_files: list[str] = []
    for path in changed_list:
        kind, closure = _classify_file_change(
            root,
            merge_base,
            path,
            synthetic_diff=synthetic_diff,
            diff_lines_by_file=diff_lines_by_file,
        )
        file_kinds[path] = (kind, closure)
        if kind == "non_functional":
            non_functional_files.add(path)
        else:
            functional_files.append(path)

    if not functional_files:
        return DiscoveryResult(
            changed_files=changed_list,
            test_files=[],
            browser_tests=[],
            ui_changed=False,
            reasons={},
            modules=[],
            routes=[],
            symbols=[],
            functional_files=[],
        )

    unit_candidates = all_unit_test_files(root)
    unit_candidate_set = set(unit_candidates)
    browser_candidates = sorted(all_browser_test_files(root))
    browser_candidate_set = set(browser_candidates)
    all_test_py = all_test_python_files(root)

    # Map bare top-level test module stems (e.g. "http_board" -> "tests/http_board.py") and subpaths.
    test_stem_to_rel: dict[str, str] = {}
    for rel in all_test_py:
        p = Path(rel)
        if len(p.parts) == 2 and p.parts[0] == "tests":
            test_stem_to_rel[p.stem] = rel
        elif len(p.parts) == 3 and p.parts[0] == "tests" and p.parts[1] == "browser":
            test_stem_to_rel.setdefault(p.stem, rel)
        else:
            test_stem_to_rel[rel] = rel

    selected: set[str] = set()
    reasons: dict[str, list[str]] = {}
    browser_selected: set[str] = set()

    def add_reason(test_path: str, reason: str) -> None:
        selected.add(test_path)
        bucket = reasons.setdefault(test_path, [])
        if reason not in bucket:
            bucket.append(reason)

    # 1. Directly changed functional test files and test helpers.
    changed_test_helpers: set[str] = set()
    browser_shared_changed = False
    for path in functional_files:
        if path in unit_candidate_set:
            add_reason(path, "changed test file")
        elif path in browser_candidate_set:
            browser_selected.add(path)
        elif path.startswith("tests/browser/"):
            browser_shared_changed = True
            if path.endswith(".py"):
                changed_test_helpers.add(path)
        elif path.startswith("tests/") and path.endswith(".py"):
            changed_test_helpers.add(path)

    has_non_test_functional = any(not p.startswith("tests/") for p in functional_files)
    has_prod_py_functional = any(p.endswith(".py") and not p.startswith("tests/") for p in functional_files)
    has_test_functional = any(p.startswith("tests/") for p in functional_files)

    # 2. Build AST production module graph (only when functional production Python files changed).
    prod_info: dict[str, FileAstInfo] = {}
    known_mods: set[str] = set()
    fwd_imports: dict[str, set[str]] = defaultdict(set)
    rev_imports: dict[str, set[str]] = defaultdict(set)
    if has_prod_py_functional:
        prod_paths = all_production_python_files(root)
        known_mods = set(prod_paths)
        for mod, fpath in prod_paths.items():
            rel = fpath.relative_to(root).as_posix()
            info = _analyze_python_file(fpath, rel, known_mods, test_stem_to_rel, parse_embedded_snippets=False)
            prod_info[mod] = info
            deps = info.imported_modules - {mod}
            fwd_imports[mod] = deps
            for dep in deps:
                rev_imports[dep].add(mod)

    # Pre-analyze test Python files when needed for Python module/helper discovery or isolated-def fanout checks.
    need_test_ast = has_prod_py_functional or bool(changed_test_helpers) or has_test_functional
    test_info: dict[str, FileAstInfo] = {}
    test_texts: dict[str, str] = {}
    test_rev_imports: dict[str, set[str]] = defaultdict(set)
    effective_test_mods: dict[str, set[str]] = {}
    importer_counts: dict[str, int] = defaultdict(int)

    def ensure_test_analysis() -> None:
        if test_texts or (not has_non_test_functional and not need_test_ast):
            return
        targets = all_test_py if need_test_ast else unit_candidates
        for rel in targets:
            fpath = root / rel
            try:
                test_texts[rel] = fpath.read_text(encoding="utf-8", errors="replace")
            except OSError:
                test_texts[rel] = ""
                continue
            if need_test_ast:
                info = _analyze_python_file(fpath, rel, known_mods, test_stem_to_rel, parse_embedded_snippets=True)
                test_info[rel] = info
                for dep_test in info.imported_test_files:
                    if dep_test != rel:
                        test_rev_imports[dep_test].add(rel)
        if need_test_ast:
            for rel in [*unit_candidates, *browser_candidates]:
                eff_mods: set[str] = set()
                q_t: deque[str] = deque([rel])
                seen_t: set[str] = {rel}
                while q_t:
                    cur_t = q_t.popleft()
                    info_t = test_info.get(cur_t)
                    if not info_t:
                        continue
                    eff_mods.update(info_t.imported_modules)
                    for dep_t in info_t.imported_test_files:
                        if dep_t not in seen_t:
                            seen_t.add(dep_t)
                            q_t.append(dep_t)
                effective_test_mods[rel] = eff_mods
                if rel in unit_candidate_set:
                    for mod_name in eff_mods:
                        importer_counts[mod_name] += 1

    # 3. Collect changed production modules, isolated helpers, paths, filenames, and AST diff targets.
    diff_signals = extract_diff_targets(root, diff_str, skip_files=non_functional_files)
    routes: set[str] = set(diff_signals.routes)
    direct_mod_symbols: set[tuple[str, str]] = {
        (mod, sym) for mod, syms in diff_signals.module_symbols.items() for sym in syms
    }
    propagate_mod_symbols: set[tuple[str, str]] = {
        (mod, sym) for mod, syms in diff_signals.propagate_symbols.items() for sym in syms
    }

    ambiguous_names = _ambiguous_repo_filenames(root) if has_non_test_functional else set()
    target_modules: set[str] = set()
    target_paths: set[str] = set()
    anchored_paths: set[str] = set()
    path_join_patterns: dict[str, re.Pattern[str]] = {}
    target_filenames: set[str] = set()
    isolated_public_symbols: set[str] = set()
    isolated_scoped_symbols: dict[str, set[str]] = {}

    if any(kind == "isolated_defs" for kind, _ in file_kinds.values()):
        ensure_test_analysis()

    for path in functional_files:
        if path.startswith("tests/"):
            continue

        kind, closure = file_kinds[path]
        target_mod = module_name_for_path(path)

        # Narrow isolated top-level helper edits in high-fan-out or UI-root modules without dropping callers.
        mod_importers = importer_counts.get(target_mod, 0) if target_mod else 0
        if kind == "isolated_defs" and target_mod and (
            mod_importers >= HIGH_FANOUT_IMPORTER_THRESHOLD or target_mod in UI_ROOT_MODULES
        ):
            callers = {
                imp
                for imp in rev_imports.get(target_mod, ())
                if any((target_mod, sym) in prod_info[imp].sym_refs for sym in closure)
            }
            caller_fanout = len({t for t in unit_candidates if effective_test_mods.get(t, set()) & callers})
            has_unsafe_sym = any(
                (sym in GENERIC_SYMBOLS or len(sym) < 4)
                and not (sym.startswith("_") and not callers)
                for sym in closure
            )
            if not has_unsafe_sym and (caller_fanout < mod_importers or (not callers and target_mod in UI_ROOT_MODULES)):
                for sym in closure:
                    direct_mod_symbols.add((target_mod, sym))
                    propagate_mod_symbols.add((target_mod, sym))
                    if _is_compound_symbol(sym) or (sym.startswith("_") and len(sym) >= 6 and "_" in sym[1:]):
                        isolated_public_symbols.add(sym)
                    else:
                        isolated_scoped_symbols.setdefault(target_mod, set()).add(sym)
                dedicated = f"tests/test_{Path(path).stem}.py"
                if dedicated in unit_candidate_set and target_mod in effective_test_mods.get(dedicated, set()):
                    add_reason(dedicated, f"imports {target_mod}")
                continue

        fname = Path(path).name
        is_top_level = "/" not in path
        if is_top_level and (fname in GENERIC_FILENAMES or fname in {"server.py"}):
            anchored_paths.add(path)
        else:
            target_paths.add(path)
            join_pat = _nested_path_join_pattern(path)
            if join_pat is not None:
                path_join_patterns[path] = join_pat
            if fname not in GENERIC_FILENAMES and fname not in ambiguous_names:
                target_filenames.add(fname)
            if path.startswith("board-skills/"):
                target_paths.add("board-skills")

        if target_mod:
            target_modules.add(target_mod)

    # 4. Propagate edited symbols through the production AST call graph (intra-file + cross-module).
    propagated_mod_symbols: dict[tuple[str, str], str] = {}
    symbol_caller_mods: dict[str, set[str]] = defaultdict(set)  # caller_mod -> set of originating edited mods
    frontier: deque[tuple[str, str, int, str]] = deque(
        (mod, sym, 0, mod) for mod, sym in sorted(propagate_mod_symbols)
    )
    seen_sym_nodes: set[tuple[str, str]] = set(direct_mod_symbols)

    while frontier:
        cur_mod, cur_sym, depth, origin_mod = frontier.popleft()
        if depth >= MAX_CALL_HOPS:
            continue
        cur_info = prod_info.get(cur_mod)
        if cur_info and cur_info.tree is not None:
            for ref_line in _intra_file_reference_lines(cur_info.tree, cur_sym):
                enc_syms, enc_routes, _ = _enclosing_context_ast(cur_info.tree, ref_line)
                routes.update(enc_routes)
                for sym2 in enc_syms:
                    if (cur_mod, sym2) not in seen_sym_nodes:
                        seen_sym_nodes.add((cur_mod, sym2))
                        propagated_mod_symbols[(cur_mod, sym2)] = f"{cur_mod}.{cur_sym}"
                        frontier.append((cur_mod, sym2, depth + 1, origin_mod))

        for importer in sorted(rev_imports.get(cur_mod, ())):
            imp_info = prod_info.get(importer)
            if not imp_info:
                continue
            ref_lines = imp_info.sym_refs.get((cur_mod, cur_sym))
            if not ref_lines:
                continue
            if importer not in target_modules:
                symbol_caller_mods[importer].add(origin_mod)
            if imp_info.tree is not None:
                for ref_line in ref_lines:
                    if ref_line <= 0:
                        continue
                    enc_syms, enc_routes, _ = _enclosing_context_ast(imp_info.tree, ref_line)
                    routes.update(enc_routes)
                    for sym2 in enc_syms:
                        if (importer, sym2) not in seen_sym_nodes:
                            seen_sym_nodes.add((importer, sym2))
                            propagated_mod_symbols[(importer, sym2)] = f"{cur_mod}.{cur_sym}"
                            frontier.append((importer, sym2, depth + 1, origin_mod))

    # Direct reverse-importer propagation for changed modules with module-level edits, no symbol-callers,
    # or bounded fanout so leaf modules (e.g. board.actor, board.statsview, board.engines.*) never drop to 0 tests.
    reverse_importer_mods: dict[str, set[str]] = defaultdict(set)
    for mod in sorted(target_modules):
        direct_importers = rev_imports.get(mod, set())
        has_symbol_callers = any(mod in origins for origins in symbol_caller_mods.values())
        if mod in diff_signals.module_level_edits or not has_symbol_callers or len(direct_importers) <= DIRECT_IMPORTER_FANOUT_LIMIT:
            for importer in direct_importers:
                if importer not in target_modules:
                    reverse_importer_mods[importer].add(mod)

    # 5. Derive UI/browser impact from the AST module & call graph rather than a brittle static list.
    ui_direct_deps: set[str] = set(UI_ROOT_MODULES)
    for ui_root in UI_ROOT_MODULES:
        ui_direct_deps.update(fwd_imports.get(ui_root, ()))

    ui_changed = browser_shared_changed or any(p.startswith("static/") for p in functional_files)
    ui_reason = ""
    if browser_shared_changed:
        ui_reason = "a shared browser-test helper changed"
    elif ui_changed:
        ui_reason = "static/ assets changed: " + ", ".join(p for p in functional_files if p.startswith("static/"))
    if not ui_changed and (
        bool(target_modules & ui_direct_deps)
        or bool(set(symbol_caller_mods) & ui_direct_deps)
        or bool(set(reverse_importer_mods) & ui_direct_deps)
    ):
        ui_changed = True
        bridge = (target_modules & ui_direct_deps) | (set(symbol_caller_mods) & ui_direct_deps) | (set(reverse_importer_mods) & ui_direct_deps)
        ui_reason = (
            "changed code reaches the UI modules (" + ", ".join(sorted(UI_ROOT_MODULES)) + ") through "
            + ", ".join(sorted(bridge)[:6])
        )

    if ui_only and (ui_changed or bool(browser_selected)):
        return DiscoveryResult(
            changed_files=changed_list,
            test_files=[],
            browser_tests=browser_candidates if ui_changed else sorted(browser_selected),
            ui_changed=True,
            reasons={},
            modules=sorted(target_modules),
            routes=sorted(routes),
            symbols=sorted(diff_signals.symbols | isolated_public_symbols),
            functional_files=functional_files,
            ui_reason=ui_reason or "browser tests reference the changed modules, routes or symbols",
        )

    # 6. Analyze test files (lazy) and propagate test-helper dependencies.
    ensure_test_analysis()

    if "tests/conftest.py" in changed_test_helpers:
        for test_rel in unit_candidates:
            add_reason(test_rel, "helper tests/conftest.py")
    if "tests/browser/conftest.py" in changed_test_helpers:
        ui_changed = True
        ui_reason = ui_reason or "tests/browser/conftest.py changed"
        browser_selected.update(browser_candidates)

    helper_seeds = changed_test_helpers | {p for p in functional_files if p in unit_candidate_set or p in browser_candidate_set}
    helper_queue: deque[tuple[str, str]] = deque((h, h) for h in sorted(helper_seeds))
    seen_helper_edges: set[tuple[str, str]] = set()
    while helper_queue:
        cur_helper, origin_helper = helper_queue.popleft()
        for dependent in sorted(test_rev_imports.get(cur_helper, ())):
            if (dependent, origin_helper) in seen_helper_edges:
                continue
            seen_helper_edges.add((dependent, origin_helper))
            if dependent in unit_candidate_set and dependent != origin_helper:
                add_reason(dependent, f"helper {origin_helper}")
            elif dependent in browser_candidate_set and dependent != origin_helper:
                browser_selected.add(dependent)
            helper_queue.append((dependent, origin_helper))

    # Build match patterns. Restrict plain-text module regex to dotted/compound module names (not bare 'server'/'skills').
    mod_patterns = {
        mod: re.compile(rf"(?<![A-Za-z0-9_.]){re.escape(mod)}(?![A-Za-z0-9_])")
        for mod in sorted(target_modules)
        if "." in mod or "_" in mod
    }
    route_patterns = {
        route: re.compile(rf"{re.escape(route)}(?![A-Za-z0-9_-])")
        for route in sorted(routes)
    }
    qualified_sym_patterns = {
        (mod, sym): re.compile(rf"\b{re.escape(mod.rsplit('.', 1)[-1])}\.{re.escape(sym)}\b")
        for mod, sym in sorted(direct_mod_symbols)
    }
    compound_symbols = sorted(
        {sym for sym in diff_signals.symbols if _is_compound_symbol(sym)} | isolated_public_symbols
    )
    compound_sym_patterns = {
        sym: re.compile(rf"\b{re.escape(sym)}\b")
        for sym in compound_symbols
    }
    scoped_symbol_patterns = {
        mod: {sym: re.compile(rf"\b{re.escape(sym)}\b") for sym in sorted(syms)}
        for mod, syms in isolated_scoped_symbols.items()
    }
    anchored_path_patterns = {
        rel_path: _repo_anchored_path_pattern(rel_path)
        for rel_path in sorted(anchored_paths)
    }
    filename_patterns = {
        fname: re.compile(rf"(?<![A-Za-z0-9_.-]){re.escape(fname)}(?![A-Za-z0-9_.-])")
        for fname in sorted(target_filenames)
    }

    caller_mod_set = set(symbol_caller_mods)
    reverse_mod_set = set(reverse_importer_mods)
    hit_weights: dict[str, int] = defaultdict(int)

    for test_rel in unit_candidates:
        test_text = test_texts.get(test_rel)
        if test_text is None:
            continue
        test_file_info = test_info.get(test_rel)
        direct_imports = test_file_info.imported_modules if test_file_info else set()
        eff_imports = effective_test_mods.get(test_rel, direct_imports)
        sym_refs = test_file_info.sym_refs if test_file_info else {}

        # Direct edited-symbol AST / qualified matches (Priority 1).
        matched_syms: set[str] = set()
        for mod, sym in sorted(direct_mod_symbols):
            ref_lines = sym_refs.get((mod, sym))
            if ref_lines:
                add_reason(test_rel, f"symbol {mod}.{sym}")
                matched_syms.add(sym)
                hit_weights[test_rel] += len(ref_lines)
            else:
                q_hits = qualified_sym_patterns[(mod, sym)].findall(test_text)
                if q_hits:
                    add_reason(test_rel, f"symbol {mod}.{sym}")
                    matched_syms.add(sym)
                    hit_weights[test_rel] += len(q_hits)
        for (mod, sym), origin in sorted(propagated_mod_symbols.items()):
            ref_lines = sym_refs.get((mod, sym))
            if ref_lines:
                add_reason(test_rel, f"symbol {mod}.{sym} (calls {origin})")
                matched_syms.add(sym)
                hit_weights[test_rel] += len(ref_lines)
        for sym, pat in compound_sym_patterns.items():
            if sym not in matched_syms:
                c_hits = pat.findall(test_text)
                if c_hits:
                    add_reason(test_rel, f"symbol {sym}")
                    hit_weights[test_rel] += len(c_hits)
        for mod, sym_map in scoped_symbol_patterns.items():
            if mod in eff_imports:
                for sym, pat in sym_map.items():
                    if sym not in matched_syms:
                        s_hits = pat.findall(test_text)
                        if s_hits:
                            add_reason(test_rel, f"symbol {mod}.{sym}")
                            hit_weights[test_rel] += len(s_hits)

        # HTTP route matches (direct or caller-propagated, Priority 1).
        for route, pat in route_patterns.items():
            r_hits = pat.findall(test_text)
            if r_hits:
                add_reason(test_rel, f"route {route}")
                hit_weights[test_rel] += len(r_hits)

        # Direct module imports & references (Priority 2 / 3).
        if target_modules:
            for mod in sorted(eff_imports & target_modules):
                add_reason(test_rel, f"imports {mod}")
            for mod, pat in mod_patterns.items():
                if mod not in eff_imports and pat.search(test_text):
                    add_reason(test_rel, f"references {mod}")

        # Verified AST symbol-caller modules & bounded direct reverse-importer modules (Priority 3).
        for caller_mod in sorted(direct_imports & caller_mod_set):
            origins = ",".join(sorted(symbol_caller_mods[caller_mod]))
            add_reason(test_rel, f"caller {caller_mod} (via {origins})")
        for rev_mod in sorted(direct_imports & reverse_mod_set):
            if rev_mod in caller_mod_set:
                continue
            origins = ",".join(sorted(reverse_importer_mods[rev_mod]))
            add_reason(test_rel, f"via {rev_mod} (imports {origins})")

        # Path & filename references (Priority 2).
        for rel_path in sorted(target_paths):
            if rel_path in test_text:
                add_reason(test_rel, f"path {rel_path}")
            else:
                jpat = path_join_patterns.get(rel_path)
                if jpat is not None and jpat.search(test_text):
                    add_reason(test_rel, f"path {rel_path}")
        for rel_path, pat in anchored_path_patterns.items():
            if pat.search(test_text):
                add_reason(test_rel, f"path {rel_path}")
        for fname, pat in filename_patterns.items():
            if pat.search(test_text):
                add_reason(test_rel, f"file {fname}")

    # Also check browser tests directly against routes/modules/symbols so browser-only regressions trigger ui_changed.
    if not ui_changed and has_non_test_functional:
        for b_rel in browser_candidates:
            b_text = test_texts.get(b_rel, "")
            b_info = test_info.get(b_rel)
            b_imports = effective_test_mods.get(b_rel, b_info.imported_modules if b_info else set())
            b_refs = b_info.sym_refs if b_info else {}
            if (
                (b_imports & target_modules)
                or any((m, s) in b_refs for m, s in direct_mod_symbols)
                or any(pat.search(b_text) for pat in route_patterns.values())
            ):
                ui_changed = True
                ui_reason = ui_reason or f"browser test {b_rel} references the changed modules, routes or symbols"
                browser_selected.add(b_rel)

    if ui_changed:
        browser_selected.update(browser_candidates)

    ordered = sorted(
        selected,
        key=lambda p: (*_reason_priority(reasons.get(p, [])), -hit_weights.get(p, 0), p),
    )
    all_symbols = sorted(diff_signals.symbols | isolated_public_symbols)
    return DiscoveryResult(
        changed_files=changed_list,
        test_files=ordered,
        browser_tests=sorted(browser_selected),
        ui_changed=ui_changed,
        reasons=reasons,
        modules=sorted(target_modules),
        routes=sorted(routes),
        symbols=all_symbols,
        functional_files=functional_files,
        ui_reason=ui_reason if ui_changed else "",
    )


def _python_has_modules(*modules: str) -> bool:
    return all(importlib.util.find_spec(m) is not None for m in modules)


def _direct_requirements(root: Path = ROOT) -> list[str]:
    """The project's dependencies installed from a URL (agent-engines from its tagged release), as pyproject.toml pins
    them: an isolated `uv run --no-project` has no other way to get them."""
    import tomllib  # here: a repository whose ruff targets an older Python sorts it as third-party at the top

    try:
        deps = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8")).get("project", {}).get("dependencies", [])
    except (OSError, tomllib.TOMLDecodeError):
        return []
    return [d for d in deps if isinstance(d, str) and " @ " in d]


def _pytest_command(include_playwright: bool = False, parallel: bool = False) -> tuple[list[str], bool]:
    """Return (pytest_argv_prefix, xdist_available)."""
    needed: tuple[str, ...] = ("pytest", "pydantic", "cryptography", "playwright") if include_playwright else (
        "pytest", "pydantic", "cryptography")
    needed += tuple(req.split(" @ ", 1)[0].strip().replace("-", "_") for req in _direct_requirements())
    if _python_has_modules(*needed):
        has_xdist = parallel and _python_has_modules("xdist")
        if has_xdist or not parallel or not shutil.which("uv"):
            if parallel and not has_xdist:
                print("[pre-pr-check] WARNING: pytest-xdist is not installed for this Python and uv is not on PATH: "
                      "tests run one at a time (pip install pytest-xdist)", flush=True)
            return [sys.executable, "-m", "pytest"], has_xdist
        # this Python has pytest but not xdist: a serial run takes ~50 min where a parallel one takes minutes
    if shutil.which("uv"):
        cmd = ["uv", "run", "--no-project", "--with", "pydantic", "--with", "cryptography", "--with", "tzdata", "--with", "pytest", "--with", "pyyaml"]
        for req in _direct_requirements():
            cmd.extend(["--with", req])
        if parallel:
            cmd.extend(["--with", "pytest-xdist"])
        if include_playwright:
            cmd.extend(["--with", "playwright"])
        cmd.extend(["python", "-m", "pytest"])
        return cmd, parallel
    if shutil.which("pytest"):
        return ["pytest"], False
    raise RuntimeError("pytest is not available (neither in current Python nor via uv/PATH)")


def playwright_chromium_available() -> bool:
    probe_code = (
        "import pathlib; from playwright.sync_api import sync_playwright; "
        "p = sync_playwright().start(); "
        "ok = pathlib.Path(p.chromium.executable_path).is_file(); "
        "p.stop(); raise SystemExit(0 if ok else 1)"
    )
    if _python_has_modules("playwright"):
        probe = subprocess.run([sys.executable, "-c", probe_code], capture_output=True, text=True, check=False)
        return probe.returncode == 0
    if shutil.which("uv"):
        probe = subprocess.run(
            ["uv", "run", "--no-project", "--with", "playwright", "python", "-c", probe_code],
            capture_output=True,
            text=True,
            check=False,
        )
        return probe.returncode == 0
    return False


def _ruff_command() -> list[str]:
    if shutil.which("ruff"):
        return ["ruff", "check", "."]
    if shutil.which("uvx"):
        return ["uvx", "ruff", "check", "."]
    raise RuntimeError("ruff is not available (neither on PATH nor via uvx)")


def _mypy_commands(root: Path, version: str) -> list[tuple[str, list[str]]]:
    extra = [] if (root / "pyproject.toml").is_file() else ["."]
    native_cache = ".mypy_cache/native"
    win32_cache = ".mypy_cache/win32"
    if shutil.which("uvx"):
        base = ["uvx", "--with", "pydantic", f"mypy=={version}"]
        for req in _direct_requirements(root):  # agent-engines' types, not Any (ignore_missing_imports)
            base[1:1] = ["--with", req]
        return [
            (f"mypy=={version}", [*base, "--cache-dir", native_cache, *extra]),
            (f"mypy=={version} --platform win32", [*base, "--platform", "win32", "--cache-dir", win32_cache, *extra]),
        ]
    if shutil.which("mypy"):
        return [
            ("mypy", ["mypy", "--cache-dir", native_cache, *extra]),
            ("mypy --platform win32", ["mypy", "--platform", "win32", "--cache-dir", win32_cache, *extra]),
        ]
    raise RuntimeError("mypy is not available (neither via uvx nor on PATH)")


def _eslint_command(root: Path) -> list[str] | None:
    if not (root / "static" / "board.js").is_file():
        return None
    if not (root / "eslint.config.mjs").is_file():
        return None
    bin_dir = root / "node_modules" / ".bin"
    candidates = [bin_dir / "eslint.cmd", bin_dir / "eslint"] if os.name == "nt" else [bin_dir / "eslint"]
    for cand in candidates:
        if cand.is_file():
            return [str(cand), "static/board.js"]
    return None


# Repository-locating variables git exports to hooks. Tests must never inherit them, or their own
# git commands act on the pushing repository instead of their temporary ones.
_GIT_REPO_ENV = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_PREFIX",
        "GIT_NAMESPACE",
        "GIT_CEILING_DIRECTORIES",
        "GIT_DISCOVERY_ACROSS_FILESYSTEM",
        "GIT_QUARANTINE_PATH",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_GRAFT_FILE",
        "GIT_REPLACE_REF_BASE",
        "GIT_SHALLOW_FILE",
        "GIT_NO_REPLACE_OBJECTS",
        "GIT_PUSH_OPTION_COUNT",
        "GIT_CONFIG",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
    }
)


def _child_env(root: Path, extra: dict[str, str] | None = None, active_token: str | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in _GIT_REPO_ENV and not k.upper().startswith(("GIT_PUSH_OPTION_", "GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }
    if extra:
        env.update(extra)
    active = [p for p in env.get("BOARD_PRE_PR_ROOT", "").split(os.pathsep) if p]
    resolved = str(root.resolve())
    if resolved not in active:
        active.append(resolved)
    env["BOARD_PRE_PR_ROOT"] = os.pathsep.join(active)
    if active_token:
        raw_existing = env.get("BOARD_PRE_PR_TOKEN", "").strip()
        token_map: dict[str, str] = {}
        if raw_existing:
            try:
                parsed = json.loads(raw_existing)
                if isinstance(parsed, dict):
                    token_map = {str(k): str(v) for k, v in parsed.items()}
            except ValueError:
                token_map = {}
        token_map[resolved] = active_token
        env["BOARD_PRE_PR_TOKEN"] = json.dumps(token_map)
    return env


def _run_step(label: str, cmd: list[str], cwd: Path, env: dict[str, str] | None = None) -> int:
    print(f"[pre-pr-check] ==> {label}: {' '.join(cmd)}", flush=True)
    proc = subprocess.run(cmd, cwd=cwd, env=env, check=False)
    if proc.returncode != 0:
        print(f"[pre-pr-check] FAILED ({proc.returncode}): {label}", file=sys.stderr, flush=True)
    return proc.returncode


_PYTEST_COUNT_RE = re.compile(r"(\d+) (passed|failed|skipped|xfailed|xpassed|warnings?|errors?|deselected)")
_PYTEST_FAILED_RE = re.compile(r"^(?:FAILED|ERROR) (\S+)")


def parse_pytest_output(text: str) -> dict[str, Any]:
    """Counts and failed ids from pytest's own summary: a passing rerun must still show what the first run saw."""
    counts = {"passed": 0, "failed": 0, "skipped": 0, "warnings": 0, "errors": 0}
    failed_ids: list[str] = []
    for line in text.splitlines():
        m = _PYTEST_FAILED_RE.match(line)
        if m:
            failed_ids.append(m.group(1))
    for line in reversed(text.splitlines()):
        if re.search(r"\bin \d+(?:\.\d+)?s\b", line) and _PYTEST_COUNT_RE.search(line):
            for num, word in _PYTEST_COUNT_RE.findall(line):
                key = "warnings" if word.startswith("warning") else "errors" if word.startswith("error") else word
                if key in counts:
                    counts[key] += int(num)
            break
    return {**counts, "failed_ids": failed_ids[:50]}


def _run_pytest_step(label: str, cmd: list[str], cwd: Path, env: dict[str, str], log: RunLog | None) -> int:
    """Like _run_step, but echoes the output live while keeping it to record failures, skips and warnings."""
    print(f"[pre-pr-check] ==> {label}: {' '.join(cmd)}", flush=True)
    proc = subprocess.Popen(
        cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
    )
    kept: deque[str] = deque(maxlen=4000)
    for line in proc.stdout or ():
        sys.stdout.write(line)
        sys.stdout.flush()
        kept.append(line)
    rc = proc.wait()
    if log is not None:
        log.steps.append({"label": label, "returncode": rc, **parse_pytest_output("".join(kept))})
    if rc != 0:
        print(f"[pre-pr-check] FAILED ({rc}): {label}", file=sys.stderr, flush=True)
    return rc


@dataclasses.dataclass
class _StepOutcome:
    label: str
    cmd: list[str]
    returncode: int
    stdout: str
    stderr: str
    elapsed: float


def _run_captured_step(label: str, cmd: list[str], cwd: Path, env: dict[str, str]) -> _StepOutcome:
    started = time.monotonic()
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return _StepOutcome(
        label=label,
        cmd=cmd,
        returncode=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
        elapsed=time.monotonic() - started,
    )


def _js_checks_needed(discovery: DiscoveryResult | None, full: bool = False) -> bool:
    """Whether node --check and ESLint run: always unscoped, else when board.js, the lint config or the npm manifest changed."""
    if full or discovery is None or not discovery.changed_files:
        return True
    return any(p in JS_CHECK_TRIGGER_FILES for p in discovery.changed_files)


def eslint_missing_note(root: Path, discovery: DiscoveryResult | None, full: bool = False) -> str | None:
    """The note printed when the JS checks are selected but local ESLint is not installed, so only node --check runs."""
    if not (root / "static" / "board.js").is_file() or not _js_checks_needed(discovery, full):
        return None
    if _eslint_command(root) is not None or not (root / "eslint.config.mjs").is_file():
        return None
    why = ", ".join(p for p in (discovery.changed_files if discovery else []) if p in JS_CHECK_TRIGGER_FILES) or "full run"
    return (
        f"[pre-pr-check] Note: ESLint step selected ({why}) but local node_modules/.bin/eslint is not installed; "
        "run 'npm ci --ignore-scripts && npm run lint' for full ESLint parity."
    )


def _static_check_steps(
    root: Path,
    base_ref: str,
    mypy_version: str,
    *,
    active_token: str | None = None,
    discovery: DiscoveryResult | None = None,
    full: bool = False,
) -> list[tuple[str, list[str], dict[str, str]]]:
    base_env = _child_env(root, active_token=active_token)
    steps: list[tuple[str, list[str], dict[str, str]]] = []

    scoped = (not full) and (discovery is not None) and bool(discovery.changed_files)
    changed = discovery.changed_files if discovery is not None else []
    functional = set(discovery.functional_files) if discovery is not None else set(changed)

    need_py = (not scoped) or any(
        p.endswith(".py") or p in {"pyproject.toml", ".github/workflows/checks.yml"} for p in changed
    )
    # The lint config and the npm manifest decide what ESLint checks: an edit to them alone must still lint board.js.
    need_js = _js_checks_needed(discovery, full)
    need_encoding = (not scoped) or any(p.startswith(ENCODING_CHECK_PREFIXES) for p in changed)
    need_test_quality = (not scoped) or any(
        p.startswith(TEST_QUALITY_PREFIXES) or p == "scripts/check_test_quality.py" for p in changed
    )
    if full or discovery is None:
        need_strict_telemetry = True
    else:
        need_strict_telemetry = (
            STRICT_TELEMETRY_TEST in discovery.test_files
            or bool(functional & STRICT_TELEMETRY_TRIGGER_FILES)
        )

    if need_py:
        steps.append(("ruff", _ruff_command(), base_env))
        for label, cmd in _mypy_commands(root, mypy_version):
            steps.append((label, cmd, base_env))
    if need_js and (root / "static" / "board.js").is_file():
        steps.append(("node --check static/board.js", ["node", "--check", "static/board.js"], base_env))
        eslint_cmd = _eslint_command(root)
        if eslint_cmd is not None:
            steps.append(("eslint static/board.js", eslint_cmd, base_env))
    if need_encoding and (root / "scripts" / "check_encoding.py").is_file():
        steps.append(("check_encoding.py", [sys.executable, "-I", "scripts/check_encoding.py"], base_env))
    if need_test_quality and (root / "scripts" / "check_test_quality.py").is_file():
        quality_cmd = [sys.executable, "-I", "scripts/check_test_quality.py", base_ref, "HEAD"]
        if not working_tree_clean(root):
            quality_cmd.insert(3, "--working-tree")
        steps.append(("check_test_quality.py", quality_cmd, base_env))
    if need_strict_telemetry and (root / STRICT_TELEMETRY_TEST).is_file():
        steps.append(
            (
                "strict telemetry (wave5b)",
                [sys.executable, "-I", STRICT_TELEMETRY_TEST],
                _child_env(root, {"BOARD_POLICY": "strict"}, active_token=active_token),
            )
        )
    return steps


select_static_checks = _static_check_steps


def run_static_checks(
    root: Path,
    base_ref: str,
    mypy_version: str,
    *,
    active_token: str | None = None,
    discovery: DiscoveryResult | None = None,
    full: bool = False,
) -> int:
    steps = _static_check_steps(
        root,
        base_ref,
        mypy_version,
        active_token=active_token,
        discovery=discovery,
        full=full,
    )
    if not steps:
        print("[pre-pr-check] No static checks needed for changed files.", flush=True)
        return 0
    started = time.monotonic()
    print(f"[pre-pr-check] Running {len(steps)} static check(s) concurrently...", flush=True)
    with ThreadPoolExecutor(max_workers=len(steps)) as pool:
        futures = [pool.submit(_run_captured_step, label, cmd, root, env) for label, cmd, env in steps]
        outcomes = [f.result() for f in futures]

    first_rc = 0
    for res in outcomes:
        status = "OK" if res.returncode == 0 else f"FAILED ({res.returncode})"
        print(f"[pre-pr-check] ==> {res.label} [{status}, {res.elapsed:.2f}s]: {' '.join(res.cmd)}", flush=True)
        if res.stdout:
            sys.stdout.write(res.stdout)
            if not res.stdout.endswith("\n"):
                sys.stdout.write("\n")
            sys.stdout.flush()
        if res.stderr:
            sys.stderr.write(res.stderr)
            if not res.stderr.endswith("\n"):
                sys.stderr.write("\n")
            sys.stderr.flush()
        if res.returncode != 0 and first_rc == 0:
            first_rc = res.returncode

    total_elapsed = time.monotonic() - started
    if first_rc != 0:
        failed_labels = [res.label for res in outcomes if res.returncode != 0]
        print(
            f"[pre-pr-check] Static checks FAILED in {total_elapsed:.2f}s: {', '.join(failed_labels)}",
            file=sys.stderr,
            flush=True,
        )
    else:
        print(f"[pre-pr-check] All {len(steps)} static check(s) passed in {total_elapsed:.2f}s.", flush=True)
    return first_rc


def test_workers(root: Path | None = None) -> int:
    """pytest workers for this check, never -n auto (32 on the owner's PC, ~10 GB a run): BOARD_TEST_WORKERS or
    PYTEST_XDIST_AUTO_NUM_WORKERS, else board-settings.json "test_workers" (the Board's Settings sheet), else
    BOARD_TEST_WORKERS in .env, else what this host's RAM fits (board/hostmem.py: one per 4 GB, at most 6). Always 1..64."""
    root = root or Path(__file__).resolve().parent.parent
    raw: Any = os.environ.get("BOARD_TEST_WORKERS") or os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS")
    if not raw:
        try:
            raw = json.loads((root / "board-settings.json").read_text(encoding="utf-8")).get("test_workers")
        except (OSError, ValueError, AttributeError):
            raw = None
    if not raw:
        try:
            for line in (root / ".env").read_text(encoding="utf-8").splitlines():
                key, _, value = line.strip().removeprefix("export ").partition("=")
                if key.strip() == "BOARD_TEST_WORKERS":
                    raw = value.split("#", 1)[0].strip().strip("'\"")
        except OSError:
            pass
    if not raw:
        return _host_default_workers(root)
    try:
        return max(1, min(64, int(raw)))
    except (TypeError, ValueError):
        return _host_default_workers(root)


def _host_default_workers(root: Path) -> int:
    """board/hostmem.py's default for this host, loaded by path (this script imports nothing of the board); 6 if it
    can't be loaded."""
    try:
        spec = importlib.util.spec_from_file_location("_board_hostmem", root / "board" / "hostmem.py")
        if spec is None or spec.loader is None:
            return 6
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return int(mod.default_workers())
    except (OSError, ImportError, SyntaxError, AttributeError, TypeError, ValueError):
        return 6


def run_pytest_batches(
    root: Path,
    test_files: list[str],
    batch_size: int = 60,
    *,
    active_token: str | None = None,
    log: RunLog | None = None,
) -> int:
    if not test_files:
        print("[pre-pr-check] No affected pytest files discovered.", flush=True)
        return 0
    want_parallel = len(test_files) >= 2
    base_cmd, has_xdist = _pytest_command(include_playwright=False, parallel=want_parallel)
    env = _child_env(root, active_token=active_token)
    total_batches = (len(test_files) + batch_size - 1) // batch_size
    for idx in range(total_batches):
        batch = test_files[idx * batch_size : (idx + 1) * batch_size]
        label = f"pytest batch {idx + 1}/{total_batches} ({len(batch)} files)"
        extra = ["-n", str(test_workers()), "--dist", "loadfile", "--no-loadscope-reorder"] if (has_xdist and len(batch) >= 2) else []
        cmd = [*base_cmd, *batch, *extra, "-q", "-p", "no:cacheprovider"]
        rc = _run_pytest_step(label, cmd, root, env, log)
        if rc != 0:
            return rc
    return 0


def run_browser_tests(
    root: Path,
    browser_files: list[str],
    explicit: bool,
    *,
    active_token: str | None = None,
    log: RunLog | None = None,
) -> int:
    if not browser_files:
        return 0
    if not playwright_chromium_available():
        why = "--browser requested" if explicit else "UI/browser-affecting files changed"
        print(
            f"[pre-pr-check] FAILED: {why} ({len(browser_files)} browser test file(s)), "
            "but Playwright Chromium is not available locally. Install it with: python -m playwright install chromium",
            file=sys.stderr,
            flush=True,
        )
        return 1
    want_parallel = len(browser_files) >= 2
    base_cmd, has_xdist = _pytest_command(include_playwright=True, parallel=want_parallel)
    extra = ["-n", str(test_workers()), "--dist", "worksteal"] if (has_xdist and len(browser_files) >= 2) else []
    cmd = [*base_cmd, *browser_files, *extra, "-q", "-p", "no:cacheprovider"]
    return _run_pytest_step(
        f"browser tests ({len(browser_files)} files)", cmd, root, _child_env(root, active_token=active_token), log
    )


DOC_SUFFIXES = (".md", ".mdx", ".rst", ".txt")
_MD_FENCE_RE = re.compile(r"^(```|~~~).*?^\1", re.DOTALL | re.MULTILINE)
_MD_LINK_RE = re.compile(r"\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")


def is_docs_only(changed: list[str]) -> bool:
    return bool(changed) and all(p.startswith("docs/") or p.endswith(DOC_SUFFIXES) for p in changed)


def check_docs_links(root: Path, changed: list[str]) -> list[str]:
    """Relative links in changed Markdown files that point at nothing. Web links are not fetched."""
    problems: list[str] = []
    for rel in changed:
        path = root / rel
        if not rel.endswith(".md") or not path.is_file():
            continue
        try:
            text = _MD_FENCE_RE.sub("", path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            problems.append(f"{rel}: unreadable ({exc})")
            continue
        for target in _MD_LINK_RE.findall(text):
            if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", target) or target.startswith("#"):
                continue
            clean = urllib.parse.unquote(target.split("#", 1)[0].split("?", 1)[0])
            if not clean:
                continue
            resolved = root / clean.lstrip("/") if clean.startswith("/") else path.parent / clean
            if not resolved.exists():
                problems.append(f"{rel}: broken link {target}")
    return problems


def bounded_domain_tests(
    discovery: DiscoveryResult, unit_candidates: list[str]
) -> tuple[dict[str, list[str]], list[str]]:
    """For production files no selected test reaches, run a bounded set of tests of the same domain and flag the gap."""
    added: dict[str, list[str]] = {}
    gaps: list[str] = []
    for rel in discovery.functional_files:
        if not rel.endswith(".py") or rel.startswith("tests/"):
            continue
        needles = {rel}
        mod = module_name_for_path(rel)
        if mod:
            needles.add(mod)
        pats = [re.compile(rf"(?<![\w.]){re.escape(n)}(?![\w])") for n in needles]
        if any(pat.search(r) for rs in discovery.reasons.values() for r in rs for pat in pats):
            continue
        stem = Path(rel).stem
        domains = {stem, stem.split("_", 1)[0]} - {""}
        found = sorted({t for t in unit_candidates for d in domains if Path(t).name.startswith(f"test_{d}") and len(d) >= 3})
        for t in found[:DOMAIN_CHECK_LIMIT]:
            added.setdefault(t, []).append(f"bounded domain check: no direct dependency found for {rel}")
        gaps.append(
            f"unclear dependencies for {rel}: no test reaches it directly; "
            + (f"ran {min(len(found), DOMAIN_CHECK_LIMIT)} of {len(found)} same-domain test file(s)" if found else "no same-domain test exists")
        )
    return added, gaps


def deferred_risks(
    discovery: DiscoveryResult,
    *,
    truncated: int,
    domain_gaps: list[str],
    prior_failures: list[dict[str, Any]],
    host_is_windows: bool,
) -> list[str]:
    risks = list(domain_gaps)
    if truncated:
        risks.append(f"{truncated} lower-priority test file(s) were capped by --max-tests and are not covered")
    windows = [p for p in discovery.changed_files if WINDOWS_PATH_RE.match(p)]
    if windows and not host_is_windows:
        risks.append(
            "Windows-specific files changed (" + ", ".join(windows[:4]) + "): this run cannot verify them; "
            "request the board's Windows verification"
        )
    if discovery.changed_files and not discovery.functional_files and not is_docs_only(discovery.changed_files):
        risks.append("no functional change found (comments or whitespace only): only static checks apply")
    for attempt in prior_failures:
        failed = ", ".join(attempt.get("failed") or []) or "no test id recorded"
        risks.append(
            f"an earlier run of this same tree failed in {attempt.get('step')} ({failed}); a passing rerun does not "
            "explain it: find the cause before trusting the pass"
        )
    return risks


def build_evidence(
    *,
    base_ref: str,
    merge_base: str,
    head_sha: str,
    key: dict[str, str],
    discovery: DiscoveryResult,
    unit_tests: list[str],
    browser_tests: list[str],
    reasons: dict[str, list[str]],
    requested: Requested,
    explicit_browser: bool,
    risks: list[str],
    docs_problems: list[str],
    result: str,
    reason: str,
    observations: dict[str, Any] | None = None,
) -> dict[str, Any]:
    browser_why = (
        "requested with --browser" if explicit_browser
        else f"UI/browser contract changed: {discovery.ui_reason or 'see changed files'}"
    )
    return {
        "schema": EVIDENCE_SCHEMA,
        "result": result,
        "reason": reason,
        "base": {"ref": base_ref, "merge_base": merge_base},
        "head": head_sha,
        "key": key,
        "changed_files": discovery.changed_files,
        "docs_only": is_docs_only(discovery.changed_files),
        "docs_problems": docs_problems,
        "full": requested.full,
        "selected_tests": [
            {"path": t, "blob": requested.unit.get(t, ""), "why": reasons.get(t) or (["full suite"] if requested.full else ["selected"])}
            for t in unit_tests
        ],
        "browser_tests": [
            {"path": t, "blob": requested.browser.get(t, ""), "why": reasons.get(t) or [browser_why]}
            for t in browser_tests
        ],
        "signals": {
            "modules": discovery.modules[:50],
            "routes": discovery.routes[:50],
            "symbols": discovery.symbols[:50],
        },
        "manifest_digest": manifest_digest({**requested.unit, **{f"browser:{k}": v for k, v in requested.browser.items()}}),
        "deferred_risks": risks,
        "observations": observations or {},
    }


def validate_evidence(evidence: Any) -> list[str]:
    """Problems with a document claiming to be pre-pr-evidence/1; empty means well formed."""
    if not isinstance(evidence, dict):
        return ["evidence is not an object"]
    problems: list[str] = []
    if evidence.get("schema") != EVIDENCE_SCHEMA:
        problems.append(f"schema is not {EVIDENCE_SCHEMA}")
    if evidence.get("result") not in EVIDENCE_RESULTS:
        problems.append(f"result must be one of {', '.join(EVIDENCE_RESULTS)}")
    if not isinstance(evidence.get("reason"), str) or not evidence.get("reason"):
        problems.append("reason is missing")
    key = evidence.get("key")
    if not isinstance(key, dict) or any(f not in key for f in KEY_FIELDS):
        problems.append("key must name " + ", ".join(KEY_FIELDS))
    for field in ("changed_files", "selected_tests", "browser_tests", "deferred_risks"):
        if not isinstance(evidence.get(field), list):
            problems.append(f"{field} must be a list")
    for field in ("selected_tests", "browser_tests"):
        for item in evidence.get(field) or []:
            if not isinstance(item, dict) or not item.get("path") or not item.get("why"):
                problems.append(f"every entry of {field} needs a path and why")
                break
    if evidence.get("result") == "passed" and evidence.get("full") is not True and not isinstance(evidence.get("selected_tests"), list):
        problems.append("a passed run must list its selected tests")
    return problems


def format_evidence(evidence: dict[str, Any]) -> str:
    out = [
        f"Evidence {evidence['schema']}: {evidence['result']} ({evidence['reason']})",
        f"Base: {evidence['base']['ref']} (merge-base {evidence['base']['merge_base'][:12]})",
        f"Changed files ({len(evidence['changed_files'])}): {', '.join(evidence['changed_files'])}",
    ]
    if evidence["docs_only"]:
        out.append("Docs-only change: Markdown links validated" + (f"; {len(evidence['docs_problems'])} broken" if evidence["docs_problems"] else "; none broken"))
    out.append(f"Selected tests ({len(evidence['selected_tests'])}{', full suite' if evidence['full'] else ''}):")
    for item in evidence["selected_tests"]:
        out.append(f"  - {item['path']} ({'; '.join(item['why'][:3])})")
    if evidence["browser_tests"]:
        out.append(f"Browser tests ({len(evidence['browser_tests'])}): {evidence['browser_tests'][0]['why'][0]}")
        for item in evidence["browser_tests"]:
            out.append(f"  - {item['path']}")
    out.append(f"Deferred risks ({len(evidence['deferred_risks'])}):" if evidence["deferred_risks"] else "Deferred risks: none")
    out.extend(f"  - {r}" for r in evidence["deferred_risks"])
    for problem in evidence["docs_problems"]:
        out.append(f"  ! {problem}")
    return "\n".join(out)


def _apply_max_tests_cap(
    test_files: list[str],
    reasons: dict[str, list[str]],
    max_tests: int,
) -> tuple[list[str], int]:
    """Cap only low-priority tests when `max_tests > 0`; never drop changed tests or direct symbol/route matches."""
    if not max_tests or len(test_files) <= max_tests:
        return list(test_files), 0
    must_keep = [t for t in test_files if _is_high_priority_test(reasons.get(t, []))]
    must_keep_set = set(must_keep)
    others = [t for t in test_files if t not in must_keep_set]
    keep_others = max(0, max_tests - len(must_keep))
    truncated = len(others) - keep_others
    return [*must_keep, *others[:keep_others]], truncated


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="Repository root directory.")
    parser.add_argument("--base", default=None, help="Base git ref (defaults to origin/main).")
    parser.add_argument("--browser", action="store_true", help="Include tests/browser/ checks.")
    parser.add_argument("--full", action="store_true", help="Run all non-browser tests instead of only affected ones.")
    parser.add_argument(
        "--light",
        action="store_true",
        help="Run lint, types, changed or new tests, tests that call a changed symbol or route, and tests that use "
             "a changed test helper. If tracked code would have zero tests, keep the highest-ranked affected test "
             "file. The evidence names what is left. The pre-push hook uses light mode for feature branches and "
             "CI uses it for pull requests into staging.",
    )
    parser.add_argument(
        "--touched",
        action="store_true",
        help="With --light: prefer the test files the change edits or creates and users of a changed test helper. "
             "The pre-push hook uses this to leave other affected tests to CI.",
    )
    parser.add_argument(
        "--max-tests",
        type=int,
        default=DEFAULT_MAX_TESTS,
        help="Optional cap on lower-priority affected test files (0 = unlimited; default 0). "
             "Changed tests and direct symbol/route matches are never dropped; truncated runs never write pass cache.",
    )
    parser.add_argument("--batch-size", type=int, default=60, help="Max test files per pytest batch.")
    parser.add_argument(
        "--cached",
        dest="cached",
        action="store_true",
        help="Accept a matching .git/pre-pr-pass.json cache for the current clean HEAD tree SHA.",
    )
    parser.add_argument(
        "--from-hook",
        dest="from_hook",
        action="store_true",
        help="Invoked by .githooks/pre-push: enables pass cache, disables recursion skipping, and requires clean tracked files.",
    )
    parser.add_argument("--force", action="store_true", help="Ignore pass cache even with --cached/--from-hook.")
    parser.add_argument("--list", action="store_true", help="List the evidence (changed files, selected tests and why, deferred risks) and exit 0.")
    parser.add_argument("--json", action="store_true", help="With --list: print the pre-pr-evidence/1 document as JSON.")
    parser.add_argument(
        "--gate",
        choices=GATES,
        default="local",
        help="'remote' states that the caller needs a remote gate: a local pass never satisfies it, so nothing is reused.",
    )
    parser.add_argument(
        "--check-ui",
        action="store_true",
        help="Print 'true' (exit 0) if changed files affect UI/browser contracts, else 'false' (exit 1).",
    )
    args = parser.parse_args(argv)

    root = args.root.resolve()
    if args.batch_size < 1:
        parser.error("--batch-size must be >= 1")
    if args.max_tests < 0:
        parser.error("--max-tests must be >= 0")

    use_cache = bool(args.cached or args.from_hook)

    if not args.from_hook and not args.list and not args.check_ui and _is_active_recursive_invocation(root):
        print(f"[pre-pr-check] Skipping recursive invocation on active repo {root}.", flush=True)
        return 0

    if args.from_hook and not tracked_working_tree_clean(root):
        print(
            "[pre-pr-check] FAILED: tracked files have uncommitted edits; commit or stash them before pushing "
            "so verified code matches pushed HEAD.",
            file=sys.stderr,
            flush=True,
        )
        return 1

    base_ref, merge_base = resolve_base(root, args.base)
    head_sha, current_tree = head_shas(root)
    mypy_ver = pinned_mypy_version(root)

    if args.check_ui:
        discovery = discover_affected_tests(root, merge_base, ui_only=True)
        print("true" if discovery.ui_changed else "false", flush=True)
        return 0 if discovery.ui_changed else 1

    discovery = discover_affected_tests(root, merge_base)
    light = bool(args.light and not args.full)
    require_browser = bool(args.browser or (discovery.browser_tests and not light))

    # Resolve the coverage this run asks for BEFORE any cache lookup: a receipt is judged against it, never the reverse.
    reasons = {t: list(r) for t, r in discovery.reasons.items()}
    domain_gaps: list[str] = []
    if args.full:
        tests_to_run = all_unit_test_files(root)
        truncated = 0
    elif light:
        tier = TOUCHED_TIER if args.touched else LIGHT_TIER
        tests_to_run, truncated = light_tests(list(discovery.test_files), reasons, tier), 0
    else:
        domain_added, domain_gaps = bounded_domain_tests(discovery, all_unit_test_files(root))
        for t, domain_why in domain_added.items():
            reasons.setdefault(t, []).extend(domain_why)
        merged = list(dict.fromkeys([*discovery.test_files, *sorted(domain_added)]))
        tests_to_run, truncated = _apply_max_tests_cap(merged, reasons, args.max_tests)

    missing_unit_coverage = ""
    fallback = ""
    if not tests_to_run:
        code_changes = {
            p for p in discovery.functional_files
            if not p.startswith("docs/") and p != "eslint.config.mjs"
            and (p.startswith(".githooks/") or p.endswith(CODE_SUFFIXES))
        }
        tracked_changes = sorted(code_changes & collect_tracked_changed_files(root, merge_base)) if code_changes else []
        if tracked_changes:
            if light and discovery.test_files:
                fallback = discovery.test_files[0]
                tests_to_run = [fallback]
                reasons[fallback].insert(0, "highest-ranked affected test kept because light selection was empty")
            else:
                missing_unit_coverage = (
                    f"No unit test files selected for changed code ({', '.join(tracked_changes)}). "
                    "Add a test for the change or use --full to run the unit suite."
                )
    if light:
        what = "the changed and new test files" if args.touched else "the tests of the touched files"
        if fallback:
            what = "one affected test kept because the light selection was empty"
        print(f"[pre-pr-check] light run: {len(tests_to_run)} of {len(discovery.test_files)} affected test file(s), "
              f"{what}; the wide run is for main.", file=sys.stderr, flush=True)
    all_browser = all_browser_test_files(root)
    browser_targets = (all_browser if args.browser else list(discovery.browser_tests)) if require_browser else []
    requested = build_requested(
        root,
        unit_tests=tests_to_run,
        browser_tests=browser_targets,
        full=bool(args.full),
        full_browser=bool(browser_targets) and set(browser_targets) >= set(all_browser),
    )
    key = coverage_key(root, tree_sha=current_tree, base_sha=merge_base, mypy_version=mypy_ver)
    docs_problems = check_docs_links(root, discovery.changed_files) if is_docs_only(discovery.changed_files) else []
    prior_failures = prior_failed_attempts(root, key)
    risks = deferred_risks(
        discovery,
        truncated=truncated,
        domain_gaps=domain_gaps,
        prior_failures=prior_failures,
        host_is_windows=os.name == "nt",
    )
    if light:
        left = light_left_risk(list(discovery.test_files), tests_to_run)
        if left:
            risks.append(left)
    if missing_unit_coverage:
        risks.append(missing_unit_coverage)

    def evidence(result: str, reason: str, observations: dict[str, Any] | None = None) -> dict[str, Any]:
        return build_evidence(
            base_ref=base_ref, merge_base=merge_base, head_sha=head_sha, key=key, discovery=discovery,
            unit_tests=tests_to_run, browser_tests=browser_targets, reasons=reasons, requested=requested,
            explicit_browser=bool(args.browser), risks=risks, docs_problems=docs_problems,
            result=result, reason=reason, observations=observations,
        )

    def save_evidence(doc: dict[str, Any]) -> None:
        try:
            evidence_path(root).write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        except OSError:
            pass

    if args.list:
        doc = evidence("passed", "listing only: nothing was run")
        doc["result"] = "passed"
        if args.json:
            print(json.dumps(doc, indent=2), flush=True)
            return 0
        print(format_evidence(doc).replace("Evidence pre-pr-evidence/1: passed (listing only: nothing was run)", "Evidence pre-pr-evidence/1 (listing only: nothing was run)"))
        if truncated > 0:
            print(f"  ... ({truncated} lower-priority test file(s) capped by --max-tests={args.max_tests}; pass --max-tests 0 for all)")
        return 0

    if missing_unit_coverage:
        print(f"[pre-pr-check] FAILED: {missing_unit_coverage}", file=sys.stderr, flush=True)
        save_evidence(evidence("failed", missing_unit_coverage))
        return 1

    rejection = ""
    if use_cache and not args.force:
        if truncated > 0:
            ok, why = False, "run is capped by --max-tests; a capped run never reuses or earns a pass"
        else:
            ok, why = cache_is_valid(root, key=key, requested=requested, gate=args.gate)
        if ok:
            print(f"[pre-pr-check] Pass cache hit for tree {current_tree[:12]} (skipping re-run): {why}.", flush=True)
            return 0
        if why != "no receipt":
            rejection = why
            print(f"[pre-pr-check] Pass cache rejected: {why}.", flush=True)
    if args.gate == "remote":
        print("[pre-pr-check] FAILED: a local run cannot satisfy a remote gate; use the remote check for it.", file=sys.stderr, flush=True)
        save_evidence(evidence("rejected", "a local pass cannot satisfy a remote gate"))
        return 1

    if docs_problems:
        print(format_evidence(evidence("failed", "broken documentation links")), file=sys.stderr, flush=True)
        save_evidence(evidence("failed", "broken documentation links"))
        return 1

    print(
        f"[pre-pr-check] Comparing HEAD ({head_sha[:12]}) vs {base_ref} (merge-base {merge_base[:12]}): "
        f"{len(discovery.changed_files)} changed file(s), {len(tests_to_run)} affected test file(s).",
        flush=True,
    )
    print(format_evidence(evidence("passed", "selection before running")).split("\n", 1)[1], flush=True)
    if truncated > 0:
        print(
            f"[pre-pr-check] WARNING: capped {truncated} lower-priority test file(s) via --max-tests={args.max_tests}; "
            "pass cache will NOT be written.",
            file=sys.stderr,
            flush=True,
        )
    note = eslint_missing_note(root, discovery, full=args.full)
    if note:
        print(note, flush=True)

    active_token, marker_path = _register_active_run(root)
    log = RunLog()
    failed_label = ""
    try:
        static_steps = _static_check_steps(
            root,
            base_ref,
            mypy_ver,
            active_token=active_token,
            discovery=discovery,
            full=args.full,
        )
        ran_strict_telemetry = any(label == "strict telemetry (wave5b)" for label, _, _ in static_steps)
        rc = run_static_checks(
            root,
            base_ref,
            mypy_ver,
            active_token=active_token,
            discovery=discovery,
            full=args.full,
        )
        if rc != 0:
            failed_label = "static checks"
            return rc

        pytest_targets = (
            [t for t in tests_to_run if t != STRICT_TELEMETRY_TEST]
            if ran_strict_telemetry and not args.full
            else tests_to_run
        )
        rc = run_pytest_batches(root, pytest_targets, batch_size=args.batch_size, active_token=active_token, log=log)
        if rc != 0:
            failed_label = str(log.steps[-1]["label"]) if log.steps else "pytest"
            return rc

        if browser_targets:
            rc = run_browser_tests(root, browser_targets, explicit=args.browser, active_token=active_token, log=log)
            if rc != 0:
                failed_label = str(log.steps[-1]["label"]) if log.steps else "browser tests"
                return rc
    finally:
        marker_path.unlink(missing_ok=True)
        if failed_label:
            record_failure(root, key=key, label=failed_label, log=log)
            save_evidence(evidence("failed", f"{failed_label} failed", {"steps": log.steps}))

    observations = {
        "steps": log.steps,
        "skipped": log.total("skipped"),
        "warnings": log.total("warnings"),
    }
    if log.total("warnings"):
        risks.append(f"{log.total('warnings')} pytest warning(s) were raised: a pass does not explain them; read them above")
    # A required browser test that was skipped proved nothing: record no browser coverage for it.
    browser_skipped = sum(int(s.get("skipped", 0)) for s in log.steps if str(s.get("label", "")).startswith("browser tests"))
    if browser_skipped:
        requested.browser = {}
        requested.full_browser = False
        risks.append(f"{browser_skipped} required browser test(s) were skipped: no browser coverage is recorded")

    if truncated > 0:
        print("[pre-pr-check] ALL RUN CHECKS PASSED (truncated via --max-tests; pass cache not written).", flush=True)
    elif working_tree_clean(root):
        cache_file = write_pass_cache(
            root,
            key=key,
            head_sha=head_sha,
            covered=requested,
            observations=observations,
            prior_failed_attempts=prior_failures,
        )
        failure_record_path(root).unlink(missing_ok=True)
        print(f"[pre-pr-check] ALL CHECKS PASSED. Recorded pass cache at {cache_file} for tree {current_tree[:12]}.", flush=True)
    else:
        print("[pre-pr-check] ALL CHECKS PASSED (working tree has uncommitted changes; pass cache not written).", flush=True)
    for risk in risks:
        print(f"[pre-pr-check] DEFERRED RISK: {risk}", flush=True)
    save_evidence(evidence("passed", f"fresh run after rejecting a receipt: {rejection}" if rejection else "fresh run passed", observations))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
