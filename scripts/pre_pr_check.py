"""Pre-PR verification gate: static checks, cross-cutting test discovery, and tree-SHA pass cache.

Compares HEAD (and any dirty working-tree edits) against origin/main (via git merge-base),
runs all static gates (ruff, pinned mypy + win32 mypy, JS syntax, encoding, test quality,
strict telemetry), discovers every test affected by changed modules/symbols/routes/paths,
runs them with pytest, and records `.git/pre-pr-pass.json` keyed by HEAD tree SHA on pass.
"""
from __future__ import annotations

import argparse
import ast
import dataclasses
import datetime
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PINNED_MYPY = "2.5.0"
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
SKIP_TEST_DIRS = frozenset({"browser", "fixtures", "__pycache__"})
UI_TRIGGER_FILES = frozenset({"board/web.py", "board/pagefiles.py", "board/payload.py"})
GENERIC_FILENAMES = frozenset({
    "__init__.py",
    "conftest.py",
    "README.md",
    "index.html",
    "package.json",
    "pyproject.toml",
})
GENERIC_SYMBOLS = frozenset({
    "main",
    "init",
    "setup",
    "teardown",
    "setUp",
    "tearDown",
    "setUpClass",
    "tearDownClass",
    "run",
    "start",
    "stop",
    "open",
    "close",
    "load",
    "save",
    "read",
    "write",
    "send",
    "post",
    "get",
    "put",
    "delete",
    "update",
    "check",
    "parse",
    "format",
    "render",
    "build",
    "create",
    "remove",
    "clean",
    "cleanup",
    "reset",
    "clear",
    "handle",
    "helper",
    "wrapper",
    "inner",
    "outer",
    "value",
    "values",
    "items",
    "state",
    "status",
    "error",
    "errors",
    "result",
    "results",
    "config",
    "store",
    "thread",
    "threads",
    "message",
    "messages",
    "client",
    "server",
    "request",
    "response",
    "handler",
    "do_GET",
    "do_POST",
    "do_HEAD",
    "do_OPTIONS",
})
ROUTE_RE = re.compile(r"/(?:api|webhooks)/[A-Za-z0-9_./-]+")
HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$")
DEF_RE = re.compile(r"^\s*(?:async\s+)?(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)")
CONST_RE = re.compile(r"^([A-Z][A-Z0-9_]{5,})\s*(?::[^=]+)?=\s*")
MYPY_PIN_RE = re.compile(r"\bmypy==([0-9][0-9A-Za-z._-]*)")
DEFAULT_MAX_TESTS = 60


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
    """Return (base_ref_for_tools, merge_base_sha) comparing HEAD against origin/main (or fallback)."""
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


CACHE_DIR_PARTS = frozenset({".mypy_cache", ".ruff_cache", ".pytest_cache", "__pycache__"})


def _is_cache_path(rel_path: str) -> bool:
    return any(part in CACHE_DIR_PARTS for part in Path(rel_path).parts)


def working_tree_clean(root: Path) -> bool:
    out = _run_git(root, "status", "--porcelain", "--untracked-files=normal").stdout
    for line in out.splitlines():
        if not line.strip():
            continue
        rel = line[3:].strip().strip('"').replace("\\", "/")
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1]
        if not _is_cache_path(rel):
            return False
    return True


def pass_cache_path(root: Path) -> Path:
    return git_dir_path(root) / "pre-pr-pass.json"


def read_pass_cache(root: Path) -> dict[str, Any] | None:
    path = pass_cache_path(root)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_pass_cache(
    root: Path,
    *,
    tree_sha: str,
    head_sha: str,
    base_sha: str,
    mypy_version: str,
    tests: list[str],
    browser: bool,
) -> Path:
    path = pass_cache_path(root)
    payload = {
        "tree_sha": tree_sha,
        "head_sha": head_sha,
        "base_sha": base_sha,
        "mypy_version": mypy_version,
        "tests": tests,
        "browser": browser,
        "passed_at": datetime.datetime.now(datetime.UTC).isoformat(),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def cache_is_valid(
    root: Path,
    *,
    tree_sha: str,
    base_sha: str,
    mypy_version: str,
    require_browser: bool = False,
) -> bool:
    if not working_tree_clean(root):
        return False
    cached = read_pass_cache(root)
    if not cached:
        return False
    if cached.get("tree_sha") != tree_sha:
        return False
    if cached.get("base_sha") != base_sha:
        return False
    if cached.get("mypy_version") != mypy_version:
        return False
    return not (require_browser and not cached.get("browser"))


def collect_changed_files(root: Path, merge_base: str) -> list[str]:
    paths: set[str] = set()
    committed = _run_git(
        root, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z", merge_base, "HEAD", check=False
    )
    if committed.returncode == 0:
        paths.update(p for p in committed.stdout.split("\0") if p)
    dirty = _run_git(
        root, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z", "HEAD", check=False
    )
    if dirty.returncode == 0:
        paths.update(p for p in dirty.stdout.split("\0") if p)
    untracked = _run_git(root, "ls-files", "--others", "--exclude-standard", "-z", check=False)
    if untracked.returncode == 0:
        paths.update(p for p in untracked.stdout.split("\0") if p and not _is_cache_path(p))
    return sorted(p.replace("\\", "/") for p in paths)


def collect_diff_text(root: Path, merge_base: str) -> str:
    parts: list[str] = []
    committed = _run_git(
        root, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "-U5", merge_base, "HEAD", check=False
    )
    if committed.returncode == 0 and committed.stdout:
        parts.append(committed.stdout)
    dirty = _run_git(
        root, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "-U5", "HEAD", check=False
    )
    if dirty.returncode == 0 and dirty.stdout:
        parts.append(dirty.stdout)
    return "\n".join(parts)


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
    return ".".join(parts)


def _is_app_source(rel_path: str) -> bool:
    """True for runtime application source files whose diff hunks should yield route/symbol signals."""
    if rel_path.startswith(("tests/", "scripts/", "docs/", ".github/", ".githooks/", "prompts/", "board-skills/")):
        return False
    return rel_path.endswith(".py") or rel_path.startswith("static/")


def _clean_route(raw: str) -> str:
    return raw.rstrip(".,;:)'\"`]}?")


def _is_distinctive_symbol(name: str) -> bool:
    if len(name) < 6 or name.startswith("_") or name in GENERIC_SYMBOLS:
        return False
    # Require compound snake_case / UPPER_SNAKE or CamelCase to avoid matching common English words.
    has_sep = "_" in name
    is_camel = any(c.isupper() for c in name) and any(c.islower() for c in name)
    return has_sep or is_camel


def _enclosing_context(root: Path, rel_path: str, line_no: int) -> tuple[set[str], set[str]]:
    """Walk upward from a changed line to capture enclosing def/class symbols and HTTP routes."""
    symbols: set[str] = set()
    routes: set[str] = set()
    file_path = root / rel_path
    if not file_path.is_file():
        return symbols, routes
    try:
        lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return symbols, routes
    if not lines or line_no < 1:
        return symbols, routes
    idx = min(line_no - 1, len(lines) - 1)
    base_indent: int | None = None
    for scan in range(idx, min(len(lines), idx + 8)):
        stripped = lines[scan].lstrip()
        if stripped and not stripped.startswith("#"):
            base_indent = len(lines[scan]) - len(stripped)
            break
    if base_indent is None:
        base_indent = len(lines[idx]) - len(lines[idx].lstrip())
    min_indent = base_indent
    stop = max(0, idx - 120)
    for pos in range(idx, stop - 1, -1):
        line = lines[pos]
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(stripped)
        if indent <= min_indent:
            for route in ROUTE_RE.findall(line):
                cleaned = _clean_route(route)
                if cleaned:
                    routes.add(cleaned)
            m = DEF_RE.match(line)
            if m and _is_distinctive_symbol(m.group(1)):
                symbols.add(m.group(1))
            if indent < min_indent:
                min_indent = indent
                if indent == 0:
                    break
    return symbols, routes


def extract_diff_signals(root: Path, diff: str) -> tuple[set[str], set[str]]:
    """Extract (routes, symbols) from unified diff hunks in runtime application source files."""
    routes: set[str] = set()
    symbols: set[str] = set()
    current_file = ""
    scan_file = False
    cur_new_line = 0
    inspected_lines: set[tuple[str, int]] = set()
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            current_file = parts[3][2:] if len(parts) >= 4 and parts[3].startswith("b/") else ""
            scan_file = _is_app_source(current_file)
            cur_new_line = 0
            continue
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            scan_file = _is_app_source(current_file)
            continue
        if not scan_file or not current_file:
            continue
        hunk = HUNK_HEADER_RE.match(line)
        if hunk:
            cur_new_line = int(hunk.group(1))
            header_ctx = hunk.group(2).strip()
            m_hdr = DEF_RE.match(header_ctx)
            if m_hdr and _is_distinctive_symbol(m_hdr.group(1)):
                symbols.add(m_hdr.group(1))
            for route in ROUTE_RE.findall(header_ctx):
                cleaned = _clean_route(route)
                if cleaned:
                    routes.add(cleaned)
            continue
        if line.startswith(("+++ ", "--- ")):
            continue
        if line.startswith(" ") or line == "":
            if cur_new_line:
                cur_new_line += 1
            continue
        if not line.startswith(("+", "-")):
            continue
        if current_file.endswith(".py") and cur_new_line > 0:
            key = (current_file, cur_new_line)
            if key not in inspected_lines:
                inspected_lines.add(key)
                enc_syms, enc_routes = _enclosing_context(root, current_file, cur_new_line)
                symbols.update(enc_syms)
                routes.update(enc_routes)
        body = line[1:]
        if line.startswith("+") and cur_new_line:
            cur_new_line += 1
        if body.lstrip().startswith("#"):
            continue
        for route in ROUTE_RE.findall(body):
            cleaned = _clean_route(route)
            if cleaned:
                routes.add(cleaned)
        m_def = DEF_RE.match(body)
        if m_def and _is_distinctive_symbol(m_def.group(1)):
            symbols.add(m_def.group(1))
        m_const = CONST_RE.match(body)
        if m_const and _is_distinctive_symbol(m_const.group(1)):
            symbols.add(m_const.group(1))
    return routes, symbols


def _imported_modules_in_ast(text: str) -> set[str]:
    imported: set[str] = set()
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return imported
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod:
                imported.add(mod)
            for alias in node.names:
                if alias.name == "*":
                    continue
                imported.add(f"{mod}.{alias.name}" if mod else alias.name)
    return imported


def _reason_priority(reasons: list[str]) -> int:
    best = 4
    for r in reasons:
        if r == "changed test file":
            return 0
        if r.startswith(("imports ", "route ")):
            best = min(best, 1)
        elif r.startswith(("path ", "file ", "references ")):
            best = min(best, 2)
        elif r.startswith("symbol "):
            best = min(best, 3)
    return best


def discover_affected_tests(
    root: Path,
    merge_base: str,
    *,
    changed: list[str] | None = None,
    diff: str | None = None,
) -> DiscoveryResult:
    changed_list = sorted(set(changed if changed is not None else collect_changed_files(root, merge_base)))
    diff_str = diff if diff is not None else collect_diff_text(root, merge_base)

    unit_candidates = all_unit_test_files(root)
    unit_candidate_set = set(unit_candidates)
    browser_candidates = set(all_browser_test_files(root))

    selected: set[str] = set()
    reasons: dict[str, list[str]] = {}
    browser_selected: set[str] = set()

    def add_reason(test_path: str, reason: str) -> None:
        selected.add(test_path)
        bucket = reasons.setdefault(test_path, [])
        if reason not in bucket:
            bucket.append(reason)

    # 1. Directly changed test files.
    for path in changed_list:
        if path in unit_candidate_set:
            add_reason(path, "changed test file")
        elif path in browser_candidates:
            browser_selected.add(path)

    ui_changed = any(
        p.startswith(("static/", "tests/browser/")) or p in UI_TRIGGER_FILES
        for p in changed_list
    )
    if ui_changed:
        browser_selected.update(browser_candidates)

    # 2. Changed production modules, paths, and distinctive filenames.
    target_modules: set[str] = set()
    target_paths: set[str] = set()
    target_filenames: set[str] = set()

    for path in changed_list:
        if path.startswith("tests/"):
            continue
        target_paths.add(path)
        fname = Path(path).name
        if fname not in GENERIC_FILENAMES:
            target_filenames.add(fname)
        mod = module_name_for_path(path)
        if mod:
            target_modules.add(mod)

    # 3. Signals from the diff (routes and distinctive symbols from runtime source files).
    routes, symbols = extract_diff_signals(root, diff_str)

    mod_patterns = {
        mod: re.compile(rf"(?<![A-Za-z0-9_.]){re.escape(mod)}(?![A-Za-z0-9_])")
        for mod in sorted(target_modules)
    }
    route_patterns = {
        route: re.compile(rf"{re.escape(route)}(?![A-Za-z0-9_-])")
        for route in sorted(routes)
    }
    symbol_patterns = {
        sym: re.compile(rf"\b{re.escape(sym)}\b")
        for sym in sorted(symbols)
    }
    filename_patterns = {
        fname: re.compile(rf"(?<![A-Za-z0-9_.-]){re.escape(fname)}(?![A-Za-z0-9_.-])")
        for fname in sorted(target_filenames)
    }

    for test_rel in unit_candidates:
        test_file = root / test_rel
        try:
            text = test_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        if target_modules:
            imported = _imported_modules_in_ast(text)
            for mod in sorted(imported & target_modules):
                add_reason(test_rel, f"imports {mod}")
            for mod, pat in mod_patterns.items():
                if mod not in imported and pat.search(text):
                    add_reason(test_rel, f"references {mod}")

        for route, pat in route_patterns.items():
            if pat.search(text):
                add_reason(test_rel, f"route {route}")

        for rel_path in sorted(target_paths):
            if rel_path in text:
                add_reason(test_rel, f"path {rel_path}")

        for fname, pat in filename_patterns.items():
            if pat.search(text):
                add_reason(test_rel, f"file {fname}")

        for sym, pat in symbol_patterns.items():
            if pat.search(text):
                add_reason(test_rel, f"symbol {sym}")

    ordered = sorted(selected, key=lambda p: (_reason_priority(reasons.get(p, [])), p))
    return DiscoveryResult(
        changed_files=changed_list,
        test_files=ordered,
        browser_tests=sorted(browser_selected),
        ui_changed=ui_changed,
        reasons=reasons,
        modules=sorted(target_modules),
        routes=sorted(routes),
        symbols=sorted(symbols),
    )


def _python_has_modules(*modules: str) -> bool:
    return all(importlib.util.find_spec(m) is not None for m in modules)


def _pytest_command(include_playwright: bool = False, parallel: bool = False) -> tuple[list[str], bool]:
    """Return (pytest_argv_prefix, xdist_available)."""
    needed = ("pytest", "pydantic", "playwright") if include_playwright else ("pytest", "pydantic")
    if _python_has_modules(*needed):
        has_xdist = parallel and _python_has_modules("xdist")
        return [sys.executable, "-m", "pytest"], has_xdist
    if shutil.which("uv"):
        cmd = ["uv", "run", "--no-project", "--with", "pydantic", "--with", "tzdata", "--with", "pytest", "--with", "pyyaml"]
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
    if not _python_has_modules("playwright"):
        return False
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import pathlib; from playwright.sync_api import sync_playwright; "
                "p = sync_playwright().start(); "
                "ok = pathlib.Path(p.chromium.executable_path).is_file(); "
                "p.stop(); raise SystemExit(0 if ok else 1)"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return probe.returncode == 0


def _ruff_command() -> list[str]:
    if shutil.which("ruff"):
        return ["ruff", "check", "."]
    if shutil.which("uvx"):
        return ["uvx", "ruff", "check", "."]
    raise RuntimeError("ruff is not available (neither on PATH nor via uvx)")


def _mypy_commands(root: Path, version: str) -> list[tuple[str, list[str]]]:
    extra = [] if (root / "pyproject.toml").is_file() else ["."]
    if shutil.which("uvx"):
        base = ["uvx", "--with", "pydantic", f"mypy=={version}"]
        return [
            (f"mypy=={version}", [*base, *extra]),
            (f"mypy=={version} --platform win32", [*base, "--platform", "win32", *extra]),
        ]
    if shutil.which("mypy"):
        return [
            ("mypy", ["mypy", *extra]),
            ("mypy --platform win32", ["mypy", "--platform", "win32", *extra]),
        ]
    raise RuntimeError("mypy is not available (neither via uvx nor on PATH)")


def _child_env(root: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    if extra:
        env.update(extra)
    active = [p for p in env.get("BOARD_PRE_PR_ROOT", "").split(os.pathsep) if p]
    resolved = str(root.resolve())
    if resolved not in active:
        active.append(resolved)
    env["BOARD_PRE_PR_ROOT"] = os.pathsep.join(active)
    return env


def _run_step(label: str, cmd: list[str], cwd: Path, env: dict[str, str] | None = None) -> int:
    print(f"[pre-pr-check] ==> {label}: {' '.join(cmd)}", flush=True)
    proc = subprocess.run(cmd, cwd=cwd, env=env, check=False)
    if proc.returncode != 0:
        print(f"[pre-pr-check] FAILED ({proc.returncode}): {label}", file=sys.stderr, flush=True)
    return proc.returncode


def run_static_checks(root: Path, base_ref: str, mypy_version: str) -> int:
    base_env = _child_env(root)
    steps: list[tuple[str, list[str], dict[str, str]]] = []
    steps.append(("ruff", _ruff_command(), base_env))
    for label, cmd in _mypy_commands(root, mypy_version):
        steps.append((label, cmd, base_env))
    if (root / "static" / "board.js").is_file():
        steps.append(("node --check static/board.js", ["node", "--check", "static/board.js"], base_env))
    if (root / "scripts" / "check_encoding.py").is_file():
        steps.append(("check_encoding.py", [sys.executable, "-I", "scripts/check_encoding.py"], base_env))
    if (root / "scripts" / "check_test_quality.py").is_file():
        steps.append(
            ("check_test_quality.py", [sys.executable, "-I", "scripts/check_test_quality.py", base_ref, "HEAD"], base_env)
        )
    if (root / "tests" / "test_signals_telemetry_review_wave5b.py").is_file():
        steps.append(
            (
                "strict telemetry (wave5b)",
                [sys.executable, "-I", "tests/test_signals_telemetry_review_wave5b.py"],
                _child_env(root, {"BOARD_POLICY": "strict"}),
            )
        )
    for label, cmd, env in steps:
        rc = _run_step(label, cmd, root, env=env)
        if rc != 0:
            return rc
    return 0


def run_pytest_batches(root: Path, test_files: list[str], batch_size: int = 60) -> int:
    if not test_files:
        print("[pre-pr-check] No affected pytest files discovered.", flush=True)
        return 0
    want_parallel = len(test_files) >= 2
    base_cmd, has_xdist = _pytest_command(include_playwright=False, parallel=want_parallel)
    env = _child_env(root)
    total_batches = (len(test_files) + batch_size - 1) // batch_size
    for idx in range(total_batches):
        batch = test_files[idx * batch_size : (idx + 1) * batch_size]
        label = f"pytest batch {idx + 1}/{total_batches} ({len(batch)} files)"
        extra = ["-n", "auto", "--dist", "loadfile", "--no-loadscope-reorder"] if (has_xdist and len(batch) >= 2) else []
        cmd = [*base_cmd, *batch, *extra, "-q", "-p", "no:cacheprovider"]
        rc = _run_step(label, cmd, root, env=env)
        if rc != 0:
            return rc
    return 0


def run_browser_tests(root: Path, browser_files: list[str], explicit: bool) -> int:
    if not browser_files:
        return 0
    if not playwright_chromium_available():
        if explicit:
            print("[pre-pr-check] FAILED: --browser requested but Playwright Chromium is not available.", file=sys.stderr)
            return 1
        print("[pre-pr-check] Skipping tests/browser (Playwright Chromium not installed locally).", flush=True)
        return 0
    base_cmd, _ = _pytest_command(include_playwright=True, parallel=False)
    cmd = [*base_cmd, *browser_files, "-q", "-p", "no:cacheprovider"]
    return _run_step(f"browser tests ({len(browser_files)} files)", cmd, root, env=_child_env(root))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="Repository root directory.")
    parser.add_argument("--base", default=None, help="Base git ref (defaults to origin/main).")
    parser.add_argument("--browser", action="store_true", help="Include tests/browser/ checks.")
    parser.add_argument("--full", action="store_true", help="Run all non-browser tests instead of only affected ones.")
    parser.add_argument("--max-tests", type=int, default=DEFAULT_MAX_TESTS,
                        help="Cap affected test files (all changed test files are always included; 0 = unlimited).")
    parser.add_argument("--batch-size", type=int, default=60, help="Max test files per pytest batch.")
    parser.add_argument("--cached", "--from-hook", dest="cached", action="store_true",
                        help="Accept a matching .git/pre-pr-pass.json cache for the current clean HEAD tree SHA.")
    parser.add_argument("--force", action="store_true", help="Ignore pass cache even with --cached.")
    parser.add_argument("--list", action="store_true", help="List discovered affected tests and exit 0.")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    if args.batch_size < 1:
        parser.error("--batch-size must be >= 1")
    if args.max_tests < 0:
        parser.error("--max-tests must be >= 0")

    active_roots = [p for p in os.environ.get("BOARD_PRE_PR_ROOT", "").split(os.pathsep) if p]
    if str(root) in active_roots and not args.list:
        print(f"[pre-pr-check] Skipping recursive invocation on active repo {root}.", flush=True)
        return 0

    base_ref, merge_base = resolve_base(root, args.base)
    head_sha, current_tree = head_shas(root)
    mypy_ver = pinned_mypy_version(root)

    if (
        args.cached
        and not args.force
        and not args.list
        and cache_is_valid(root, tree_sha=current_tree, base_sha=merge_base, mypy_version=mypy_ver, require_browser=args.browser)
    ):
        print(f"[pre-pr-check] Pass cache hit for tree {current_tree[:12]} (skipping re-run).", flush=True)
        return 0

    discovery = discover_affected_tests(root, merge_base)
    if args.full:
        tests_to_run = all_unit_test_files(root)
        truncated = 0
    else:
        tests_to_run = list(discovery.test_files)
        truncated = 0
        if args.max_tests and len(tests_to_run) > args.max_tests:
            changed_direct = [t for t in tests_to_run if "changed test file" in discovery.reasons.get(t, [])]
            others = [t for t in tests_to_run if t not in set(changed_direct)]
            keep_others = max(0, args.max_tests - len(changed_direct))
            truncated = len(others) - keep_others
            tests_to_run = [*changed_direct, *others[:keep_others]]

    if args.list:
        print(f"Base: {base_ref} (merge-base {merge_base[:12]})")
        print(f"Changed files ({len(discovery.changed_files)}): {', '.join(discovery.changed_files)}")
        print(f"Discovered tests ({len(tests_to_run)}):")
        for tf in tests_to_run:
            why = "; ".join(discovery.reasons.get(tf, ["full suite"])[:4])
            print(f"  - {tf} ({why})")
        if truncated > 0:
            print(f"  ... ({truncated} lower-priority test file(s) capped by --max-tests={args.max_tests}; pass --full for all)")
        if discovery.browser_tests:
            print(f"Browser tests ({len(discovery.browser_tests)}): {', '.join(discovery.browser_tests)}")
        return 0

    print(
        f"[pre-pr-check] Comparing HEAD ({head_sha[:12]}) vs {base_ref} (merge-base {merge_base[:12]}): "
        f"{len(discovery.changed_files)} changed file(s), {len(tests_to_run)} affected test file(s).",
        flush=True,
    )
    for tf in tests_to_run:
        why = "; ".join(discovery.reasons.get(tf, ["full suite"])[:3])
        print(f"[pre-pr-check]   * {tf} ({why})", flush=True)
    if truncated > 0:
        print(f"[pre-pr-check]   (capped {truncated} lower-priority file(s) via --max-tests={args.max_tests})", flush=True)

    rc = run_static_checks(root, base_ref, mypy_ver)
    if rc != 0:
        return rc

    rc = run_pytest_batches(root, tests_to_run, batch_size=args.batch_size)
    if rc != 0:
        return rc

    should_run_browser = args.browser or (discovery.ui_changed and bool(discovery.browser_tests))
    ran_browser = False
    if should_run_browser:
        browser_targets = discovery.browser_tests or all_browser_test_files(root)
        rc = run_browser_tests(root, browser_targets, explicit=args.browser)
        if rc != 0:
            return rc
        ran_browser = playwright_chromium_available()

    if working_tree_clean(root):
        cache_file = write_pass_cache(
            root,
            tree_sha=current_tree,
            head_sha=head_sha,
            base_sha=merge_base,
            mypy_version=mypy_ver,
            tests=tests_to_run,
            browser=ran_browser,
        )
        print(f"[pre-pr-check] ALL CHECKS PASSED. Recorded pass cache at {cache_file} for tree {current_tree[:12]}.", flush=True)
    else:
        print("[pre-pr-check] ALL CHECKS PASSED (working tree has uncommitted changes; pass cache not written).", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
