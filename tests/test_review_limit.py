"""The review limit (board/reviewgate.py): after MAX_REVIEWS gated reviews of a thread (all kinds, counted on starts),
the board stops the thread and hands it to the orchestrator. The orchestrator's decision (POST
/api/threads/review-limit: accept / fix / change) clears the stop and is logged; so does the thread's next finished
report after an orchestrator message. Replays 12 Dec: the orchestrator answered "accept as it is" and "close" by
/api/send, the thread reported LEFT: nothing, and the board handed it over again after every report.
Run:  python -I tests\\test_review_limit.py
"""
import io
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-review-limit-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import (agents, config, decider, decisions, events, orch, policy, reviewgate, rounds, runs, store, summaries,
                   textrules, web)
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None
agents.agents_engine = lambda: "codex"
ORCH_PROMPT = (HERE / "prompts" / "orchestrator-prompt.md").read_text(encoding="utf-8")
DONE = ("Antigravity engine merged, main green.\nDONE: Antigravity engine merged, PRs #141/#142 merged; main green\n"
        "LEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes\nCHECKPOINT: quality")
SENSITIVE = {"files": 3, "lines": 55, "paths": ["board/permissions.py"], "added": "permission gate", "sig": "s1"}


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


class FakeRequest(web.H):
    def __init__(self, path, body, cookie=True, agent=""):
        raw = json.dumps(body).encode()
        self.path, self.rfile = path, io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}"}
        if cookie:
            self.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        self._who = agent
        self.out = None

    def _agent(self):
        return self._who

    def _agent_refused(self, who, what):
        pass

    def _json(self, code, obj):
        self.out = (code, obj)


def call(path, body, **kw):
    r = FakeRequest(path, body, **kw)
    r.do_POST()
    return r.out


def orch_call(path, body):
    return call(path, body, cookie=False, agent="ORCH")


class Base(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        decisions._engine_busy.clear()
        if store.DECISIONS_LOG.exists():
            store.DECISIONS_LOG.unlink()
        self.started, self.events = [], []
        self.reply = "DECISION: complete\nREASON: PRs merged and main green; the agent reports nothing left"
        for mod, name, fake in ((runs, "start_run", lambda tid, msg: self.started.append(msg)),
                                (summaries, "summarize", lambda msg: None),
                                (store, "save_and_push", lambda *a, **k: None),
                                (decider, "ENGINE", lambda prompt, cwd: (self.reply, {"secs": 0.1})),
                                (reviewgate, "diff_of", lambda cwd: dict(SENSITIVE)),
                                (events, "record_event", lambda *a, **k: self.events.append(a)),
                                (rounds, "PR_CHECK", lambda pr: ""),
                                (policy, "FORCED", {"preset": "hands-off"})):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)
        for tid in ("T1", "ORCH"):
            store.state["threads"][tid] = {"id": tid, "title": "antigravity as an engine", "goal": "g", "cwd": str(TMP),
                                           "driver": "board", "status": "need", "run": "idle", "options": [],
                                           "needs": "", "engine": "claude"}
        self.t = store.state["threads"]["T1"]
        self.t["gateRounds"] = {"security": reviewgate.MAX_ROUNDS}
        self.t["reviewOk"] = {"quality": {"work": "m0", "sig": "s0", "at": stamp(1000)}}   # its quality review passed
        store.state["messages"].append({"id": "m0", "thread": "T1", "text": "Add antigravity as an engine.",
                                        "at": stamp(900), "state": "answered", "answer": "Started.\nDONE: x\nLEFT: y"})
        store.log_decision({"thread": "T1", "decision": "review-result", "review": "security", "verdict": "concerns",
                            "must_fix": "Narrow the grant: deny hooks and config in each git folder", "passed": False})

    def answered(self, answer=DONE, **kw):
        m = {"id": f"m{len(store.state['messages'])}", "thread": "T1", "text": "go", "at": stamp(300), "state": "answered",
             "answer": answer, "startedAt": stamp(300), "answeredAt": stamp(), "cost": 0.1, **kw}
        store.state["messages"].append(m)
        return m

    def decide(self, msg):
        self.t["deciding"] = True
        return decisions.decide_next("T1", msg, textrules.parse_summary(msg["answer"]))

    def kinds(self):
        return [d["decision"] for d in store.recent_decisions("T1", n=999)]

    def stop(self):
        """The thread reports its goal reached while its security reviews are used up: the board stops it."""
        self.assertEqual(self.decide(self.answered()), "handoff")
        self.assertIn("the most the board starts by itself", self.t["handoff"]["item"])
        self.assertEqual(self.t["reviewLimit"]["kind"], "security")

    def round_items(self):
        return [x for x in rounds.attention(time.time() + 3600) if x["thread"] == "T1"]


class Stop(Base):
    def test_the_limit_hands_the_thread_to_the_orchestrator(self):
        self.stop()
        self.assertFalse(self.t.get("complete"))
        self.assertIn("/api/threads/review-limit", orch.thread_now("T1"))

    def test_without_a_decision_every_finished_report_is_handed_over_again(self):
        self.stop()
        self.assertEqual(self.decide(self.answered()), "handoff")     # a report the user wrote for: still stopped
        self.assertEqual(self.kinds().count("handoff"), 2)

    def test_the_prompt_names_the_route_and_its_decisions(self):
        self.assertIn("/api/threads/review-limit", ORCH_PROMPT)
        for word in ('"decision": "accept"', '"decision": "fix"', '"decision": "change"'):
            self.assertIn(word, ORCH_PROMPT)


class Accept(Base):
    def test_accept_clears_the_stop_and_completes(self):
        self.stop()
        code, out = orch_call("/api/threads/review-limit", {"thread": "T1", "decision": "accept",
                                                             "why": "the remaining item is hardening, tracked on its own"})
        self.assertEqual(code, 200, out)
        self.assertFalse(out["sent"])
        self.assertTrue(self.t["complete"])
        for gone in ("handoff", "parked", "reviewLimit"):
            self.assertNotIn(gone, self.t)
        self.assertIn("accept as done", self.t["needs"])
        self.assertIn("security", self.t["gateAccepted"])
        d = [x for x in store.recent_decisions("T1", n=99) if x["decision"] == "review-limit"][-1]
        self.assertEqual((d["choice"], d["kinds"], d["source"]), ("accept", ["security", "quality"], "orchestrator"))
        self.assertEqual(self.started, [])                           # nothing is sent to the thread

    def test_no_repeat_event_after_accept(self):
        self.stop()
        self.assertEqual([x["kinds"] for x in self.round_items()], [["handoff"]])
        orch_call("/api/threads/review-limit", {"thread": "T1", "decision": "accept"})
        self.assertFalse({"parked", "handoff"}.intersection(k for x in self.round_items() for k in x["kinds"]))
        n = self.kinds().count("handoff")
        self.assertEqual(self.decide(self.answered()), "complete")   # its next report: no stop, no hand-over
        self.assertEqual(self.kinds().count("handoff"), n)
        self.assertTrue(self.t["complete"])

    def test_accept_covers_every_kind_at_its_limit(self):
        self.t["gateRounds"]["quality"] = reviewgate.MAX_ROUNDS
        self.stop()
        orch_call("/api/threads/review-limit", {"thread": "T1", "decision": "accept"})
        self.assertEqual(set(self.t["gateAccepted"]), {"security", "quality"})
        self.assertEqual(self.decide(self.answered()), "complete")


class FixAndChange(Base):
    def test_fix_keeps_the_thread_working_with_one_more_review(self):
        self.stop()
        code, out = orch_call("/api/threads/review-limit", {"thread": "T1", "decision": "fix"})
        self.assertEqual(code, 200, out)
        self.assertTrue(out["sent"])
        self.assertEqual(len(self.started), 1)
        sent = self.started[0]
        self.assertIn("Narrow the grant", sent["text"])
        self.assertTrue(sent.get("by_orch"))
        self.assertEqual(reviewgate.starts(self.t), reviewgate.MAX_REVIEWS - 1)
        for gone in ("handoff", "reviewLimit"):
            self.assertNotIn(gone, self.t)
        self.assertFalse(self.t.get("complete"))
        # its fixed report: the board runs one more review, it does not stop again
        sent.update(state="answered", answer=DONE, answeredAt=stamp())
        self.assertEqual(self.decide(sent), "review")
        self.assertNotIn("reviewLimit", self.t)

    def test_fix_with_own_words(self):
        self.stop()
        orch_call("/api/threads/review-limit", {"thread": "T1", "decision": "fix", "text": "Deny config.worktree too."})
        self.assertIn("Deny config.worktree too.", self.started[0]["text"])

    def test_change_needs_the_new_task_and_starts_fresh_rounds(self):
        self.stop()
        code, out = orch_call("/api/threads/review-limit", {"thread": "T1", "decision": "change"})
        self.assertEqual(code, 400, out)
        self.assertIn("reviewLimit", self.t)
        code, out = orch_call("/api/threads/review-limit",
                              {"thread": "T1", "decision": "change", "text": "Ship the engine behind a setting, off by default."})
        self.assertEqual(code, 200, out)
        self.assertEqual(reviewgate.starts(self.t), 0)
        self.assertIn("behind a setting", self.started[0]["text"])


class AutoClear(Base):
    def test_a_finished_report_after_the_orchestrators_message_clears_the_stop(self):
        self.stop()
        code, out = orch_call("/api/send", {"thread": "T1", "text": "Accept as it is: confirm nothing is left."})
        self.assertEqual(code, 200, out)
        m = self.started[-1]
        self.assertTrue(m.get("from_orch"))
        m.update(state="answered", answer=DONE, answeredAt=stamp())
        self.assertEqual(self.decide(m), "complete")
        self.assertTrue(self.t["complete"])
        self.assertNotIn("reviewLimit", self.t)
        d = [x for x in store.recent_decisions("T1", n=99) if x["decision"] == "review-limit"][-1]
        self.assertEqual((d["choice"], d["source"]), ("accept", "orchestrator"))
        self.assertFalse({"parked", "handoff"}.intersection(k for x in self.round_items() for k in x["kinds"]))

    def test_an_unfinished_report_after_the_orchestrators_message_keeps_it_open(self):
        self.stop()
        orch_call("/api/send", {"thread": "T1", "text": "Fix the must-fix item."})
        m = self.started[-1]
        m.update(state="answered", answeredAt=stamp(),
                 answer="Working on it.\nDONE: half\nLEFT: deny config in the shared git folder\nNEEDS YOU: nothing\nGOAL REACHED: no")
        self.reply = "DECISION: continue\nREASON: the deny rule is still open\nMESSAGE: Finish the deny rule and report."
        self.assertNotEqual(self.decide(m), "complete")
        self.assertIn("reviewLimit", self.t)
        self.assertNotIn("security", self.t.get("gateAccepted") or {})

    def test_another_agents_message_does_not_clear_it(self):
        self.stop()
        call("/api/send", {"thread": "T1", "text": "Looks done to me."}, cookie=False, agent="T5")
        m = self.started[-1]
        self.assertFalse(m.get("from_orch"))
        m.update(state="answered", answer=DONE, answeredAt=stamp())
        self.assertEqual(self.decide(m), "handoff")


class Guards(Base):
    def test_only_the_orchestrator_and_the_user(self):
        self.stop()
        code, _ = call("/api/threads/review-limit", {"thread": "T1", "decision": "accept"}, cookie=False, agent="T5")
        self.assertEqual(code, 403)
        self.assertIn("reviewLimit", self.t)
        for unknown in ("", None):                    # a caller the board can't name, or can't look up
            code, _ = call("/api/threads/review-limit", {"thread": "T1", "decision": "accept"}, cookie=False, agent=unknown)
            self.assertEqual(code, 403)
            self.assertIn("reviewLimit", self.t)
        code, _ = call("/api/threads/review-limit", {"thread": "T1", "decision": "accept"})       # the user's page
        self.assertEqual(code, 200)

    def test_not_stopped_and_bad_decisions_are_refused(self):
        self.t["gateRounds"] = {}
        code, out = orch_call("/api/threads/review-limit", {"thread": "T1", "decision": "accept"})
        self.assertEqual(code, 409, out)
        self.t["gateRounds"] = {"security": reviewgate.MAX_ROUNDS}
        code, out = orch_call("/api/threads/review-limit", {"thread": "T1", "decision": "close"})
        self.assertEqual(code, 400, out)
        code, out = orch_call("/api/threads/review-limit", {"thread": "ORCH", "decision": "accept"})
        self.assertEqual(code, 400, out)


if __name__ == "__main__":
    unittest.main()
