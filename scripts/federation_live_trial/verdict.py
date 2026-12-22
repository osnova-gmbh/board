"""The exit status of a live federation trial: it passes only when every check it is made of ran and passed. A trial
that ran no check, or stopped short of some, never exits 0."""
from __future__ import annotations

from collections.abc import Sequence


def exit_code(results: Sequence[bool], expected: int) -> int:
    """0 when exactly `expected` checks ran and all passed; 1 otherwise (none ran, some are missing, one failed)."""
    if expected <= 0 or len(results) != expected or not all(results):
        return 1
    return 0


def summary(name: str, results: Sequence[bool], expected: int) -> str:
    missing = max(0, expected - len(results))
    return (f"{name}: {sum(results)}/{len(results)} checks passed"
            + (f", {missing} of {expected} never ran" if missing else ""))
