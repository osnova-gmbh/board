"""A review thread can be stopped (by the user, the orchestrator or a group stop) after its reviewer gave its verdict
and before the board saved the run's end. The stop marked the message stopped, and the run's end then wrote
"stopped by you." over the reviewer's report: the findings were lost and the reviewed thread heard "broke off without
a verdict". A complete verdict that was read before the stop is now kept: the findings reach the reviewed thread
exactly once, and the stop still holds (no restart, no process, the review closed).
Run:  python -I tests/test_review_publish_stop.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-review-publish-stop-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import agents, config, continuity, decider, decisions, holds, ownbranches, runs, store, summaries
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None

VERDICT = ("Checked the parser change against its tests.\n"
           "DONE: review finished\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes\nCHECKPOINT: none\n"
           "VERDICT: changes-needed\n"
           "1. [high] board/parser.py:12 Fix: reject an empty header instead of returning None")
RESULT = [json.dumps({"type": "system", "subtype": "init", "session_id": "s-review"}),
          json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": VERDICT,
                      "session_id": "s-review", "total_cost_usd": 0.01})]


class StopWhileReviewPublishes(unittest.TestCase):
    def setUp(self):
        store.state["threads"], store.state["messages"], store.state["accounts"] = {}, [], {}
        self.addCleanup(setattr, runs, "tail", runs.tail)
        self.starts, self.decided = [], []
        for mod, name, fake in ((runs, "start_run", lambda tid, msg: self.starts.append((tid, msg["id"]))),
                                (decisions, "decide_next", lambda *a, **k: self.decided.append(a[0])),
                                (summaries, "summarize", lambda msg: None),
                                (summaries, "summarize_then_settle", lambda msg: None),
                                (agents, "engine_missing", lambda e: ""),
                                (ownbranches, "of", lambda tid: frozenset()),
                                (continuity, "model_unavailable", lambda e, m="": "")):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)
        self.logged = []
        real_log = store.log_decision
        self.addCleanup(setattr, store, "log_decision", real_log)
        store.log_decision = lambda entry: (self.logged.append(entry), real_log(entry))[1]
        base = {"title": "x", "goal": "y", "cwd": str(TMP), "ccid": "", "status": "working", "options": []}
        store.state["threads"]["T1"] = {**base, "engine": "claude", "run": "idle", "status": "need", "waitingReview": "T2"}
        store.state["threads"]["T2"] = {**base, "engine": "claude", "run": "running", "kind": "review",
                                        "reviewOf": "T1", "reviewKind": "quality"}
        self.msg = {"id": "m0", "thread": "T2", "text": "Independent quality review of T1", "at": store.now(),
                    "state": "running", "startedAt": store.now(), "review": "quality"}
        store.state["messages"].append(self.msg)
        self.proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(self._reap, self.proc)
        store.procs["T2"] = self.proc
        store.state["threads"]["T2"]["pid"] = self.proc.pid
        self.addCleanup(store.procs.clear)

    @staticmethod
    def _reap(proc):
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)

    def run_ends_with(self, stop, lines=RESULT):
        """The reviewer's verdict is read from its log; the stop lands after that, before the run's end is saved."""
        def tail(path, pid, *a, **k):
            yield from lines
            stop()
        runs.tail = tail
        log = TMP / "T2-run.jsonl"
        log.write_text("\n".join(lines) + "\n", encoding="utf-8")
        store.state["threads"]["T2"]["log"] = str(log)
        runs.read_run("T2", self.msg, self.proc.pid, log)
        self.proc.wait(timeout=10)

    def findings(self):
        return [m for m in store.state["messages"] if m["thread"] == "T1" and m.get("reviewFix") == "T2"]

    def assert_published_once_and_stopped(self):
        found = self.findings()
        self.assertEqual(len(found), 1, f"the review's findings reached the reviewed thread {len(found)} times")
        self.assertIn("reject an empty header", found[0]["text"])
        self.assertIn("reject an empty header", self.msg.get("answer") or "", "the reviewer's report was overwritten")
        rt = store.state["threads"]["T2"]
        self.assertEqual(rt.get("reviewVerdict"), "changes-needed")
        self.assertTrue(rt.get("reviewDone"))
        self.assertEqual(rt.get("status"), "done")
        self.assertNotIn("T2", store.procs)
        self.assertEqual(rt.get("run"), "idle")
        self.assertEqual([m["id"] for m in store.state["messages"] if m["thread"] == "T2" and m["state"] in ("queued", "running")], [])
        self.assertNotIn("T2", [tid for tid, _ in self.starts], "the stopped review was started again")
        self.assertNotIn("waitingReview", store.state["threads"]["T1"])
        results = [d for d in self.logged if d.get("decision") == "review-result" and d.get("from") == "T2"]
        self.assertEqual(len(results), 1, "the review's result was recorded more than once")
        self.assertFalse(results[0].get("failed"), "the review was recorded as broken off")

    def test_a_stop_after_the_verdict_was_read_keeps_the_findings(self):
        self.run_ends_with(lambda: runs.stop_run("T2"))
        self.assert_published_once_and_stopped()

    def test_a_group_stop_after_the_verdict_was_read_keeps_the_findings(self):
        def group_stop():                            # what the board's stop of a thread does: hold with stop, then end the run
            with store.lock:
                holds.put("T2", store.state["threads"]["T2"], "stopped from Working tab", "user", stop=True)
            runs.stop_run("T2")
        self.run_ends_with(group_stop)
        self.assert_published_once_and_stopped()

    def test_a_second_stop_after_publication_sends_nothing_more(self):
        self.run_ends_with(lambda: runs.stop_run("T2"))
        runs.stop_run("T2")
        self.assert_published_once_and_stopped()

    def test_a_stop_before_any_verdict_stays_a_stop(self):
        partial = [RESULT[0], json.dumps({"type": "result", "subtype": "success", "is_error": False,
                                          "result": "Checked half of the parser so far.", "session_id": "s-review"})]
        self.run_ends_with(lambda: runs.stop_run("T2"), partial)
        self.assertEqual(self.msg["state"], "stopped")
        self.assertEqual(self.findings(), [])
        rt = store.state["threads"]["T2"]
        self.assertTrue(rt.get("reviewDone"))
        self.assertNotIn("T2", [tid for tid, _ in self.starts], "the stopped review was started again")
        results = [d for d in self.logged if d.get("decision") == "review-result" and d.get("from") == "T2"]
        self.assertEqual([r.get("failed") for r in results], [True])


if __name__ == "__main__":
    unittest.main()
