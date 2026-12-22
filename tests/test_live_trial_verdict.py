"""The live federation trials fail when no check ran.

The gateway-interop workflow runs both scripts directly, so their exit code is
the job's verdict. These tests evaluate each script's own final exit
expression, read from the script, against empty and mixed results.
"""

import ast
from pathlib import Path

import pytest

TRIALS = Path(__file__).resolve().parents[1] / "scripts" / "federation_live_trial"


def _exit_code(script: str, **names: object) -> object:
    tree = ast.parse((TRIALS / script).read_text(encoding="utf-8"))
    last = tree.body[-1]
    assert isinstance(last, ast.Expr) and isinstance(last.value, ast.Call)
    assert ast.unparse(last.value.func) == "sys.exit"
    (argument,) = last.value.args
    # The expression comes from this repository's own script, with fixed inputs.
    code = compile(ast.Expression(argument), script, "eval")
    return eval(code, {}, dict(names))  # noqa: S307


@pytest.mark.parametrize(
    ("results", "code"),
    [([], 1), ([("a", True)], 0), ([("a", True), ("b", False)], 1)],
)
def test_trial_exit_code(results, code):
    passed = sum(ok for _, ok in results)
    assert _exit_code("trial.py", RESULTS=results, passed=passed) == code


@pytest.mark.parametrize(("results", "code"), [([], 1), ([True], 0), ([True, False], 1)])
def test_fleet5_exit_code(results, code):
    assert _exit_code("fleet5.py", R=results) == code
