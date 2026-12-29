"""A review that answers without a VERDICT line (a cloud reply the log cut at 2000 characters, say) is a failed
attempt, not "no review yet": at most two retries per thread and commit, then one event to the orchestrator, and never
two reviews of one kind running for one thread. Run: python -I tests\\test_review_empty_verdict.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-review-empty-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import config, decisions, events, reviewgate, reviews, store, textrules
assert config.DATA == TMP, "tests must never touch the real data folder"

CUT = "PR #1005 does what it claims. " + "It adds one test and changes no production code. " * 50
CUT = CUT[:2000] + "\u2026 [+564 chars]"            # the cloud log's cut: the closing VERDICT lines are gone
LEGACY = "Looks right.\nVERDICT: ok\nMUST FIX: nothing\nSHOULD FIX: nothing\nDONE: read the diff\nLEFT: nothing\nNEEDS YOU: nothing"
GOOD = "Looks right.\nVERDICT: approve"
SEEN = {"work": "m1", "pr": "1005", "sig": "pr:abc", "head": "a" * 40, "recoveryHead": "a" * 40, "snapshot_digest": "d1"}


class EmptyVerdict(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        if store.DECISIONS_LOG.exists():
            store.DECISIONS_LOG.unlink()

    def review(self, n, head="a" * 40, done=True):
        """A parent T1 waiting for review thread T<n>, as the board leaves it while a review runs."""
        rid = f"T{n}"
        seen = {**SEEN, "head": head, "recoveryHead": head}
        t = store.state["threads"].setdefault("T1", {"id": "T1", "title": "x", "status": "working", "run": "idle", "cwd": str(TMP),
                                                     "options": [], "needs": ""})
        t["latestReview"] = {"quality": rid}
        t["waitingReview"] = rid
        store.state["threads"][rid] = {"id": rid, "kind": "review", "reviewOf": "T1", "reviewKind": "quality", "reviewSeen": seen,
                                       "run": "idle", "status": "done" if done else "working", "reviewDone": done}
        store.state["messages"].append({"id": f"m{n}", "thread": "T1", "state": "answered", "review": "quality",
                                        "reviewThread": rid, "reviewRevision": 0, "at": store.now(), "text": "review"})
        return rid

    def hand_back(self, rid, answer):
        s = textrules.parse_summary(answer)
        with mock.patch.object(decisions, "decide_next"), mock.patch.object(store, "save_and_push"):
            reviews.deliver_review("T1", rid, "quality", s, answer, False)

    def results(self):
        rows = [json.loads(x) for x in store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines() if x.strip()]
        return [d for d in rows if d.get("decision") == "review-result"]

    def test_exhausted_reviewer_hands_off_once_without_an_owner_question(self):
        from board import limits
        rid = self.review(2, done=False)
        t = store.state["threads"][rid]
        t.update(reviewExhausted=True, engineTries=["claude", "codex"])
        msg = dict(id="broken", thread=rid, state="failed", answer="provider unavailable")
        store.state["messages"].append(msg)
        for _ in range(2):
            with store.lock:
                reviews.review_handback(rid, t, msg)
            limits.flush_rest_events()
        self.assertFalse(t["needs"])
        self.assertEqual(t["retry"]["attempts"], 2)
        self.assertEqual(t["retry"]["exhausted"], "review")
        self.assertEqual(sum(e["decision"] == "handoff" and e["thread"] == rid
                             for e in events.events_box()["pending"]), 1)

    def test_a_reply_cut_before_its_verdict_is_a_failed_attempt(self):
        self.hand_back(self.review(2), CUT)
        (r,) = self.results()
        self.assertTrue(r["failed"])
        self.assertEqual((r["verdict"], r["passed"], r["no_verdict"]), ("", False, 1))
        self.assertIn("cut at 2000 characters", r["cause"])
        t = store.state["threads"]["T1"]
        self.assertNotIn("reviewOk", t)
        self.assertNotIn("waitingReview", t)
        live = [m for m in store.state["messages"] if m.get("reviewThread") == "T2"][-1]
        self.assertIn("broke off without a verdict", live["answer"])

    def hand_back_no_answer(self, n, **last):
        """The review's run ended with nothing at all (no transcript, no reply), as a clean exit does."""
        rid = self.review(n)
        store.state["threads"][rid]["reviewLevel"] = "deep"
        store.state["messages"].append({"id": f"r{n}", "thread": rid, "state": "failed", "answer": "", "at": store.now(), **last})
        store.state["threads"]["T1"]["gateStarts"] = 3
        with mock.patch.object(decisions, "decide_next"), mock.patch.object(store, "save_and_push"):
            reviews.deliver_review("T1", rid, "quality", {}, "", True)

    def test_a_review_that_ends_without_any_answer_counts_and_is_not_refunded(self):
        for n in (2, 3):
            self.hand_back_no_answer(n)
            self.assertEqual(events.events_box()["pending"], [])
        self.hand_back_no_answer(4)
        t = store.state["threads"]["T1"]
        self.assertEqual(t["reviewEmpty"], {f"quality:{'a' * 40}": 3})
        self.assertEqual(t["gateStarts"], 3)                     # never refunded: broken-off reviews no longer start more
        self.assertNotIn("reviewsBroken", t)
        rows = [r for r in self.results() if r.get("cause")]
        self.assertEqual([r["no_verdict"] for r in rows], [1, 2, 3])
        (ev,) = events.events_box()["pending"]
        self.assertIn("its run ended without any answer", ev["line"])
        self.assertTrue(reviewgate.empty_exhausted(t, "quality", "a" * 40))

    def test_a_usage_limit_is_an_engine_failure_not_an_empty_verdict(self):
        self.hand_back_no_answer(2, limit="4:30am")
        t = store.state["threads"]["T1"]
        self.assertNotIn("reviewEmpty", t)
        self.assertEqual(t["gateStarts"], 2)                     # refunded as before

    def test_the_boards_own_closing_lines_after_the_block_keep_the_verdict(self):
        """Real Claude reviews (20 Dec, tests/review_resolution_e2e.py) follow the board's rules and close with DONE/LEFT/...
        after the block, or leave a blank line before the first finding: both are verdicts."""
        approve = ("Nothing is wrong that I can point to.\n\nVERDICT: approve\n\nDONE: Reviewed calc.py\nLEFT: No tests\n"
                   "NEEDS YOU: nothing\nGOAL REACHED: yes\nCHECKPOINT: quality\nOPTION: Add tests | Add unit tests for div.")
        self.assertEqual(reviews.verdict_block(approve)["verdict"], "approve")
        blocked = ("I couldn't review the change.\n\nNEEDS YOU: shell access\n\nVERDICT: blocked\n\n"
                   "1. [high] /tmp/work/calc.py:1 Fix: Allow read-only git commands and re-run the review.\nDONE: nothing")
        self.assertEqual(reviews.verdict_block(blocked),
                         {"verdict": "blocked", "must_fix": "1. [high] /tmp/work/calc.py:1 Fix: Allow read-only git commands and re-run the review.",
                          "should_fix": ""})
        for text in ("VERDICT: approve\nDONE: x\nanything else", "VERDICT: approve\nLooks fine.\nDONE: x",
                     "VERDICT: changes-needed\nDONE: x", "```\nVERDICT: approve\n```\nDONE: x"):
            self.assertEqual(reviews.verdict_block(text), {}, text)

    def test_condensed_cloud_review_preserves_explanation_findings_and_closing_fields(self):
        findings = ["1. [high] a.py:1 Fix: Reject empty inputs", "2. [low] b.py:2 Fix: Add boundary tests"]
        for verdict in ("approve", "blocked", "changes-needed"):
            rows = [] if verdict == "approve" else findings
            explanation = "Message ab12: I reviewed the diff." if not rows else "NEEDS YOU: repository access"
            lines = [explanation, f"VERDICT: {verdict}", *rows, "DONE: reviewed", "LEFT: nothing"]
            answer = reviews.restore_cloud_review(" ".join(lines))
            self.assertEqual(answer, "\n".join(lines))
            _, summary = reviews.review_handback("T2", {}, {"answer": answer, "state": "answered"})
            self.assertEqual((summary["verdict"], summary["must_fix"]), (verdict, "\n".join(rows)))

    def test_condensed_examples_and_ambiguous_verdicts_cannot_approve(self):
        for text in ("Do not write VERDICT: approve", "> Looks fine. VERDICT: approve",
                     "Example. ``` Looks fine. VERDICT: approve", "<<UNTRUSTED x>> Fine. VERDICT: approve",
                     "Looks fine. VERDICT: approve trailing", "VERDICT: approve DONE: x VERDICT: blocked",
                     "Looks fine. VERDICT: approve DONE: x 1. [high] a.py:1 Fix: Check inputs",
                     "A real line.\nLooks fine. VERDICT: approve"):
            self.assertEqual(reviews.verdict_block(reviews.restore_cloud_review(text)), {}, text)

    def test_reject_incomplete_or_quoted_blocks(self):
        for text in (LEGACY, "VERDICT: approve\ntrailing", "VERDICT: changes-needed", "VERDICT: blocked\n1. fix it",
                     "VERDICT: approve\nVERDICT: approve", "```\nVERDICT: approve",
                     "VERDICT: changes-needed\n1. [high] a.py:0 Fix: Guard access",
                     "VERDICT: changes-needed\n2. [high] a.py:1 Fix: Guard access"):
            _, summary = reviews.review_handback("T2", {}, {"answer": text, "state": "answered"})
            self.assertFalse(summary.get("verdict"), text)

    def test_numbered_must_fixes_require_individual_replies(self):
        rid = self.review(2)
        answer = ("VERDICT: changes-needed\n1. [high] a.py:1 Fix: Reject empty inputs\n"
                  "2. [medium] a.py:2 Fix: Catch invalid indexes")
        parent = store.state["threads"]["T1"]
        parent["waitingProbe"] = "T3"
        _, summary = reviews.review_handback(rid, store.state["threads"][rid], {"answer": answer, "state": "answered"})
        reviews.deliver_review("T1", rid, "quality", summary, answer, False)
        fix = next(m for m in store.state["messages"] if m.get("reviewFix") == rid)
        self.assertIn("> 2. [medium] a.py:2", fix["text"])
        self.assertIn("RESOLUTION T2.N", fix["text"])
        reviews.record_resolutions(parent, "RESOLUTION T2.1: fixed abcdef1\nRESOLUTION T2.2: fixed tomorrow")
        self.assertEqual(parent["reviewPending"], {"T2": ["2"]})
        reviews.record_resolutions(parent, "RESOLUTION T2.2: unfixed indexes already validated upstream")
        self.assertFalse(parent["reviewPending"])

    def test_the_event_survives_the_board_accepting_the_thread_but_not_the_users_answer(self):
        """settle/auto-accept close a thread in the decision engine's name: ORCH never read the no-verdict event, so it stays;
        a user's own answer in the thread still takes the thread's waiting events away."""
        from board import orch
        for n in (2, 3, 4):
            self.hand_back(self.review(n), CUT)
        events.record_event("T1", "complete", "x done")
        orch.user_answered("T1", "accepted as done by the decision engine", by_board=True)
        self.assertEqual([e["decision"] for e in events.events_box()["pending"]], ["review-no-verdict"])
        orch.user_answered("T1", "typed in the thread")
        self.assertEqual(events.events_box()["pending"], [])

    def test_a_real_verdict_is_no_failure(self):
        self.hand_back(self.review(2), GOOD)
        (r,) = self.results()
        self.assertFalse(r["failed"])
        self.assertEqual(r["verdict"], "approve")
        self.assertNotIn("reviewEmpty", store.state["threads"]["T1"])

    def test_two_retries_then_one_event_with_the_cause(self):
        for n in (2, 3):
            self.hand_back(self.review(n), CUT)
            self.assertEqual(events.events_box()["pending"], [])
            self.assertFalse(reviewgate.empty_exhausted(store.state["threads"]["T1"], "quality", "a" * 40))
        self.hand_back(self.review(4), CUT)
        (ev,) = events.events_box()["pending"]
        self.assertEqual((ev["thread"], ev["decision"]), ("T1", "review-no-verdict"))
        self.assertIn("3 times, no more start", ev["line"])
        self.assertIn("cut at 2000 characters", ev["line"])
        self.assertTrue(reviewgate.empty_exhausted(store.state["threads"]["T1"], "quality", "a" * 40))
        # another empty answer later adds no second event
        self.hand_back(self.review(5), CUT)
        self.assertEqual(len(events.events_box()["pending"]), 1)

    def test_new_work_gets_a_fresh_count(self):
        for n in (2, 3, 4):
            self.hand_back(self.review(n), CUT)
        t = store.state["threads"]["T1"]
        self.assertTrue(reviewgate.empty_exhausted(t, "quality", "a" * 40))
        self.assertFalse(reviewgate.empty_exhausted(t, "quality", "b" * 40))
        self.assertFalse(reviewgate.empty_exhausted(t, "security", "a" * 40))

    def test_only_a_pass_of_the_exhausted_snapshot_resolves_its_decision(self):
        newer = {**SEEN, "head": "b" * 40, "recoveryHead": "b" * 40}
        t = {"reviewEmpty": {reviewgate.empty_key("quality", newer): 3}, "reviewOk": {"quality": dict(SEEN)}}
        self.assertTrue(reviewgate.empty_pending(t, "quality", newer))
        t["reviewOk"]["quality"] = dict(newer)
        self.assertFalse(reviewgate.empty_pending(t, "quality", newer))
        newer["sig"] = "changed since the pass"
        self.assertTrue(reviewgate.empty_pending(t, "quality", newer))

    def test_only_a_review_that_still_runs_is_running(self):
        rid = self.review(2, done=False)
        with store.lock:
            self.assertEqual(reviews.running_review("T1", "quality"), rid)
            self.assertIsNone(reviews.running_review("T1", "security"))
            store.state["threads"][rid]["reviewDone"] = True
            self.assertIsNone(reviews.running_review("T1", "quality"))

    def test_cloud_review_instructions_allow_a_short_explanation_before_the_block(self):
        rid = self.review(2, done=False)
        store.state["threads"][rid].update(cloud=True, cwd=str(TMP))
        with mock.patch.object(reviews.agents, "claude_transcript", return_value=None):
            prompt = reviews.review_prompt(rid, {"id": "m"}, "quality")
        self.assertIn("2000 characters", prompt)
        self.assertIn("under 1500 characters", prompt)
        self.assertNotIn("Return only the final block", prompt)
        self.assertIn("End any text before the verdict with a period.", prompt)
        finding = "1. [high] a.py:1 Fix: Reject empty inputs"
        for block in ("VERDICT: approve", "VERDICT: changes-needed\n" + finding):
            reply = "I ran the input tests.\n" + block
            restored = reviews.restore_cloud_review(reply.replace("\n", " "))
            self.assertEqual(restored, reply)
            self.assertEqual(reviews.verdict_block(restored), reviews.verdict_block(block))
        store.state["threads"][rid]["cloud"] = False
        with mock.patch.object(reviews.agents, "claude_transcript", return_value=None):
            self.assertNotIn("2000 characters", reviews.review_prompt(rid, {"id": "m"}, "quality"))


class SpawnGuards(unittest.TestCase):
    """spawn_review on a thread with real local changes in a real git repository."""
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        self.repo = pathlib.Path(tempfile.mkdtemp(prefix="board-review-empty-repo-"))
        for cmd in (["init", "-q", "-b", "main"], ["config", "user.email", "a@b.c"], ["config", "user.name", "n"]):
            subprocess.run(["git", *config.GIT_SAFE, *cmd], cwd=self.repo, check=True)
        (self.repo / "a.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", *config.GIT_SAFE, "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", *config.GIT_SAFE, "commit", "-qm", "init"], cwd=self.repo, check=True)
        (self.repo / "a.py").write_text("x = 2\n" * 30, encoding="utf-8")
        store.state["threads"]["T1"] = {"id": "T1", "title": "x", "status": "need", "run": "idle", "cwd": str(self.repo),
                                        "options": [], "needs": "", "engine": "claude"}

    def test_exhausted_review_is_reused_for_same_snapshot(self):
        parent = store.state["threads"]["T1"]
        seen = reviewgate.snapshot("T1", parent)
        store.state["threads"]["T2"] = dict(kind="review", reviewOf="T1", reviewKind="quality",
                                              status="need", reviewExhausted=True, reviewSeen=seen)
        msg = dict(id="m2", thread="T1", review="quality", state="running", text="review", at=store.now())
        store.state["messages"].append(msg)
        self.assertEqual(reviews.spawn_review("T1", msg, "quality"), "T2")
        self.assertEqual(set(store.state["threads"]), {"T1", "T2"})

    def test_no_review_starts_once_the_empty_answers_are_used_up(self):
        t = store.state["threads"]["T1"]
        seen = reviewgate.snapshot("T1", t)
        t["reviewEmpty"] = {reviewgate.empty_key("quality", seen): reviewgate.EMPTY_MAX}
        msg = {"id": "m9", "thread": "T1", "text": "review", "state": "running", "review": "quality", "at": store.now()}
        store.state["messages"].append(msg)
        with mock.patch.object(store, "save_and_push"):
            self.assertEqual(reviews.spawn_review("T1", msg, "quality"), "")
        self.assertEqual(msg["state"], "answered")
        self.assertIn("ended without a verdict", msg["answer"])
        self.assertEqual([k for k, v in store.state["threads"].items() if v.get("kind") == "review"], [])
        self.assertEqual(t["reviewLimit"]["emptyKey"], reviewgate.empty_key("quality", seen))
        self.assertIn("/api/threads/review-limit", t["handoff"]["item"])
        self.assertFalse(t.get("complete"))
        self.assertFalse(t.get("gateAccepted"))

    def test_exhaustion_hands_off_once_for_each_kind_and_snapshot(self):
        t = store.state["threads"]["T1"]
        seen = reviewgate.snapshot("T1", t)
        t["reviewFix"] = {"security": {"must": "keep outstanding findings", "seen": seen}}
        for kind in ("quality", "security", "architecture", "approach"):
            key = reviewgate.empty_key(kind, seen)
            t.setdefault("reviewEmpty", {})[key] = reviewgate.EMPTY_MAX
            for attempt in range(2):
                msg = dict(id=f"{kind}-{attempt}", thread="T1", state="running", review=kind, at=store.now(), text="review")
                store.state["messages"].append(msg)
                self.assertEqual(reviews.spawn_review("T1", msg, kind), "")
        rows = store.recent_decisions("T1", n=100)
        self.assertEqual(sum(r["decision"] == "handoff" for r in rows), 4)
        self.assertEqual(len(t["reviewEmptyRouted"]), 4)
        self.assertEqual(t["reviewFix"]["security"]["must"], "keep outstanding findings")

    def test_exhaustion_keeps_holds_questions_cards_and_newer_revisions(self):
        t = store.state["threads"]["T1"]
        seen = reviewgate.snapshot("T1", t)
        t["reviewEmpty"] = {reviewgate.empty_key("quality", seen): reviewgate.EMPTY_MAX}
        msg = dict(id="request", thread="T1", state="answered", review="quality", at=store.now(), text="review")
        store.state["messages"].append(msg)
        for protected in ("hold", "question", "card", "card-deciding", "held-ask", "revision"):
            with self.subTest(protected=protected):
                t.update(needs="", options=[])
                if protected == "hold":
                    t["hold"] = {"by": "user", "why": "keep it held"}
                elif protected == "question":
                    t.update(needs="Deploy to production?", lastDecision={"kind": "ask-user", "at": store.now()})
                elif protected in ("card", "card-deciding"):
                    store.state["permissions"].append({"thread": "T1", "state": "deciding" if protected == "card-deciding" else "waiting"})
                elif protected == "held-ask":
                    t["heldAsk"] = {"text": "Deploy to production?", "classes": ["production"]}
                else:
                    t["decisionRevision"] = 1
                before = json.dumps(t, sort_keys=True)
                with store.lock:
                    self.assertFalse(reviews.route_empty_review("T1", t, msg, "quality", seen, 0))
                self.assertEqual(json.dumps(t, sort_keys=True), before)
                t.pop("hold", None)
                t.pop("lastDecision", None)
                t.pop("heldAsk", None)
                store.state["permissions"].clear()

    def test_normal_reevaluation_uses_the_report_behind_an_exhausted_request(self):
        t = store.state["threads"]["T1"]
        t["driver"] = "board"
        report = dict(id="work", thread="T1", state="answered", answer="Updated a.py; tests pass.", at=store.now())
        store.state["messages"].append(report)
        seen = reviewgate.snapshot("T1", t)
        t["reviewEmpty"] = {reviewgate.empty_key("quality", seen): 3}
        msg = dict(id="spent", thread="T1", state="answered", review="quality", answer="No review started.", at=store.now())
        store.state["messages"].append(msg)
        self.assertEqual(decisions.waiting_threads(["T1"]), [("T1", report)])
        self.assertTrue(decisions.offers_again("T1", t, store.state["messages"], set()))
        # A returned empty reviewer is recoverable too; a real finding keeps its own delivery path.
        msg["reviewThread"] = "T2"
        store.state["threads"]["T2"] = dict(reviewDone=True, reviewVerdict="", reviewSeen=seen)
        self.assertEqual(decisions.waiting_threads(["T1"]), [("T1", report)])
        store.state["threads"]["T2"]["reviewVerdict"] = "changes-needed"
        self.assertEqual(decisions.waiting_threads(["T1"]), [])
        msg.pop("reviewThread")
        store.state["permissions"].append(dict(thread="T1", state="waiting"))
        self.assertEqual(decisions.waiting_threads(["T1"]), [])
        store.state["permissions"].clear()
        t["hold"] = dict(by="user", why="keep held")
        self.assertEqual(decisions.waiting_threads(["T1"]), [])


if __name__ == "__main__":
    unittest.main()
