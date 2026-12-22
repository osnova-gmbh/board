"""A cloud review whose launch made a trigger but never a session (T1848) is launched again through the launch queue,
then reported once as "launch failed"; it is never counted as "review engines exhausted". The real case, every engine
out, stays as it was. The stand-in is a runner failure that returns no session; no engine is ever run here."""
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-review-launch-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import agents, config, continuity, decider, decisions, ownbranches, reviews, runs, store, summaries
assert config.DATA == TMP
decider.ENGINE_FALLBACK = None
NO_SESSION = "the cloud task trig_stand_in never started a session"


class Base(unittest.TestCase):
    def setUp(self):
        store.state["threads"], store.state["messages"], store.state["accounts"] = {}, [], {}
        self.started, self.handed = [], []
        for mod, name, fake in ((runs, "start_run", lambda tid, msg: self.started.append((tid, msg))),
                                (decisions, "decide_next", lambda *a: None),
                                (summaries, "summarize", lambda msg: None),
                                (agents, "engine_missing", lambda e: "gone"),
                                (ownbranches, "of", lambda tid: frozenset()),
                                (reviews, "deliver_review", lambda *a: self.handed.append(a)),
                                (continuity, "model_unavailable", lambda e, m="": "")):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)
        store.state["threads"]["T1"] = {"title": "x", "goal": "y", "cwd": str(TMP), "engine": "claude", "ccid": "",
                                        "status": "working", "run": "idle", "options": []}
        self.review = {"title": "x", "goal": "y", "cwd": str(TMP), "engine": "claude", "ccid": "", "status": "working",
                       "run": "running", "options": [], "kind": "review", "reviewOf": "T1", "reviewKind": "quality",
                       "reviewLevel": "deep", "cloud": True, "cloudProvider": "claude"}
        store.state["threads"]["T2"] = self.review
        self.msg = {"id": "m1", "thread": "T2", "text": "Independent quality review of T1", "at": store.now(),
                    "state": "running", "startedAt": store.now(), "review": "quality"}
        store.state["messages"].append(self.msg)

    def launch_ends(self, why=NO_SESSION):
        runs.fail_start("T2", self.msg, why)


class LaunchWithoutSession(Base):
    def test_launch_without_session_retries_on_the_same_engine(self):
        self.launch_ends()
        self.assertEqual(self.msg["state"], "queued")
        self.assertEqual(self.started, [("T2", self.msg)])
        self.assertEqual(self.review["engine"], "claude")
        self.assertFalse(self.review.get("reviewExhausted"))
        self.assertFalse(continuity.is_out("claude"))

    def test_launch_without_session_reports_once_after_the_retries(self):
        for _ in range(reviews.LAUNCH_TRIES):
            self.assertEqual(self.msg["state"] in ("queued", "running"), True)
            self.msg["state"] = "running"
            self.launch_ends()
        self.assertEqual(len(self.started), reviews.LAUNCH_TRIES - 1)
        self.assertTrue(self.review["launchFailed"])
        self.assertFalse(self.review.get("reviewExhausted"))
        reviews.review_handback("T2", self.review, self.msg)
        reviews.review_handback("T2", self.review, self.msg)
        events = [e for e in store.state.get("restEvents") or [] if e["thread"] == "T2"]
        self.assertEqual(len(events), 1)
        self.assertNotIn("engines exhausted", str(events))
        self.assertIn("could not start a cloud session", self.review["handoff"]["item"])


class EnginesExhausted(Base):
    def test_every_engine_out_is_still_engines_exhausted(self):
        self.review.update(cloud=False, engine="claude")
        self.msg.update(state="failed", answer="You've hit your 5-hour limit · resets 4:30am (Europe/Berlin)",
                        limit="4:30am")
        moved = reviews.engine_fallback("T2", self.review, self.msg, {"engine": "claude", "kind": "limit", "when": "", "until": ""}, "claude")
        self.assertFalse(moved)
        self.assertTrue(self.review.get("reviewExhausted"))
        self.assertFalse(self.review.get("launchFailed"))
        reviews.review_handback("T2", self.review, self.msg)
        self.assertIn("All reviewer engines failed", self.review["handoff"]["item"])


if __name__ == "__main__":
    unittest.main()
