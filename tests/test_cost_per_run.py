"""A run's message records what that run itself cost (runCost), not only its session's running total (cost): a resumed
session reports its whole total each time, so the page and the logs would show a number that only grows.
Run:  python -I tests\test_cost_per_run.py
"""
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-cost-run-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import config, runs, store
assert config.DATA == TMP, "tests must never touch the real data folder"


def finish(tid, msg, total):
    lines = [{"type": "result", "is_error": False, "result": "done", "total_cost_usd": total}]
    with mock.patch.object(runs, "tail", return_value=iter(json.dumps(x) for x in lines)), \
            mock.patch.object(store, "save_and_push"), mock.patch.object(runs.summaries, "summarize_then_settle"), \
            mock.patch.object(runs.decisions, "decide_next"), mock.patch.object(runs.buttons, "match_decision_buttons"):
        runs.read_run(tid, msg, 0, config.LOGS / f"{tid}-{msg['id']}.jsonl")


class RunCost(unittest.TestCase):
    def test_each_answer_carries_its_own_spend_beside_the_session_total(self):
        store.state["threads"]["T1"] = {"id": "T1", "title": "t", "cwd": str(TMP), "status": "working", "run": "running"}
        msgs = []
        for i, total in enumerate((1.0, 1.5, 4.0)):       # one resumed session: its total only grows
            m = {"id": f"m{i}", "thread": "T1", "text": "go", "state": "running", "at": store.now(), "startedAt": store.now()}
            store.state["messages"].append(m)
            msgs.append(m)
            store.state["threads"]["T1"].update(run="running", status="working")
            finish("T1", m, total)
            m["answeredAt"] = f"2026-12-13T10:0{i}:00Z"       # distinct times: the order of the answers
        self.assertEqual([m["cost"] for m in msgs], [1.0, 1.5, 4.0])
        self.assertEqual([m["runCost"] for m in msgs], [1.0, 0.5, 2.5])

    def test_a_run_without_a_cost_gets_no_run_cost(self):
        store.state["threads"]["T2"] = {"id": "T2", "title": "t", "cwd": str(TMP), "status": "working", "run": "running"}
        m = {"id": "n0", "thread": "T2", "text": "go", "state": "running", "at": store.now(), "startedAt": store.now()}
        store.state["messages"].append(m)
        with mock.patch.object(runs, "tail", return_value=iter([json.dumps({"type": "result", "is_error": False, "result": "done"})])), \
                mock.patch.object(store, "save_and_push"), mock.patch.object(runs.summaries, "summarize_then_settle"), \
                mock.patch.object(runs.decisions, "decide_next"), mock.patch.object(runs.buttons, "match_decision_buttons"):
            runs.read_run("T2", m, 0, config.LOGS / "T2-n0.jsonl")
        self.assertNotIn("runCost", m)


if __name__ == "__main__":
    unittest.main()
