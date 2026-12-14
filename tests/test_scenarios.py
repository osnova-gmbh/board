"""Scenarios, not rules: the real decision machinery run for many steps against an agent that keeps doing the same thing,
and the bound each loop must stay under (finding M3 of the architecture review). The rules are tested one by one in the
other files; the loops that cost money and attention live between them. A loop whose bound the board does not hold yet is
an expected failure named after its finding: when the fix lands, the run reports an unexpected success and the mark goes
(none is open now; the scenario ends when the thread rests, as the board does).
Run:  python -I tests\\test_scenarios.py
"""
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-scenarios-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, decider, decisions, policy, reviewgate, runs, steps, store, summaries, textrules
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None

HANDS_OFF = {"preset": "hands-off", "production_names": ["invoice processor"]}


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


class Base(unittest.TestCase):
    def setUp(self):
        policy.FORCED = dict(HANDS_OFF)
        self.addCleanup(setattr, policy, "FORCED", None)
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        decisions._engine_busy.clear()
        decisions._again.clear()
        steps._count.clear()
        if store.DECISIONS_LOG.exists():
            store.DECISIONS_LOG.unlink()
        self.started, self.engine_calls = [], []
        self.addCleanup(setattr, runs, "start_run", runs.start_run)
        self.addCleanup(setattr, summaries, "summarize", summaries.summarize)
        self.addCleanup(setattr, decider, "ENGINE", decider.ENGINE)
        self.addCleanup(setattr, config, "SLEEP", config.SLEEP)
        self.addCleanup(setattr, decider, "git_facts", decider.git_facts)
        decider.git_facts = lambda cwd: ""         # the engine prompt's git facts: two seconds of subprocesses a decision
        runs.start_run = lambda tid, msg: self.started.append(msg)
        summaries.summarize = lambda msg: None
        decider.ENGINE = self.fake_engine
        config.SLEEP = lambda s: None
        store.state["threads"]["T1"] = {"id": "T1", "title": "demo", "goal": "merge the fix", "cwd": str(TMP), "driver": "board",
                                        "status": "need", "run": "idle", "options": [], "needs": "", "runId": "r1"}
        self.t = store.state["threads"]["T1"]
        self.reply = ""

    def fake_engine(self, prompt, cwd):
        self.engine_calls.append(prompt)
        return self.reply, {"secs": 0.1, "cost_usd": 0.01}


class AgentThatKeepsPolling(Base):
    """An agent that ends every run with "the PR's checks are still running", for 44 runs. The engine says "poll again"
    each time (11 Dec: one thread got 29 such continues in 38 minutes, then 21 more after the PR was merged)."""
    RUNS = 44

    def run_scenario(self):
        for i in range(self.RUNS):
            answer = (f"Polled the PR's checks again (poll {i}).\nDONE: the checks are still running at poll {i}\n"
                      f"LEFT: wait for the checks\nNEEDS YOU: nothing\nGOAL REACHED: no\nCHECKPOINT: none")
            msg = {"id": f"m{i}", "thread": "T1", "text": f"go {i}", "at": stamp(3000 - i), "state": "answered",
                   "answer": answer, "startedAt": stamp(3000 - i), "answeredAt": stamp(2990 - i), "cost": 0.1}
            store.state["messages"].append(msg)
            self.reply = (f"DECISION: continue\nREASON: the PR's checks are still running\n"
                          f"MESSAGE: Poll the PR's checks again and report ({i}).")
            self.t["deciding"] = True
            decisions.decide_next("T1", msg, textrules.parse_summary(answer))
            last = store.recent_decisions("T1", n=1)
            if last and last[0].get("decision") == "rest":
                break       # the thread rests (20 minutes, within the hour); the board goes on by itself at free_at
            for m in store.state["messages"]:       # the order went out and its run is over: the next report follows
                if m.get("state") in ("queued", "running"):
                    m["state"] = "answered"
        return len(self.started)

    def test_the_loop_is_stopped_by_the_boards_own_brake_at_its_limit(self):
        sent = self.run_scenario()
        self.assertLessEqual(sent, brakes_streak_limit(), "no run of continues is longer than the brake's limit")
        self.assertLess(sent, self.RUNS, "the brake stops it before the last run")

    def test_H3_the_loop_stops_after_ten_continues_in_an_hour(self):
        # finding H3: the continue streak limit is 10 (the wait on the checks is tested in test_waits.py)
        self.assertLessEqual(self.run_scenario(), 10)


class TheStreakAfterARest(Base):
    def test_continues_made_in_the_rests_own_second_are_not_counted_again(self):
        from board import brakes
        at = "2026-12-13T10:00:00Z"                  # stamps are whole seconds: all of these share one
        decs = [{"decision": "continue", "at": at} for _ in range(10)]
        self.assertEqual(len(brakes.streak_decisions("T1", [], decs)), 10)
        decs.append({"decision": "rest", "rest": "brake", "reason": "brake: 10 automatic continues in a row (limit 10)", "at": at})
        self.assertEqual(brakes.streak_decisions("T1", [], decs), [])
        decs += [{"decision": "continue", "at": at}] * 3
        self.assertEqual(len(brakes.streak_decisions("T1", [], decs)), 3)

    def test_a_rest_on_another_ground_does_not_end_the_streak(self):
        from board import brakes
        at = "2026-12-13T10:00:00Z"
        decs = [{"decision": "continue", "at": at}] * 4 + [{"decision": "rest", "rest": "engine", "reason": "no answer", "at": at}]
        self.assertEqual(len(brakes.streak_decisions("T1", [], decs)), 4)


def brakes_streak_limit() -> int:
    return min(int(policy.limit("continues_without_you")), int(policy.limit("decisions_per_hour")))


class ReviewsThatFindOnlyShouldFix(Base):
    """A reviewer that finds only should-fix items every time, a thread that fixes them, and a diff that changes with every
    fix (11 Dec: six reviews in 80 minutes, three security reviews of one head within five minutes)."""

    def test_the_gate_starts_at_most_three_reviews_however_often_the_work_changes(self):
        self.t["cwd"] = str(TMP)
        starts = 0
        for i in range(12):
            msg = {"id": f"m{i}", "thread": "T1", "text": "go", "at": stamp(600 - i), "state": "answered",
                   "answer": "Fixed it; 12 tests pass.\nDONE: fixed\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes",
                   "answeredAt": stamp(590 - i)}
            store.state["messages"].append(msg)
            orig = reviewgate.work_of
            reviewgate.work_of = lambda tid, t, i=i: {"files": 6, "lines": 300 + 5 * i, "paths": ["auth.py"], "added": "",
                                                     "sig": f"s{i}", "where": str(TMP)}
            try:
                g = reviewgate.gate("T1", self.t)
                if g.get("review"):
                    reviewgate.started(self.t, g["review"])
                    starts += 1
                    reviewgate.record("T1", self.t, g["review"], "concerns", "nothing", reviewgate.snapshot("T1", self.t))
            finally:
                reviewgate.work_of = orig
        self.assertLessEqual(starts, reviewgate.MAX_REVIEWS)
        self.assertGreater(starts, 0)


if __name__ == "__main__":
    unittest.main()
