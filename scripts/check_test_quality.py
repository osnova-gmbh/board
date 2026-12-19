"""Estimate test coverage styles from Python syntax, without importing tests.

--audit reads the working tree. Diff mode reads the head revision, counts production
additions plus deletions since the merge base, and gates only added assertions.
Categories can overlap. Helper calls are followed within each file.
"""
import argparse
import ast
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
SOURCES = {"PAGE", "HTML", "CSS", "SRC"}


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, encoding="utf-8")


def source(node):
    return isinstance(node, ast.Name) and node.id in SOURCES


def literal(node):
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def grep_expr(node):
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        return isinstance(node.ops[0], (ast.In, ast.NotIn)) and literal(node.left) and source(node.comparators[0])
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return grep_expr(node.operand)
    if isinstance(node, ast.BoolOp):
        return all(grep_expr(value) for value in node.values)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        return (ast.unparse(node.func) in {"re.search", "re.match", "re.findall"}
                and len(node.args) == 2 and literal(node.args[0]) and source(node.args[1]))
    return False


def assertion(node):
    """True for literal source checks, False for other assertions, None otherwise."""
    if isinstance(node, ast.Assert):
        return grep_expr(node.test)
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return None
    name = node.func.attr
    if name in {"raises", "warns"} and ast.unparse(node.func.value) == "pytest":
        return False
    if not name.startswith("assert"):
        return None
    args = node.args
    if name in {"assertIn", "assertNotIn"} and len(args) >= 2:
        return literal(args[0]) and source(args[1])
    if name in {"assertRegex", "assertNotRegex"} and len(args) >= 2:
        return source(args[0]) and literal(args[1])
    return name in {"assertTrue", "assertFalse"} and bool(args) and grep_expr(args[0])


def census(tree, counts):
    helpers = {n.name: n for n in tree.body if isinstance(n, FUNCTION)}

    def inspect_test(test, methods):
        pending = [test]
        pending.extend(methods[key] for key in ("setUp", "setUpClass") if key in methods)
        seen = set()
        checks = []
        calls = set()
        while pending:
            fn = pending.pop()
            if fn in seen:
                continue
            seen.add(fn)
            for node in ast.walk(fn):
                check = assertion(node)
                if check is not None:
                    checks.append(check)
                if not isinstance(node, ast.Call):
                    continue
                call = ast.unparse(node.func)
                calls.add(call)
                if call in helpers:
                    pending.append(helpers[call])
                if call.startswith("self.") and call[5:] in methods:
                    pending.append(methods[call[5:]])
        counts["total"] += 1
        counts["pure source-grep"] += int(bool(checks) and all(checks))
        counts["FakeRequest"] += int("FakeRequest" in calls)
        counts["real HTTP/subprocess/browser"] += int(any(
            c.startswith(("subprocess.", "browser_fixture.", "requests.", "playwright."))
            or c.rsplit(".", 1)[-1] in {"HTTPConnection", "HTTPSConnection", "ThreadingHTTPServer", "urlopen", "Popen"}
            for c in calls))

    for name, fn in helpers.items():
        if name.startswith("test_"):
            inspect_test(fn, {})
    classes: dict[str, dict[str, ast.FunctionDef | ast.AsyncFunctionDef]] = {}
    for cls in tree.body:
        if isinstance(cls, ast.ClassDef):
            methods = {}
            for base in cls.bases:
                methods.update(classes.get(ast.unparse(base), {}))
            own = {n.name: n for n in cls.body if isinstance(n, FUNCTION)}
            methods.update(own)
            classes[cls.name] = methods
            for name, fn in own.items():
                if name.startswith("test_"):
                    inspect_test(fn, methods)


def changed(base, head, *, working_tree=False):
    start = git("merge-base", base, head).strip()
    diff_range = [start] if working_tree else [start, head]
    stats = git("diff", "--numstat", *diff_range, "--", "board/", "static/")
    lines = sum(int(n) for row in stats.splitlines() for n in row.split("\t")[:2] if n.isdigit())
    if working_tree:
        untracked_prod = git("ls-files", "--others", "--exclude-standard", "-z", "--", "board/", "static/")
        for rel in filter(None, untracked_prod.split("\0")):
            p = ROOT / rel
            if p.is_file():
                lines += len(p.read_text(encoding="utf-8", errors="replace").splitlines())
    paths = git("diff", "--name-only", "--diff-filter=ACMRT", "-z", *diff_range, "--", ":(glob)tests/test_*.py")
    files = {}
    for path in filter(None, paths.split("\0")):
        diff = git("diff", "--no-color", "-U0", *diff_range, "--", path)
        added: set[int] = set()
        for first, size in re.findall(r"^@@ -[0-9,]+ \+(\d+)(?:,(\d+))? @@", diff, re.M):
            added.update(range(int(first), int(first) + int(size or 1)))
        text = (ROOT / path).read_text(encoding="utf-8") if working_tree else git("show", f"{head}:{path}")
        files[path] = text, added
    if working_tree:
        untracked_tests = git("ls-files", "--others", "--exclude-standard", "-z", "--", ":(glob)tests/test_*.py")
        for path in filter(None, untracked_tests.split("\0")):
            p = ROOT / path
            if p.is_file() and path not in files:
                text = p.read_text(encoding="utf-8")
                files[path] = text, set(range(1, len(text.splitlines()) + 1))
    return lines, files


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit", action="store_true")
    parser.add_argument("--working-tree", action="store_true", help="Include uncommitted and untracked edits.")
    parser.add_argument("base", nargs="?", default="origin/main")
    parser.add_argument("head", nargs="?", default="HEAD")
    args = parser.parse_args()
    files: dict[str, tuple[str, set[int]]]
    if args.audit:
        lines = 0
        files = {str(p): (p.read_text(encoding="utf-8"), set()) for p in (ROOT / "tests").glob("test_*.py")}
    else:
        lines, files = changed(args.base, args.head, working_tree=args.working_tree)
    counts = {"total": 0, "pure source-grep": 0, "FakeRequest": 0, "real HTTP/subprocess/browser": 0}
    added_checks = []
    for path, (text, added) in files.items():
        tree = ast.parse(text, filename=path)
        census(tree, counts)
        if added:
            for node in ast.walk(tree):
                check = assertion(node)
                if check is not None and isinstance(node, (ast.stmt, ast.expr)) and any(
                    i in added for i in range(node.lineno, (node.end_lineno or node.lineno) + 1)
                ):
                    added_checks.append(check)
    print("Tests:", ", ".join(f"{key}={value}" for key, value in counts.items()))
    if not args.audit:
        print(f"Production lines changed: {lines}. Added assertions: {len(added_checks)} ({sum(added_checks)} source greps).")
    if lines >= 15 and added_checks and all(added_checks):
        print("All added assertions search literal source text. Add a behavioral assertion exercising the changed code.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
