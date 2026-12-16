"""T647 T38 and shared review admission, using real gate functions and an isolated store."""
import os
import pathlib
import sys
import tempfile

import pytest

_directory = tempfile.TemporaryDirectory(prefix="board-t649-gate-")
DATA = pathlib.Path(_directory.name)
os.environ["BOARD_DATA"] = str(DATA)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
for name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[name]
from board import config, reviewgate, store

assert config.DATA == DATA


@pytest.fixture
def thread():
    t = {"id": "T1"}
    store.state.update(threads={"T1": t}, messages=[
        {"id": "m", "thread": "T1", "state": "answered", "answer": "Changed app.py. Tests pending."}
    ])
    return t


@pytest.mark.parametrize("verdict", ["undecided", "ok unless blocked", "not ok", ""])
def test_unrecognized_verdict_never_clears_review(thread, verdict):
    assert not reviewgate.record("T1", thread, "quality", verdict, "", {"work": "m"})
    assert not reviewgate.passed(thread, "quality", "m")
    assert reviewgate.gate("T1", thread)["review"] == "quality"


@pytest.mark.parametrize("report", [
    "tests pending", "CI is running", "checks skipped", "tests failed", "pytest", "CI is not green",
    "CI pending. 40 passed.", "Checks are red. Tests pass.", "Plan to run tests. Button is green.",
])
def test_checks_require_positive_evidence(report):
    assert not reviewgate.checks_of(report)[0]
    assert not reviewgate.checks_of("Tests pass", "pending")[0]


def test_pending_checks_still_block_a_reviewed_change(thread):
    assert reviewgate.record("T1", thread, "quality", "ok", "nothing", {"work": "m"})
    assert reviewgate.gate("T1", thread)["checks_required"]
    store.state["messages"][0]["answer"] = "Changed app.py. All tests passed."
    assert set(reviewgate.gate("T1", thread)) == {"assessment"}


def test_only_completed_shared_pass_covers_the_same_changes(thread):
    seen = {"where": str(DATA), "sig": "feature-diff", "work": "m"}
    child = {"kind": "review", "reviewOf": "T1", "reviewKind": "quality", "reviewSeen": seen}
    store.state["threads"]["R"] = child
    assert not reviewgate.covered("T2", "quality", seen)
    child["reviewDone"] = True
    assert not reviewgate.record("T1", thread, "quality", "stop", "fix the parser", seen)
    assert not reviewgate.covered("T2", "quality", seen)
    assert reviewgate.record("T1", thread, "quality", "ok", "nothing", seen)
    assert reviewgate.covered("T2", "quality", seen) == "T1"
    assert not reviewgate.covered("T2", "quality", {**seen, "sig": "new-diff"})


def test_rollup_requires_at_least_one_success_and_no_pending_checks():
    skip = {"conclusion": "SKIPPED"}
    success = {"conclusion": "SUCCESS"}
    assert reviewgate.ci_of([skip]) != "green"
    assert reviewgate.ci_of([success, {"status": "IN_PROGRESS"}]) != "green"
    assert reviewgate.ci_of([success, skip]) == "green"
