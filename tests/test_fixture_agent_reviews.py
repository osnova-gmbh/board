"""Work done by the zero-cost fixture agent never starts an automatic review on a real, paid reviewer engine.
Run: python -I tests/test_fixture_agent_reviews.py
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-fixture-review-"))
os.environ["BOARD_DATA"] = str(TMP)
os.environ["BOARD_FIXTURE_AGENT"] = "1"
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import config, reviewgate, reviews, store
assert config.DATA == TMP, "tests must never touch the real data folder"


class FixtureWorkReviews(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        self.repo = pathlib.Path(tempfile.mkdtemp(prefix="board-fixture-review-repo-"))
        for cmd in (["init", "-q", "-b", "main"], ["config", "user.email", "a@b.c"], ["config", "user.name", "n"]):
            subprocess.run(["git", *config.GIT_SAFE, *cmd], cwd=self.repo, check=True)
        (self.repo / "a.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", *config.GIT_SAFE, "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", *config.GIT_SAFE, "commit", "-qm", "init"], cwd=self.repo, check=True)
        (self.repo / "a.py").write_text("x = 2\n" * 30, encoding="utf-8")       # real local work to review
        store.state["threads"]["T1"] = {"id": "T1", "title": "x", "status": "need", "run": "idle", "cwd": str(self.repo),
                                        "options": [], "needs": "", "engine": "fixture-agent"}
        store.state["messages"].append({"id": "m1", "thread": "T1", "state": "answered", "text": "work",
                                        "answer": "done\nGOAL REACHED: yes", "at": store.now(), "answeredAt": store.now()})

    def ask(self, **flags):
        msg = {"id": "m2", "thread": "T1", "text": "Independent quality review", "state": "running", "review": "quality",
               "at": store.now(), **flags}
        store.state["messages"].append(msg)
        return msg

    def review_threads(self):
        return [k for k, v in store.state["threads"].items() if v.get("kind") == "review"]

    def test_the_orchestrators_review_of_fixture_work_starts_no_reviewer(self):
        msg = self.ask(by_orch=True, orch_kind="review", reviewLevel="deep")
        self.assertEqual(reviews.spawn_review("T1", msg, "quality"), "")
        self.assertEqual(self.review_threads(), [])
        self.assertEqual(msg["state"], "answered")
        self.assertIn("fixture agent", msg["answer"])
        t = store.state["threads"]["T1"]
        self.assertNotIn("waitingReview", t)
        # the gate holds the kind as accepted for this run, so the orchestrator is not sent back for the same review
        self.assertTrue(reviewgate.accepted(t, "quality", "m1"))
        self.assertEqual(t["gateAccepted"]["quality"]["work"], "m1")

    def test_a_board_sweep_review_of_fixture_work_starts_no_reviewer(self):
        msg = self.ask(auto=True)
        self.assertEqual(reviews.spawn_review("T1", msg, "quality"), "")
        self.assertEqual(self.review_threads(), [])
        self.assertEqual(msg["state"], "answered")

    def test_the_gates_deep_review_of_fixture_work_ends_without_a_reviewer_and_is_not_asked_again(self):
        t = store.state["threads"]["T1"]
        gate = reviewgate.gate("T1", t)
        self.assertEqual((gate.get("review"), gate.get("level")), ("quality", "deep"))      # the gate asks, as for any work
        # the review the decision engine queues for that gate (decisions.py: by_orch, orch_kind review, its level)
        msg = self.ask(by_orch=True, orch_kind="review", reviewLevel=gate["level"])
        self.assertEqual(reviews.spawn_review("T1", msg, gate["review"]), "")
        self.assertEqual(self.review_threads(), [])
        self.assertNotIn("review", reviewgate.gate("T1", t))        # the same work is never sent to a reviewer again

    def test_the_rule_is_only_for_fixture_work_the_board_started(self):
        t = store.state["threads"]["T1"]
        self.assertTrue(reviews.skip_fixture_review("T1", t, {"by_orch": True}, "security"))
        self.assertFalse(reviews.skip_fixture_review("T1", t, {"text": "a person's own review click"}, "quality"))
        self.assertNotIn("quality", t.get("gateAccepted", {}))
        t["engine"] = "claude"
        self.assertFalse(reviews.skip_fixture_review("T1", t, {"by_orch": True}, "quality"))
        self.assertFalse(reviews.skip_fixture_review("T1", t, {"auto": True}, "quality"))


if __name__ == "__main__":
    unittest.main()
