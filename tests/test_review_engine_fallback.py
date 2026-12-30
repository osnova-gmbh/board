"""A review that ends without a verdict because its engine failed (usage limit, sign-in, crash, empty output) starts
again on another engine, Claude first, and is not counted against the review limit; a usage limit marks the engine out
for reviews until its reset. Replays a real Codex review that stopped within seconds at its usage limit
(tests/fixtures/continuity/codex-review-limit-run.jsonl, names stripped), with continuity switched off as on the board.
No engine is ever run here.
Run:  python -I tests\\test_review_engine_fallback.py
"""
import json
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-review-fallback-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import agents, config, continuity, decider, decisions, ownbranches, reviewgate, reviews, runs, store, summaries
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None
FIXTURE = HERE / "tests" / "fixtures" / "continuity" / "codex-review-limit-run.jsonl"
CLAUDE_LIMIT = "You've hit your 5-hour limit Â· resets 4:30am (Europe/Berlin)"


class Base(unittest.TestCase):
    def setUp(self):
        store.state["threads"], store.state["messages"], store.state["accounts"] = {}, [], {}
        self.addCleanup(setattr, runs, "tail", runs.tail)
        self.started, self.handed, self.cfg = [], [], {}
        self.missing = {"pi", "antigravity"}                    # this PC has Claude and Codex
        for mod, name, fake in ((runs, "start_run", lambda tid, msg: self.started.append((tid, msg))),
                                (decisions, "decide_next", lambda *a: None),
                                (summaries, "summarize", lambda msg: None),
                                (agents, "engine_missing", lambda e: "gone" if e in self.missing else ""),
                                (ownbranches, "of", lambda tid: frozenset()),
                                (reviews, "deliver_review", lambda *a: self.handed.append(a)),
                                (continuity, "model_unavailable", lambda e, m="": ""),
                                (config, "setting", lambda name, default=None: self.cfg.get(name, default))):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)
        self.work = self.thread("T1", engine="claude", gateStarts=2)
        self.review = self.thread("T2", engine="codex", kind="review", reviewOf="T1", reviewKind="quality",
                                  reviewLevel="deep", model="gpt-6-model", effort="high")
        self.msg = self.message("T2", review="quality")

    def thread(self, tid, **kw):
        t = {"title": "x", "goal": "y", "cwd": str(TMP), "engine": "claude", "ccid": "", "status": "working",
             "run": "running", "options": [], **kw}
        store.state["threads"][tid] = t
        return t

    def message(self, tid, **kw):
        m = {"id": f"m{len(store.state['messages'])}", "thread": tid, "text": "Independent quality review of T1",
             "at": store.now(), "state": "running", "startedAt": store.now(), **kw}
        store.state["messages"].append(m)
        return m

    def ends(self, lines, msg=None, tid="T2"):
        """The review's run ends with these log lines."""
        runs.tail = lambda path, pid: iter(lines)
        store.procs[tid] = object()
        log = TMP / f"{tid}-run.jsonl"
        log.write_text("\n".join(lines) + "\n", encoding="utf-8")
        store.state["threads"][tid]["log"] = str(log)
        runs.read_run(tid, msg or self.msg, 0, log)

    def ends_in_codex_limit(self):
        self.ends(FIXTURE.read_text(encoding="utf-8").splitlines())

    def claude_error(self, text):
        self.ends([json.dumps({"type": "result", "result": text, "is_error": True})])

    def ends_after_a_crash(self):
        self.ends([json.dumps({"type": "system", "subtype": "init"})])


class Replay(Base):
    def test_a_review_at_codex_usage_limit_starts_again_on_claude(self):
        self.ends_in_codex_limit()
        self.assertEqual(self.review["engine"], "claude")
        self.assertEqual(self.msg["state"], "queued")
        self.assertEqual(self.started, [("T2", self.msg)])
        self.assertEqual(self.handed, [])                      # nothing went back to T1: no verdict, no "broke off"
        self.assertFalse(self.review.get("reviewDone"))
        self.assertTrue(reviews.CLAUDE_MODEL.match(self.review["model"]) or self.review["model"] == "")
        self.assertEqual(self.work["gateStarts"], 2)           # the review is still the same one

    def test_it_logged_why(self):
        self.ends_in_codex_limit()
        d = [x for x in store.recent_decisions("T1", n=50) if x["decision"] == "review-engine-fallback"]
        self.assertEqual((d[-1]["from"], d[-1]["to"], d[-1]["kind"]), ("codex", "claude", "limit"))

    def test_the_usage_limit_marks_codex_out_until_its_reset(self):
        self.assertFalse(continuity.is_out("codex"))
        self.ends_in_codex_limit()
        self.assertTrue(continuity.is_out("codex"))
        self.assertTrue(store.state["accounts"]["codex"]["until"].startswith("2027-01-0"))     # "Jan 3rd, 2027"
        self.assertEqual(store.state.get("restEvents") or [], [])      # no "its threads move" event for a review

    def test_the_next_review_of_the_thread_does_not_start_on_the_engine_that_is_out(self):
        self.cfg["review_engine"] = "codex"
        self.assertEqual(reviews.reviewer_engine(self.work), "codex")     # (the reviewed work is Claude's)
        self.ends_in_codex_limit()
        self.assertEqual(reviews.reviewer_engine(self.work), "claude")
        self.work["engine"] = "codex"                                     # codex work, claude review: as ever
        self.assertEqual(reviews.reviewer_engine(self.work), "claude")

    def test_codex_is_back_after_its_reset(self):
        self.ends_in_codex_limit()
        store.state["accounts"]["codex"]["until"] = "2020-01-01T00:00:00Z"
        self.assertTrue(reviews.review_ready("codex"))

    def test_the_review_runs_on_the_same_request(self):
        self.ends_in_codex_limit()
        self.assertEqual((self.msg["review"], self.msg["text"]), ("quality", "Independent quality review of T1"))
        self.assertTrue(self.msg.get("now"))


class OtherEnding(Base):
    def assert_retried(self):
        self.assertEqual(self.started, [("T2", self.msg)])
        self.assertEqual(set(store.state["threads"]), {"T1", "T2"})
        self.assertEqual(self.review["engine"], "claude")
        self.assertEqual(self.msg["state"], "queued")
        self.assertNotIn("stalled", self.msg)
        self.assertEqual(self.handed, [])

    def test_retry_rotates_from_failed_engine_in_owner_order(self):
        self.missing.remove("antigravity")
        self.work["engine"] = "antigravity"
        self.cfg["continuity"] = {"enabled": True, "order": {"review": ["claude", "codex", "antigravity"]}}
        self.ends_in_codex_limit()
        self.assertEqual(self.review["engine"], "antigravity")
        self.assertEqual(self.started, [("T2", self.msg)])

    def test_silence_does_not_poison_next_engine(self):
        self.msg["stalled"] = 30
        self.ends_after_a_crash()
        self.assert_retried()
        self.ends([json.dumps({"type": "result", "result": "VERDICT: approve"})])
        self.assertEqual(self.handed[0][3]["verdict"], "approve")

    def test_access_denied_reported_as_answer(self):
        self.ends([json.dumps({"type": "result", "result": "[WinError 5] Access is denied"})])
        self.assert_retried()

    def test_environment_limit_reported_as_answer(self):
        self.review["engine"] = "antigravity"
        self.missing.add("codex")
        self.ends([json.dumps({"type": "result", "result": "Antigravity Remote Agents reached its running-environment limit"})])
        self.assert_retried()
        self.assertFalse(continuity.is_out("antigravity"))       # the cloud VM lane's cap, never the account's

    def test_a_crash_with_no_output_starts_again_on_claude(self):
        self.ends_after_a_crash()
        self.assertEqual((self.review["engine"], self.msg["state"]), ("claude", "queued"))
        self.assertFalse(continuity.is_out("codex"))            # a crash says nothing about the account

    def test_an_empty_answer_starts_again(self):
        self.ends([json.dumps({"type": "result", "result": "", "is_error": False})])
        self.assertEqual((self.review["engine"], self.msg["state"]), ("claude", "queued"))

    def test_a_sign_in_that_failed_marks_the_engine_out_and_moves_on(self):
        self.ends(['{"type":"error","message":"Please run codex login"}',
                   '{"type":"turn.failed","error":{"message":"Please run codex login"}}'])
        self.assertEqual(self.review["engine"], "claude")
        self.assertTrue(continuity.is_out("codex"))

    def test_a_review_that_answered_goes_back_as_before(self):
        self.ends([json.dumps({"type": "result", "is_error": False,
                               "result": "No findings.\nVERDICT: ok\nMUST FIX: nothing\nSHOULD FIX: nothing"})])
        self.assertEqual(self.review["engine"], "codex")
        self.assertEqual(len(self.handed), 1)
        self.assertFalse(self.handed[0][5])

    def test_a_run_the_user_stopped_is_not_an_engine_error(self):
        self.msg["state"] = "stopped"
        self.ends_after_a_crash()
        self.assertEqual(self.review["engine"], "codex")
        self.assertEqual(len(self.handed), 1)

    def test_with_continuity_on_its_own_order_moves_it_once(self):
        self.cfg["continuity"] = {"enabled": True, "order": {"review": ["claude", "codex"]}, "wait_minutes": 0}
        self.ends_in_codex_limit()
        self.assertEqual((self.review["engine"], self.msg["state"]), ("claude", "queued"))
        self.assertEqual(self.started, [("T2", self.msg)])


class NoEngineLeft(Base):
    def test_when_the_second_engine_fails_too_it_goes_back_as_broke_off(self):
        self.ends_in_codex_limit()
        self.review["run"] = "running"
        self.ends([json.dumps({"type": "result", "result": CLAUDE_LIMIT, "is_error": True})], self.msg)
        self.assertEqual(len(self.handed), 1)
        self.assertTrue(self.handed[0][5])                      # failed
        self.assertEqual(self.started, [("T2", self.msg)])      # only the first retry started a run
        self.assertTrue(continuity.is_out("claude") and continuity.is_out("codex"))

    def test_no_engine_to_move_to_goes_back_at_once(self):
        self.missing.add("claude")
        self.ends_in_codex_limit()
        self.assertEqual((len(self.handed), self.started), (1, []))
        self.assertEqual(self.review["status"], "need")
        self.assertFalse(self.review["reviewDone"])

    def test_one_engine_is_not_tried_twice_for_one_review(self):
        self.ends_after_a_crash()                               # codex -> claude
        self.review["run"] = "running"
        self.assertEqual(self.review["engine"], "claude")
        self.ends_after_a_crash()                               # codex and claude both tried: back, no endless loop
        self.assertEqual((self.review["engine"], len(self.handed)), ("claude", 1))


class ReviewLimit(unittest.TestCase):
    """deliver_review is the real one here (Base replaces it)."""

    def setUp(self):
        store.state["threads"], store.state["messages"] = {}, []
        for name, fake in (("decide_next", lambda *a: None),):
            self.addCleanup(setattr, decisions, name, getattr(decisions, name))
            setattr(decisions, name, fake)
        self.work = {"title": "x", "goal": "y", "cwd": str(TMP), "engine": "claude", "status": "working", "run": "idle",
                     "options": [], "gateStarts": 3, "waitingReview": "T2"}
        self.rv = {"kind": "review", "reviewOf": "T1", "reviewKind": "quality", "reviewLevel": "deep", "cwd": str(TMP),
                   "options": []}
        store.state["threads"].update({"T1": self.work, "T2": self.rv})
        store.state["messages"] += [{"id": "m1", "thread": "T1", "state": "answered", "reviewThread": "T2", "text": "r"},
                                    {"id": "m2", "thread": "T2", "state": "failed", "text": "r", "review": "quality"}]

    def test_a_review_that_broke_off_is_not_counted(self):
        store.state["messages"][-1]["limit"] = "4:30am"          # an engine reason (a usage limit): not the review's fault
        reviews.deliver_review("T1", "T2", "quality", {}, "", True)
        self.assertEqual(reviewgate.starts(self.work), 2)

    def test_a_review_with_a_verdict_is_counted(self):
        reviews.deliver_review("T1", "T2", "quality", {"verdict": "ok", "must_fix": "nothing"}, "fine", False)
        self.assertEqual(reviewgate.starts(self.work), 3)

    def test_a_review_the_user_stopped_is_counted(self):
        store.state["messages"][-1]["state"] = "stopped"
        reviews.deliver_review("T1", "T2", "quality", {}, "", True)
        self.assertEqual(reviewgate.starts(self.work), 3)

    def test_reviews_that_keep_breaking_off_still_end_at_the_limit(self):
        store.state["messages"][-1]["limit"] = "4:30am"
        for _ in range(reviews.MAX_BROKEN + 3):
            self.work["gateStarts"] = 3
            reviews.deliver_review("T1", "T2", "quality", {}, "", True)
        self.assertEqual(self.work["reviewsBroken"], reviews.MAX_BROKEN)
        self.assertEqual(reviewgate.starts(self.work), 3)

    def test_a_broken_off_review_is_logged_as_failed_not_as_a_start(self):
        store.state["messages"][-1]["limit"] = "4:30am"
        reviews.deliver_review("T1", "T2", "quality", {}, "", True)
        d = [x for x in store.recent_decisions("T1", n=50) if x["decision"] == "review-result"]
        self.assertTrue(d[-1]["failed"])
        self.assertEqual(d[-1]["verdict"], "")


if __name__ == "__main__":
    unittest.main()
