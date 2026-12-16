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
STRICT_TELEMETRY_TEST = "tests/test_signals_telemetry_review_wave5b.py"
STRICT_TELEMETRY_TRIGGER_FILES = frozenset({
    "AGENTS.md",
    "CLAUDE.md",
    "board/policy.py",
    "board/agents.py",
    "policy_hook.py",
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
CAMEL_RE = re.compile(r"[a-z][A-Z]")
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
    functional_files: list[str] = dataclasses.field(default_factory=list)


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
    net = _run_git(
        root, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z", merge_base, check=False
    )
    if net.returncode == 0:
        paths.update(p for p in net.stdout.split("\0") if p and not _is_cache_path(p))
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
    # Require compound snake_case / UPPER_SNAKE or true CamelCase (internal uppercase), not Capitalized words.
    has_sep = "_" in name
    is_camel = bool(CAMEL_RE.search(name))
    return has_sep or is_camel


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

    # Any change to imports, constants, module-level statements, or classes affects the whole module.
    if old_other != new_other:
        return "module", set()
    # Deleting or renaming an existing top-level function can break any importer.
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

    # Compute intra-file reference closure to see if module-level code or classes depend on changed_defs.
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
            # Possible regex literal: consume verbatim until unescaped closing '/'.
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
        # Only strip comments outside embedded blocks by splitting around them conservatively.
        parts = re.split(r"(<(?:script|style|pre|textarea)\b[^>]*>.*?</(?:script|style|pre|textarea)>)", src, flags=re.IGNORECASE | re.DOTALL)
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
        for body in changed_lines:
            s = body.strip()
            if not s or s.startswith("#"):
                continue
            return False
        return True
    if rel_path.endswith((".js", ".mjs", ".ts")):
        for body in changed_lines:
            s = body.strip()
            if not s or s.startswith("//") or (s.startswith("/*") and s.endswith("*/")):
                continue
            return False
        return True
    if rel_path.endswith(".css"):
        for body in changed_lines:
            s = body.strip()
            if not s or (s.startswith("/*") and s.endswith("*/")):
                continue
            return False
        return True
    if rel_path.endswith((".html", ".htm")):
        for body in changed_lines:
            s = body.strip()
            if not s or (s.startswith("<!--") and s.endswith("-->")):
                continue
            return False
        return True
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


def _routes_in_ast_node(node: ast.AST) -> set[str]:
    found: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            for route in ROUTE_RE.findall(sub.value):
                cleaned = _clean_route(route)
                if cleaned:
                    found.add(cleaned)
    return found


def _node_contains_line(node: ast.AST, line_no: int) -> bool:
    start = getattr(node, "lineno", None)
    end = getattr(node, "end_lineno", None)
    return isinstance(start, int) and isinstance(end, int) and start <= line_no <= end


def _stmt_list_contains_line(stmts: list[ast.stmt], line_no: int) -> bool:
    return any(_node_contains_line(s, line_no) for s in stmts)


def _enclosing_context(
    root: Path,
    rel_path: str,
    line_no: int,
    *,
    ast_cache: dict[str, ast.Module | None] | None = None,
) -> tuple[set[str], set[str], bool]:
    """Use Python AST containment to find true enclosing def/class symbols and active if-branch HTTP routes."""
    symbols: set[str] = set()
    routes: set[str] = set()
    if line_no < 1:
        return symbols, routes, False

    if ast_cache is not None and rel_path in ast_cache:
        tree = ast_cache[rel_path]
    else:
        file_path = root / rel_path
        tree = None
        if file_path.is_file():
            try:
                tree = ast.parse(file_path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, SyntaxError):
                tree = None
        if ast_cache is not None:
            ast_cache[rel_path] = tree

    if tree is None:
        return symbols, routes, False

    found_enclosing = False

    def visit(stmts: list[ast.stmt]) -> None:
        nonlocal found_enclosing
        for stmt in stmts:
            if not _node_contains_line(stmt, line_no):
                continue
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                found_enclosing = True
                if _is_distinctive_symbol(stmt.name):
                    symbols.add(stmt.name)
                visit(stmt.body)
                return
            if isinstance(stmt, ast.If):
                # Only extract routes from stmt.test when line_no is in stmt.test or stmt.body (never sibling elif/orelse).
                if _node_contains_line(stmt.test, line_no) or _stmt_list_contains_line(stmt.body, line_no):
                    routes.update(_routes_in_ast_node(stmt.test))
                    visit(stmt.body)
                else:
                    visit(stmt.orelse)
                return
            for attr in ("body", "orelse", "finalbody"):
                child = getattr(stmt, attr, None)
                if isinstance(child, list) and _stmt_list_contains_line(child, line_no):
                    visit(child)
                    return
            if isinstance(stmt, ast.Try):
                for handler in stmt.handlers:
                    if _node_contains_line(handler, line_no):
                        visit(handler.body)
                        return

    visit(tree.body)
    return symbols, routes, found_enclosing


def extract_diff_signals(
    root: Path,
    diff: str,
    *,
    skip_files: set[str] | None = None,
) -> tuple[set[str], set[str]]:
    """Extract (routes, symbols) from unified diff hunks in runtime application source files."""
    routes: set[str] = set()
    symbols: set[str] = set()
    current_file = ""
    scan_file = False
    cur_new_line = 0
    inspected_lines: set[tuple[str, int]] = set()
    ast_cache: dict[str, ast.Module | None] = {}

    hunk_header_ctx = ""
    hunk_has_indented_code = False
    hunk_found_ast_enclosing = False

    def flush_hunk_header() -> None:
        if not hunk_header_ctx or not hunk_has_indented_code or hunk_found_ast_enclosing:
            return
        m_hdr = DEF_RE.match(hunk_header_ctx)
        if m_hdr and _is_distinctive_symbol(m_hdr.group(1)):
            symbols.add(m_hdr.group(1))
        for route in ROUTE_RE.findall(hunk_header_ctx):
            cleaned = _clean_route(route)
            if cleaned:
                routes.add(cleaned)

    for line in diff.splitlines():
        if line.startswith("diff --git "):
            flush_hunk_header()
            hunk_header_ctx = ""
            hunk_has_indented_code = False
            hunk_found_ast_enclosing = False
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
            flush_hunk_header()
            cur_new_line = int(hunk.group(1))
            hunk_header_ctx = hunk.group(2).strip()
            hunk_has_indented_code = False
            hunk_found_ast_enclosing = False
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
        if len(body) > len(stripped):
            hunk_has_indented_code = True
        if current_file.endswith(".py") and line_no > 0:
            key = (current_file, line_no)
            if key not in inspected_lines:
                inspected_lines.add(key)
                enc_syms, enc_routes, found_enc = _enclosing_context(root, current_file, line_no, ast_cache=ast_cache)
                if found_enc:
                    hunk_found_ast_enclosing = True
                symbols.update(enc_syms)
                routes.update(enc_routes)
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

    flush_hunk_header()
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


def _resolve_import_targets(rel_path: str, tree: ast.Module) -> tuple[set[str], set[str]]:
    """Return (resolved_module_names, referenced_identifiers) for a production Python file."""
    parts = list(Path(rel_path).parts)
    if parts and parts[-1] == "__init__.py":
        pkg_parts = parts[:-1]
    else:
        pkg_parts = parts[:-1]

    imported: set[str] = set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                up = node.level - 1
                base_parts = pkg_parts[: len(pkg_parts) - up] if up <= len(pkg_parts) else []
                mod_parts = [*base_parts, *node.module.split(".")] if node.module else base_parts
                base_mod = ".".join(p for p in mod_parts if p)
            else:
                base_mod = node.module or ""
            if base_mod:
                imported.add(base_mod)
            for alias in node.names:
                if alias.name == "*":
                    continue
                imported.add(f"{base_mod}.{alias.name}" if base_mod else alias.name)
                names.add(alias.name)
        elif isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
    return imported, names


def _build_prod_caller_index(root: Path) -> dict[str, tuple[set[str], set[str]]]:
    """Index production Python modules: rel_path -> (resolved_imports, referenced_names)."""
    candidates: list[Path] = []
    for folder in ("board", "scripts", "tools"):
        d = root / folder
        if d.is_dir():
            candidates.extend(p for p in d.rglob("*.py") if "__pycache__" not in p.parts)
    candidates.extend(p for p in root.glob("*.py") if p.is_file())

    index: dict[str, tuple[set[str], set[str]]] = {}
    for path in sorted(set(candidates)):
        rel = path.relative_to(root).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError):
            continue
        index[rel] = _resolve_import_targets(rel, tree)
    return index


def _find_prod_callers(
    prod_index: dict[str, tuple[set[str], set[str]]],
    target_rel: str,
    target_mod: str,
    symbols: set[str],
) -> set[str]:
    """Return rel_paths of production Python files that import target_mod and reference any symbol in symbols."""
    callers: set[str] = set()
    mod_prefix = f"{target_mod}."
    for rel, (imports, names) in prod_index.items():
        if rel == target_rel:
            continue
        if not (symbols & names):
            continue
        if target_mod in imports or any(imp.startswith(mod_prefix) for imp in imports):
            callers.add(rel)
    return callers


def _ambiguous_repo_filenames(root: Path) -> set[str]:
    """Return basenames that appear in more than one tracked/present file in the repository."""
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
    synthetic_diff = diff is not None
    changed_list = sorted(set(changed if changed is not None else collect_changed_files(root, merge_base)))
    diff_str = diff if diff is not None else collect_diff_text(root, merge_base)
    diff_lines_by_file = _split_diff_by_file(diff_str) if synthetic_diff else {}

    unit_candidates = all_unit_test_files(root)
    unit_candidate_set = set(unit_candidates)
    browser_candidates = set(all_browser_test_files(root))

    # Classify each changed file to filter out comment-only / docstring-only / whitespace-only edits
    # and identify isolated top-level helper edits in Python modules.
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

    selected: set[str] = set()
    reasons: dict[str, list[str]] = {}
    browser_selected: set[str] = set()

    def add_reason(test_path: str, reason: str) -> None:
        selected.add(test_path)
        bucket = reasons.setdefault(test_path, [])
        if reason not in bucket:
            bucket.append(reason)

    # 1. Directly changed test files (skip comment-only edits in tests).
    browser_shared_changed = False
    for path in functional_files:
        if path in unit_candidate_set:
            add_reason(path, "changed test file")
        elif path in browser_candidates:
            browser_selected.add(path)
        elif path.startswith("tests/browser/"):
            browser_shared_changed = True

    # Pre-read unit test texts only when functional non-test files changed; parse AST imports only for Python modules.
    has_non_test_functional = any(not p.startswith("tests/") for p in functional_files)
    has_prod_py_functional = any(p.endswith(".py") and not p.startswith("tests/") for p in functional_files)
    test_texts: dict[str, str] = {}
    test_imports: dict[str, set[str]] = {}
    importer_counts: dict[str, int] = {}
    if has_non_test_functional:
        for test_rel in unit_candidates:
            try:
                text = (root / test_rel).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            test_texts[test_rel] = text
            if has_prod_py_functional:
                imps = _imported_modules_in_ast(text)
                test_imports[test_rel] = imps
                for imp in imps:
                    importer_counts[imp] = importer_counts.get(imp, 0) + 1

    ambiguous_names = _ambiguous_repo_filenames(root)
    prod_index: dict[str, tuple[set[str], set[str]]] | None = None

    # 2. Changed production modules, paths, filenames, and isolated helper closures.
    target_modules: set[str] = set()
    target_paths: set[str] = set()
    anchored_paths: set[str] = set()
    path_join_patterns: dict[str, re.Pattern[str]] = {}
    target_filenames: set[str] = set()
    isolated_public_symbols: set[str] = set()
    isolated_scoped_symbols: dict[str, set[str]] = {}
    ui_changed = browser_shared_changed

    for path in functional_files:
        if path.startswith("tests/"):
            continue

        if path.startswith("static/"):
            ui_changed = True

        kind, closure = file_kinds[path]
        mod = module_name_for_path(path)

        # Narrow isolated helper edits in high-fan-out or UI-trigger Python modules without losing callers.
        mod_importers = importer_counts.get(mod, 0) if mod else 0
        if kind == "isolated_defs" and mod and (
            mod_importers >= HIGH_FANOUT_IMPORTER_THRESHOLD or path in UI_TRIGGER_FILES
        ):
            if prod_index is None:
                prod_index = _build_prod_caller_index(root)
            callers = _find_prod_callers(prod_index, path, mod, closure)
            caller_mods = {m for caller_rel in callers if (m := module_name_for_path(caller_rel))}
            caller_fanout = len({t for t, imps in test_imports.items() if imps & caller_mods})
            has_unsafe_sym = any(
                (sym in GENERIC_SYMBOLS or len(sym) < 4)
                and not (sym.startswith("_") and not callers)
                for sym in closure
            )
            if not has_unsafe_sym and (caller_fanout < mod_importers or (not callers and path in UI_TRIGGER_FILES)):
                if path in UI_TRIGGER_FILES and (callers & UI_TRIGGER_FILES):
                    ui_changed = True
                target_modules.update(caller_mods)
                for sym in closure:
                    if _is_distinctive_symbol(sym) or (sym.startswith("_") and len(sym) >= 6 and "_" in sym[1:]):
                        isolated_public_symbols.add(sym)
                    else:
                        isolated_scoped_symbols.setdefault(mod, set()).add(sym)
                # Always keep a dedicated test_<module_stem>.py if it exists and imports this module.
                dedicated = f"tests/test_{Path(path).stem}.py"
                if dedicated in unit_candidate_set and mod in test_imports.get(dedicated, set()):
                    add_reason(dedicated, f"imports {mod}")
                continue

        if path in UI_TRIGGER_FILES:
            ui_changed = True

        fname = Path(path).name
        is_top_level = "/" not in path
        if is_top_level and (fname in GENERIC_FILENAMES or fname in {"server.py", "skills.py"}):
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

        if mod:
            target_modules.add(mod)

    if ui_changed:
        browser_selected.update(browser_candidates)

    # 3. Signals from the diff (routes and distinctive symbols from functional runtime source files).
    routes, symbols = extract_diff_signals(root, diff_str, skip_files=non_functional_files)
    symbols.update(isolated_public_symbols)

    # Only run plain-text module reference regex for dotted or compound module names (not bare words like 'server').
    mod_patterns = {
        mod: re.compile(rf"(?<![A-Za-z0-9_.]){re.escape(mod)}(?![A-Za-z0-9_])")
        for mod in sorted(target_modules)
        if "." in mod or "_" in mod
    }
    route_patterns = {
        route: re.compile(rf"{re.escape(route)}(?![A-Za-z0-9_-])")
        for route in sorted(routes)
    }
    symbol_patterns = {
        sym: re.compile(rf"\b{re.escape(sym)}\b")
        for sym in sorted(symbols)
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

    for test_rel in unit_candidates:
        test_text = test_texts.get(test_rel)
        if test_text is None:
            continue
        imported = test_imports.get(test_rel, set())

        if target_modules:
            for mod in sorted(imported & target_modules):
                add_reason(test_rel, f"imports {mod}")
            for mod, pat in mod_patterns.items():
                if mod not in imported and pat.search(test_text):
                    add_reason(test_rel, f"references {mod}")

        for mod, sym_map in scoped_symbol_patterns.items():
            if mod in imported:
                for sym, pat in sym_map.items():
                    if pat.search(test_text):
                        add_reason(test_rel, f"symbol {sym}")

        for route, pat in route_patterns.items():
            if pat.search(test_text):
                add_reason(test_rel, f"route {route}")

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

        for sym, pat in symbol_patterns.items():
            if pat.search(test_text):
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
        functional_files=functional_files,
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
    native_cache = ["--cache-dir", ".mypy_cache/native"]
    win32_cache = ["--cache-dir", ".mypy_cache/win32"]
    if shutil.which("uvx"):
        base = ["uvx", "--with", "pydantic", f"mypy=={version}"]
        return [
            (f"mypy=={version}", [*base, *native_cache, *extra]),
            (f"mypy=={version} --platform win32", [*base, "--platform", "win32", *win32_cache, *extra]),
        ]
    if shutil.which("mypy"):
        return [
            ("mypy", ["mypy", *native_cache, *extra]),
            ("mypy --platform win32", ["mypy", "--platform", "win32", *win32_cache, *extra]),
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


def select_static_checks(
    root: Path,
    base_ref: str,
    mypy_version: str,
    *,
    discovery: DiscoveryResult | None = None,
    full: bool = False,
) -> list[tuple[str, list[str], dict[str, str]]]:
    """Build the ordered list of applicable static check steps for the current change set."""
    base_env = _child_env(root)
    steps: list[tuple[str, list[str], dict[str, str]]] = []

    scoped = (not full) and (discovery is not None) and bool(discovery.changed_files)
    changed = discovery.changed_files if discovery is not None else []
    functional = set(discovery.functional_files) if discovery is not None else set(changed)

    need_py = (not scoped) or any(
        p.endswith(".py") or p in {"pyproject.toml", ".github/workflows/checks.yml"} for p in changed
    )
    need_js = (not scoped) or ("static/board.js" in changed)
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
    if need_encoding and (root / "scripts" / "check_encoding.py").is_file():
        steps.append(("check_encoding.py", [sys.executable, "-I", "scripts/check_encoding.py"], base_env))
    if need_test_quality and (root / "scripts" / "check_test_quality.py").is_file():
        steps.append(
            ("check_test_quality.py", [sys.executable, "-I", "scripts/check_test_quality.py", base_ref, "HEAD"], base_env)
        )
    if need_strict_telemetry and (root / STRICT_TELEMETRY_TEST).is_file():
        steps.append(
            (
                "strict telemetry (wave5b)",
                [sys.executable, "-I", STRICT_TELEMETRY_TEST],
                _child_env(root, {"BOARD_POLICY": "strict"}),
            )
        )
    return steps


def run_static_checks(
    root: Path,
    base_ref: str,
    mypy_version: str,
    *,
    discovery: DiscoveryResult | None = None,
    full: bool = False,
) -> int:
    steps = select_static_checks(root, base_ref, mypy_version, discovery=discovery, full=full)
    if not steps:
        print("[pre-pr-check] No static checks needed for changed files.", flush=True)
        return 0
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

    static_steps = select_static_checks(root, base_ref, mypy_ver, discovery=discovery, full=args.full)
    ran_strict_telemetry = any(label == "strict telemetry (wave5b)" for label, _, _ in static_steps)
    rc = run_static_checks(root, base_ref, mypy_ver, discovery=discovery, full=args.full)
    if rc != 0:
        return rc

    pytest_targets = (
        [t for t in tests_to_run if t != STRICT_TELEMETRY_TEST]
        if ran_strict_telemetry and not args.full
        else tests_to_run
    )
    rc = run_pytest_batches(root, pytest_targets, batch_size=args.batch_size)
    if rc != 0:
        return rc

    should_run_browser = args.browser or bool(discovery.browser_tests)
    ran_browser = False
    if should_run_browser:
        all_browser = all_browser_test_files(root)
        browser_targets = all_browser if args.browser else (discovery.browser_tests or all_browser)
        rc = run_browser_tests(root, browser_targets, explicit=args.browser)
        if rc != 0:
            return rc
        ran_browser = playwright_chromium_available() and set(browser_targets) >= set(all_browser)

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
