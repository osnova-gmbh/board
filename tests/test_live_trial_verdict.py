"""The live federation trials fail when no check ran.

The gateway-interop workflow runs both scripts directly, so their exit code is
the job's verdict. These tests evaluate each script's own final exit
expression, read from the script, against empty and mixed results.
"""

import ast
import sys
from pathlib import Path

import pytest

TRIALS = Path(__file__).resolve().parents[1] / "scripts" / "federation_live_trial"
sys.path.insert(0, str(TRIALS))
from verdict import exit_code


def _expected_checks(script: str) -> int:
    tree = ast.parse((TRIALS / script).read_text(encoding="utf-8"))
    return next(n.value.value for n in tree.body if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "EXPECTED_CHECKS" for t in n.targets))


def _exit_code(script: str, **names: object) -> object:
    tree = ast.parse((TRIALS / script).read_text(encoding="utf-8"))
    last = tree.body[-1]
    assert isinstance(last, ast.Expr) and isinstance(last.value, ast.Call)
    assert ast.unparse(last.value.func) == "sys.exit"
    (argument,) = last.value.args
    # The expression comes from this repository's own script, with fixed inputs.
    code = compile(ast.Expression(argument), script, "eval")
    scope = {"exit_code": exit_code, "EXPECTED_CHECKS": _expected_checks(script), **names}
    return eval(code, {}, scope)  # noqa: S307


def _cases(script: str) -> list[tuple[list[bool], int]]:
    n = _expected_checks(script)
    return [([], 1), ([True] * n, 0), ([True] * (n - 1) + [False], 1), ([True] * (n - 1), 1)]


@pytest.mark.parametrize(("results", "code"), _cases("trial.py"))
def test_trial_exit_code(results, code):
    assert _exit_code("trial.py", oks=results) == code


@pytest.mark.parametrize(("results", "code"), _cases("fleet5.py"))
def test_fleet5_exit_code(results, code):
    assert _exit_code("fleet5.py", R=results) == code
