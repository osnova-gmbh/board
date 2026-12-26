"""Waits that can no longer fire by themselves (board/startwhen.py stalled): a start_when or a waitFor wait whose
condition nothing is going to make true is told once, with its reason, to the orchestrator (a waiting thread's
"can't start" event) or to the waiting thread itself (its wake), instead of waiting on. Each case is rebuilt from the
waits of 22 Dec that sat for hours or days:

  a PR wait on a repository that runs no checks on it and has no merge rule
  a merge wait whose checks are red
  a goal_reached wait on a thread that sits idle while its own PR was closed, or merged by another route
  a date wait for a PR that has already merged

A wait that can still fire is left as it is, and a stalled one still fires when its condition comes true after all.
Run:  python -I tests/test_start_when_dead_waits.py
"""
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-deadwaits-test-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import agents, config, decider, decisions, events, policy, runs, startwhen, store, summaries, waits, web
assert config.DATA == TMP / "data", "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None
agents.agents_engine = lambda: "codex"

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)
PR = "acme/app#20"
LATER = startwhen.NO_CHECKS_AFTER + startwhen.PR_EVERY + 1


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


def future(days=3):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + days * 86400))


def orch_call(path, body):
    return _post(path, {"via": "typed", **body}, cookie=False, agent="ORCH")


class Base(unittest.TestCase):
    def setUp(self):
        data = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        self.addCleanup(setattr, config, "STATE_FILE", config.STATE_FILE)
        config.STATE_FILE = data / "state.json"
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        decisions._engine_busy.clear()
        events.events_box()["pending"] = []
        if store.DECISIONS_LOG.exists():
            store.DECISIONS_LOG.unlink()
        self.started, self.prs = [], {}
        self.addCleanup(setattr, policy, "FORCED", policy.FORCED)
        policy.FORCED = {"preset": "balanced", "repo_rules": []}
        policy._cache.clear()
        self.addCleanup(policy._cache.clear)
        for mod, name, fake in ((runs, "start_run", lambda tid, msg: self.started.append((tid, msg["text"]))),
                                (summaries, "summarize", lambda msg: None),
                                (store, "save_and_push", lambda *a, **k: None),
                                (startwhen, "pr_info", lambda pr: self.prs.get(pr)),
                                (startwhen, "run_info", lambda run: None),
                                (startwhen, "PR_BACKGROUND", False)):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)
        for tid in ("T02", "T137", "ORCH"):
            store.state["threads"][tid] = {"id": tid, "title": "demo " + tid, "goal": "g", "cwd": str(TMP),
                                           "driver": "board", "status": "need", "run": "idle", "options": [],
                                           "needs": "", "done": "", "updated": stamp()}

    def pr(self, ref, state="OPEN", checks="pending", nochecks=False):
        self.prs[ref] = {"state": state, "checks": checks, "nochecks": nochecks}

    def new(self, start_when, first="do the next phase", **kw):
        body = {"title": "phase 2", "goal": "phase 2 done", "cwd": str(TMP), "first_message": first,
                "start_when": start_when, **kw}
        code, out = orch_call("/api/threads/new", body)
        self.assertEqual(code, 200, out)
        return out["thread"]

    def sw(self, tid):
        return store.state["threads"][tid].get("startWhen") or {}

    def told(self, tid):
        return [e for e in events.events_box()["pending"] if e["thread"] == tid and e["decision"] == "blocked"]

    def kinds(self, tid):
        return [d["decision"] for d in store.recent_decisions(tid, n=999)]

    def assert_told_once(self, tid, why, now):
        for k in range(4):                           # later rounds say nothing new
            startwhen.due(now + k * startwhen.PR_EVERY)
        self.assertIn(why, self.sw(tid).get("blocked", ""))
        self.assertTrue(store.state["threads"][tid]["needs"].startswith("blocked: "))
        self.assertEqual(len(self.told(tid)), 1)
        self.assertIn(why, self.told(tid)[0]["line"])
        self.assertEqual(self.kinds(tid).count("start-when-blocked"), 1)
        self.assertEqual(self.started, [])

    def assert_untouched(self, tid):
        self.assertNotIn("blocked", self.sw(tid))
        self.assertEqual(self.told(tid), [])
        self.assertEqual(store.state["threads"][tid]["needs"], "")


class PrWithoutChecks(Base):
    """T1990: a merge wait on a repository with no PR checks and no merge rule."""

    def test_no_checks_and_no_merge_rule_is_told_once(self):
        tid = self.new([{"pr": PR}])
        self.pr(PR, nochecks=True)
        now = time.time()
        startwhen.due(now)
        self.assert_untouched(tid)                    # checks may just not have started yet
        self.assert_told_once(tid, f"PR {PR} has no checks and its repository has no merge rule", now + LATER)

    def test_a_merge_rule_keeps_it_waiting(self):
        policy.FORCED = {"preset": "balanced", "repo_rules": [{"repo": "acme/app", "allow": ["admin-merge"]}]}
        policy._cache.clear()
        tid = self.new([{"pr": PR}])
        self.pr(PR, nochecks=True)
        now = time.time()
        startwhen.due(now)
        startwhen.due(now + LATER)
        self.assert_untouched(tid)

    def test_a_green_wait_with_no_checks(self):
        tid = self.new([{"pr": PR, "is": "green"}])
        self.pr(PR, nochecks=True)
        now = time.time()
        startwhen.due(now)
        self.assert_told_once(tid, f"PR {PR} has no checks at all", now + LATER)

    def test_checks_that_show_up_lift_it_and_it_still_fires(self):
        tid = self.new([{"pr": PR}])
        self.pr(PR, nochecks=True)
        now = time.time()
        startwhen.due(now)
        startwhen.due(now + LATER)
        self.assertIn("blocked", self.sw(tid))
        self.pr(PR, checks="pending")
        startwhen.due(now + LATER + startwhen.PR_EVERY + 1)
        self.assert_untouched(tid)
        self.pr(PR, state="MERGED", checks="green")
        startwhen.due(now + LATER + 2 * startwhen.PR_EVERY + 2)
        self.assertEqual([t for t, _ in self.started], [tid])

    def test_pending_checks_are_untouched(self):
        tid = self.new([{"pr": PR}])
        self.pr(PR, checks="pending")
        now = time.time()
        for k in range(5):
            startwhen.due(now + k * LATER)
        self.assert_untouched(tid)


class RedMergeWait(Base):
    """T1953: a merge wait whose required check is red."""

    def test_red_checks_are_told_once(self):
        tid = self.new([{"pr": PR}])
        self.pr(PR, checks="failed")
        self.assert_told_once(tid, f"PR {PR} has red checks", time.time())

    def test_a_branch_with_discard_is_told_not_discarded(self):
        tid = self.new([{"pr": PR}], otherwise="discard")
        self.pr(PR, checks="failed")
        startwhen.due(time.time())
        t = store.state["threads"][tid]
        self.assertFalse(t.get("discarded"))
        self.assertTrue(self.sw(tid).get("stall"))
        self.assertEqual(len(self.told(tid)), 1)

    def test_green_again_lifts_it(self):
        tid = self.new([{"pr": PR}])
        self.pr(PR, checks="failed")
        now = time.time()
        startwhen.due(now)
        self.pr(PR, checks="green")
        startwhen.due(now + startwhen.PR_EVERY + 1)
        self.assert_untouched(tid)

    def test_waits_that_red_checks_make_true_are_untouched(self):
        failed = self.new([{"pr": PR, "is": "failed"}])
        closed = self.new([{"pr": PR, "is": "closed"}])
        self.pr(PR, checks="failed")
        startwhen.due(time.time())
        self.assertEqual([t for t, _ in self.started], [failed])
        self.assert_untouched(closed)

    def test_a_waiting_thread_is_woken_once_with_the_reason(self):
        code, out = orch_call("/api/threads/wait", {"thread": "T137", "until": [{"pr": PR}],
                                                     "then": "Check the result and report."})
        self.assertEqual(code, 200, out)
        self.pr(PR, checks="failed")
        now = time.time()
        for k in range(3):
            waits.due(now + k * startwhen.PR_EVERY)
        woke = [text for t, text in self.started if t == "T137"]
        self.assertEqual(len(woke), 1, self.started)
        self.assertIn("can no longer happen", woke[0])
        self.assertIn(f"PR {PR} has red checks", woke[0])
        self.assertNotIn("waitFor", store.state["threads"]["T137"])


class ThreadThatWontReport(Base):
    """T10 and T1830: a goal_reached wait on a thread that was closed, or whose work landed by another route."""

    def idle_with_pr(self, state, ago=startwhen.IDLE_AFTER + 60):
        o = store.state["threads"]["T02"]
        o["pr"] = {"ref": "acme/app#7", "state": state, "verified": True}
        o["updated"] = stamp(ago)

    def test_its_pr_closed_and_it_is_idle(self):
        tid = self.new([{"thread": "T02", "is": "goal_reached"}])
        self.idle_with_pr("CLOSED")
        self.assert_told_once(tid, "T02's PR acme/app#7 was closed without a merge", time.time())

    def test_its_work_landed_by_another_route(self):
        tid = self.new([{"thread": "T02", "is": "goal_reached"}])
        self.idle_with_pr("MERGED")
        self.assert_told_once(tid, "T02's work landed (PR acme/app#7 merged)", time.time())

    def test_a_thread_still_at_work_is_untouched(self):
        tid = self.new([{"thread": "T02", "is": "goal_reached"}])
        self.idle_with_pr("MERGED", ago=60)          # just changed: the board may still reconcile it
        startwhen.due()
        self.assert_untouched(tid)
        self.idle_with_pr("MERGED")
        store.state["threads"]["T02"]["run"] = "running"
        startwhen.due()
        self.assert_untouched(tid)

    def test_a_late_goal_reached_still_starts_it(self):
        tid = self.new([{"thread": "T02", "is": "goal_reached"}])
        self.idle_with_pr("MERGED")
        startwhen.due()
        self.assertIn("blocked", self.sw(tid))
        store.state["threads"]["T02"]["claimsDone"] = True
        startwhen.due()
        self.assertEqual([t for t, _ in self.started], [tid])

    def test_a_chain_below_is_told_where_it_began(self):
        mid = self.new([{"thread": "T02", "is": "goal_reached"}])
        low = self.new([{"thread": mid}])
        self.idle_with_pr("CLOSED")
        startwhen.due()
        startwhen.due()
        self.assertIn(startwhen.UPSTREAM, self.sw(low).get("blocked", ""))
        self.assertEqual(len(self.told(mid)), 1)
        self.assertEqual(self.told(low), [])


class DateForMergedPr(Base):
    """T2035: a date wait for a PR that has already merged."""

    def test_a_waiting_thread_is_told_once(self):
        tid = self.new([{"at": future()}], first=f"After the freeze, merge {PR} and report.")
        self.pr(PR, state="MERGED", checks="green")
        self.assert_told_once(tid, f"PR {PR}, which this date wait is for, has already merged", time.time())

    def test_an_open_pr_keeps_it_waiting(self):
        tid = self.new([{"at": future()}], first=f"After the freeze, merge {PR} and report.")
        self.pr(PR, state="OPEN", checks="green")
        now = time.time()
        for k in range(3):
            startwhen.due(now + k * startwhen.PR_EVERY)
        self.assert_untouched(tid)

    def test_a_date_that_names_no_single_pr_is_untouched(self):
        tid = self.new([{"at": future()}], first="After the freeze, look at acme/app#20 and acme/app#21.")
        self.pr(PR, state="MERGED")
        self.pr("acme/app#21", state="MERGED")
        startwhen.due()
        self.assert_untouched(tid)

    def test_a_wait_for_is_woken_once(self):
        code, out = orch_call("/api/threads/wait", {"thread": "T137", "until": [{"at": future()}],
                                                     "then": f"Re-check {PR} after the release and report."})
        self.assertEqual(code, 200, out)
        self.pr(PR, state="MERGED", checks="green")
        now = time.time()
        for k in range(3):
            waits.due(now + k * startwhen.PR_EVERY)
        woke = [text for t, text in self.started if t == "T137"]
        self.assertEqual(len(woke), 1, self.started)
        self.assertIn(f"PR {PR}, which this date wait is for, has already merged", woke[0])


if __name__ == "__main__":
    unittest.main()
