"""A live federation trial passes only when every check it is made of ran and passed: no check at all, or fewer
than the trial has, is a failed trial (it used to exit 0 on 0 of 0)."""
import ast
import os
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
TRIALS = ROOT / "scripts" / "federation_live_trial"
sys.path.insert(0, str(TRIALS))
from verdict import exit_code, summary


@pytest.mark.parametrize(("results", "expected", "code"), [
    ([], 18, 1),                        # nothing ran
    ([True] * 17, 18, 1),               # stopped short
    ([True] * 17 + [False], 18, 1),     # one failed
    ([True] * 18, 18, 0),
    ([], 0, 1),                         # a trial of no checks is no pass either
])
def test_the_exit_code_needs_every_check(results, expected, code):
    assert exit_code(results, expected) == code


def test_the_summary_says_how_many_never_ran():
    assert summary("LIVE TRIAL", [], 18) == "LIVE TRIAL: 0/0 checks passed, 18 of 18 never ran"
    assert summary("LIVE TRIAL", [True] * 18, 18) == "LIVE TRIAL: 18/18 checks passed"


def _checks_in(path):
    """How many checks the script runs: its check(...) calls, a call in a for loop over a literal once per item."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
    total = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "check":
            times, up = 1, parents.get(node)
            while up is not None:
                if isinstance(up, (ast.For, ast.While)):
                    assert isinstance(up, ast.For) and isinstance(up.iter, (ast.Tuple, ast.List)), f"{path.name}:{node.lineno}"
                    times *= len(up.iter.elts)
                up = parents.get(up)
            total += times
    return tree, total


@pytest.mark.parametrize("name", ["trial.py", "fleet5.py"])
def test_each_trial_exits_through_the_verdict_with_its_own_count(name):
    tree, total = _checks_in(TRIALS / name)
    expected = next(n.value.value for n in tree.body if isinstance(n, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == "EXPECTED_CHECKS" for t in n.targets))
    assert expected == total
    last = tree.body[-1]
    assert ast.unparse(last) == "sys.exit(exit_code(" + ("oks" if name == "trial.py" else "R") + ", EXPECTED_CHECKS))"


def test_the_verdict_imports_the_way_the_trials_run():
    # the workflow runs the trials with python -I, which leaves the script's folder off sys.path: each puts it back
    for name in ("trial.py", "fleet5.py"):
        assert "sys.path.insert(0, str(Path(__file__).resolve().parent))" in (TRIALS / name).read_text(encoding="utf-8")
    code = "import sys; sys.path.insert(0, sys.argv[1]); from verdict import exit_code; raise SystemExit(exit_code([], 18))"
    done = subprocess.run([sys.executable, "-I", "-c", code, str(TRIALS)], capture_output=True, text=True, timeout=60,
                          env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"}, check=False)
    assert done.returncode == 1, done.stderr
