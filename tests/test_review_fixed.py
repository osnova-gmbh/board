"""A fix followed a review's findings: the run that answered the findings message (reviews.send_findings marks it
"reviewFix") logs "review-fixed" when it ends (board/runs.py), and the period's stats count that review as a real
catch, not an estimate (board/periods.py). The run is driven through start_run and read_run with a stand-in log;
no agent runs. Run:  python -I tests\\test_review_fixed.py
"""
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-review-fixed-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import config, periods, reviews, runs, store, usage
assert config.DATA == TMP, "tests must never touch the real data folder"


class ReviewFixed(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        if store.DECISIONS_LOG.exists():
            store.DECISIONS_LOG.unlink()

    def run_message(self, tid, pending=None, answer="Fixed both.\nDONE: fixed", **flags):
        t = {"id": tid, "title": "x", "engine": "claude", "run": "idle", "status": "idle", "cwd": str(TMP),
             "options": [], "effort": "high"}
        if pending:
            t["reviewPending"] = pending
        store.state["threads"][tid] = t
        msg = {"id": "m-" + tid, "thread": tid, "text": "fix the findings", "state": "queued", "at": store.now(), **flags}
        store.state["messages"].append(msg)

        class P:
            pid = 999_996
        with mock.patch.object(runs, "spawn", return_value=P()), mock.patch.object(runs.threading, "Thread"), \
                mock.patch.object(store, "save_and_push"):
            runs.start_run(tid, msg)
        lines = [{"type": "system", "subtype": "init", "model": "claude-sonnet-5-5"},
                 {"type": "result", "is_error": False, "result": answer, "total_cost_usd": 0.5,
                  "num_turns": 7, "modelUsage": {"claude-sonnet-5-5": {"costUSD": 0.5}},
                  "model_usage_since_last_result": {"claude-sonnet-5-5": {"costUSD": 0.5}}}]
        with mock.patch.object(runs, "tail", return_value=iter(json.dumps(x) for x in lines)), \
                mock.patch.object(store, "save_and_push"), mock.patch.object(runs.summaries, "summarize_then_settle"), \
                mock.patch.object(runs.decisions, "decide_next"), mock.patch.object(runs.buttons, "match_decision_buttons"):
            runs.read_run(tid, msg, 0, config.LOGS / f"{tid}-{t['runId']}.jsonl")
        return t, msg

    def logged(self, kind):
        if not store.DECISIONS_LOG.exists():
            return []
        rows = [json.loads(x) for x in store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines() if x.strip()]
        return [d for d in rows if d.get("decision") == kind]

    def test_the_findings_run_logs_that_a_fix_followed(self):
        t, msg = self.run_message("T1", reviewFix="T9", by_orch=True, orch_kind="review-fix")
        self.assertEqual(msg["state"], "answered")
        fixed = self.logged("review-fixed")
        self.assertEqual([(d["thread"], d["from"], d["run"]) for d in fixed], [("T1", "T9", msg["id"])])
        # the run's own spend and turns are in the ledger
        r = usage.load()[0][t["runId"]]
        self.assertEqual((r["spend"], r["agentTurns"]), (0.5, 7))

    def test_incomplete_response_does_not_claim_a_fix(self):
        t, msg = self.run_message("T1", reviewFix="T9", pending={"T9": ["1", "2"]},
                                  answer="RESOLUTION T9.1: fixed abcdef1")
        self.assertEqual(t["reviewPending"], {"T9": ["2"]})
        self.assertEqual(msg["state"], "failed")
        self.assertEqual(self.logged("review-fixed"), [])

    def test_complete_response_with_reason_is_recorded(self):
        t, msg = self.run_message("T1", reviewFix="T9", pending={"T9": ["1", "2"]},
                                  answer="RESOLUTION T9.1: fixed abcdef1\nRESOLUTION T9.2: unfixed outside the task")
        self.assertFalse(t["reviewPending"])
        self.assertEqual(msg["state"], "answered")
        self.assertEqual(self.logged("review-fixed")[0]["from"], "T9")

    def test_an_ordinary_run_logs_nothing(self):
        self.run_message("T2")
        self.assertEqual(self.logged("review-fixed"), [])

    def test_the_period_counts_it_as_a_real_catch(self):
        # the review's own line, as deliver_review writes it now (with its counts), then the fix run
        store.log_decision({"thread": "T1", "decision": "review-result", "from": "T9", "review": "quality",
                            "verdict": "concerns", "must_fix": "a; b", "passed": False,
                            "must_count": reviews.count_items("a fix; b fix"), "should_count": 0, "failed": False})
        self.run_message("T1", reviewFix="T9")
        now = time.time()
        t = periods.period(now - 3600, now + 60)["total"]
        self.assertEqual((t["reviewsMustFix"], t["reviewsSignificant"], t["reviewsSignificantEstimated"]), (1, 1, 0))


if __name__ == "__main__":
    unittest.main()
