"""A review that finishes after its thread went on working still sends its findings, after that work."""
import os
import pathlib
import sys
import tempfile

import pytest

_directory = tempfile.TemporaryDirectory(prefix="board-late-findings-")
TMP = pathlib.Path(_directory.name)
os.environ["BOARD_DATA"] = str(TMP)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]

from board import reviews, runs, store

assert store.config.DATA == TMP

MUST = "1. fix the spelling\n2. add the missing test\n3. remove the dead branch"


class _Busy:
    """A turn of the thread is going on: nothing new starts until it ends."""
    pid = 0

    def poll(self):
        return None


@pytest.fixture(autouse=True)
def _no_turns_left():
    yield
    store.procs.clear()


def _setup(queued=4):
    t = {"id": "T1", "driver": "board", "status": "working", "waitingReview": "R1",
         "run": "idle", "cwd": str(TMP), "title": "test"}
    review = {"id": "review", "thread": "T1", "state": "answered", "review": "quality", "reviewThread": "R1",
              "reviewRevision": 0, "by_orch": True, "principal": "orchestrator", "at": store.now(),
              "answer": "VERDICT: blocked", "text": "review"}
    later = [{"id": f"s{i}", "thread": "T1", "state": "queued", "text": f"supervisor message {i}", "at": store.now()}
             for i in range(queued)]
    store.state.clear()
    store.state.update(threads={"T1": t, "R1": {"kind": "review", "reviewOf": "T1"}},
                       messages=[review, *later], permissions=[])
    store.DECISIONS_LOG.unlink(missing_ok=True)
    store.procs["T1"] = _Busy()
    return t


def _queued():
    return [m for m in store.state["messages"] if m["thread"] == "T1" and m["state"] == "queued"]


def test_findings_of_a_late_review_queue_once_after_the_supervisor_messages():
    _setup()
    reviews.deliver_review("T1", "R1", "quality", {"verdict": "concerns", "must_fix": MUST}, "report", False)
    queued = _queued()
    assert [m["id"] for m in queued[:4]] == ["s0", "s1", "s2", "s3"]
    fixes = [m for m in queued if m.get("reviewFix")]
    assert len(fixes) == 1 and queued[-1] is fixes[0] and len(queued) == 5
    assert fixes[0]["reviewFix"] == "R1"
    assert fixes[0]["text"].startswith(reviews.LATE_NOTE)
    for item in ("fix the spelling", "add the missing test", "remove the dead branch"):
        assert item in fixes[0]["text"]


@pytest.mark.parametrize("change", ["stop", "done"])
def test_stopped_or_done_thread_gets_no_late_findings(change):
    t = _setup()
    store.procs.pop("T1")
    if change == "stop":
        runs.stop_run("T1")
    else:
        t.update(status="done", complete=True)
    reviews.deliver_review("T1", "R1", "quality", {"verdict": "concerns", "must_fix": MUST}, "report", False)
    assert not any(m.get("reviewFix") for m in store.state["messages"])
