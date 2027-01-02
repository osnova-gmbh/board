"""Finished-but-open and orphaned-handoff threads are settled by the decision engine and the review rounds, not by a
separate reconciler: decisions.reconcile_complete_threads closes merged, superseded and verified complete threads (an
owner hold or an unexplained close goes to Super), refreshes idle pull requests, and never closes an open pull request;
rounds.reconcile_handoffs continues orphaned handoffs no round listed up to a cap, then escalates them to Super once.
Both run inside watchdog.check_stalled_threads, which keeps its five invariants."""
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-decision-reconcile-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import (config, db, decisions, ghcalls, multi_orch, result_cards, rounds, runs, store, super_agent,
                   threads, watchdog, web)

assert config.DATA == TMP, "tests must never touch the real data folder"

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)

NOW = time.time()


def stamp(age_s: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - age_s))


def work(tid: str, *, age_s: float = 7200, **extra):
    t = {"id": tid, "title": f"Refactor parser step {tid}", "status": "need", "run": "idle", "needs": "",
         "options": [], "updated": stamp(age_s), "cwd": str(TMP / tid), "repo": "acme/tools"}
    t.update(extra)
    return t


def merged_pr(num: int = 11) -> dict:
    return {"repo": "acme/tools", "number": num, "ref": f"acme/tools#{num}", "state": "MERGED", "verified": True}


def closed_pr(num: int) -> dict:
    return {"repo": "acme/tools", "number": num, "ref": f"acme/tools#{num}", "state": "CLOSED", "verified": True}


def super_escalations(tid: str) -> list[dict]:
    return [i for i in super_agent.get_feed(limit=100)["feed"]
            if i.get("kind") == "escalation" and i["refs"].get("thread_id") == tid]


def decisions_of(tid: str) -> list[str]:
    return [str(d.get("decision")) for d in store.recent_decisions(tid, 50)]


class Base(unittest.TestCase):
    def setUp(self):
        with store.lock:
            store.state["messages"], store.state["threads"], store.state["permissions"] = [], {}, []
            store.state["orchestrators"] = {}
            store.state["orchEvents"] = {"pending": [], "sent": []}
            store.state["superAgent"] = {}
            store.state["orchRounds"] = {}
            store.procs.clear()
        threads.ensure_orch()
        multi_orch.ensure_base()
        repo = store.board_store()
        assert isinstance(repo, db.SqliteBoardStore)
        with sqlite3.connect(repo.path) as con:
            con.execute("DELETE FROM result_cards")
            con.commit()
        ghcalls.reset()
        self.started: list[tuple[str, dict]] = []
        self._start_run, self._runner = runs.start_run, ghcalls.RUNNER
        runs.start_run = lambda tid, msg: self.started.append((tid, msg))      # no agent process is started here
        self.gh_calls: list[list[str]] = []
        ghcalls.RUNNER = self.refuse_gh
        self.auto_accept(False)

    def tearDown(self):
        runs.start_run, ghcalls.RUNNER = self._start_run, self._runner
        ghcalls.reset()

    def refuse_gh(self, args, cwd, timeout):
        self.gh_calls.append(list(args))
        return 1, "", "no GitHub in this test"

    def auto_accept(self, on: bool) -> None:
        example = json.loads((HERE / "board-settings.example.json").read_text(encoding="utf-8"))
        example["auto_accept_complete"] = on
        example["auto_accept_complete_after_minutes"] = 0
        path = TMP / f"settings-{on}.json"
        path.write_text(json.dumps(example), encoding="utf-8")
        old = config.SETTINGS_FILE
        config.SETTINGS_FILE = path
        self.addCleanup(setattr, config, "SETTINGS_FILE", old)

    def put(self, t: dict) -> None:
        with store.lock:
            store.state["threads"][t["id"]] = t

    def thread(self, tid: str) -> dict:
        with store.lock:
            return json.loads(json.dumps(store.state["threads"][tid]))

    def finish(self, **kw) -> dict:
        report: dict = {}
        decisions.reconcile_complete_threads(NOW, report=report, **kw)
        return report

    def handoffs(self, *, take: bool = True) -> list[dict]:
        continues: list[dict] = []
        with store.lock:
            rounds.reconcile_handoffs(NOW, available_cloud=frozenset(), continues=continues if take else None)
        decisions.continue_handoffs(continues)
        return continues


class MergedPullRequests(Base):
    def test_merged_pr_waiting_on_handoff_is_closed_and_its_card_settled(self):
        self.put(work("T10", pr=merged_pr(), handoff={"item": "merge done, report back"},
                      parked={"on": "orchestrator", "why": "handoff"}))
        card = result_cards.record_turn_card("T10", self.thread("T10"),
                                             {"id": "m10", "thread": "T10", "state": "answered", "answer": "Merged"})
        assert card is not None

        rep = self.finish()

        t = self.thread("T10")
        self.assertEqual(t["status"], "done")
        self.assertFalse(t["complete"])                 # a done row still marked complete would reopen at startup
        self.assertNotIn("handoff", t)
        self.assertNotIn("parked", t)
        self.assertEqual(t["outcome"], "merged")
        self.assertEqual(t["autoAccepted"]["by"], "decision-engine")
        self.assertEqual(rep["closed"], 1)
        self.assertIn("decision-engine-closed", decisions_of("T10"))
        self.assertEqual(result_cards.get_card(card["card_id"])["status"], "settled")

    def test_merged_pr_paused_by_a_soft_flow_hold_is_closed(self):
        self.put(work("T11", pr=merged_pr(12),
                      hold={"why": "waiting for CI and merge", "by": "orchestrator", "at": stamp(9000), "stop": False}))
        self.finish()
        t = self.thread("T11")
        self.assertEqual(t["status"], "done")
        self.assertNotIn("hold", t)

    def test_merge_queue_merged_thread_is_closed(self):
        self.put(work("T12", trunkQueue={"state": "merged", "ref": "acme/tools#13"}))
        self.finish()
        self.assertEqual(self.thread("T12")["status"], "done")

    def test_merged_pr_under_an_owner_hold_is_escalated_once_not_closed(self):
        self.put(work("T13", pr=merged_pr(14),
                      hold={"why": "keep until I check it", "by": "user", "at": stamp(9000), "stop": False}))
        first = self.finish()
        second = self.finish()

        t = self.thread("T13")
        self.assertNotEqual(t["status"], "done")
        self.assertEqual(t["hold"]["by"], "user")
        self.assertEqual(first["escalated"], 1)
        self.assertEqual(second["escalated"], 0)                # the same blocker is reported once
        esc = super_escalations("T13")
        self.assertEqual(len(esc), 1)
        self.assertEqual(esc[0]["severity"], "critical")
        self.assertIn("already merged", esc[0]["message"])

    def test_recent_merge_waits_for_the_grace_period(self):
        self.put(work("T14", age_s=60, pr=merged_pr(15)))
        self.finish()
        self.assertNotEqual(self.thread("T14")["status"], "done")

    def test_merged_pr_whose_report_still_names_work_left_is_not_closed(self):
        self.put(work("T15", pr=merged_pr(16), left="part two: migrate the remaining parsers"))
        self.finish()
        self.assertNotEqual(self.thread("T15")["status"], "done")


class NeverClosed(Base):
    def test_open_unmerged_pr_is_never_closed_even_when_complete_and_idle(self):
        self.auto_accept(True)
        self.put(work("T20", age_s=86400, complete=True,
                      pr={"repo": "acme/tools", "number": 21, "ref": "acme/tools#21", "state": "OPEN", "verified": True},
                      **{decisions.PR_CHECKED: NOW}))
        rep = self.finish(probe_prs=True)
        self.assertEqual(self.thread("T20")["status"], "need")
        self.assertEqual(rep["closed"], 0)
        self.assertEqual(self.gh_calls, [])             # checked just now: not asked again

    def test_running_thread_queued_message_and_open_card_are_left_alone(self):
        self.put(work("T21", pr=merged_pr(22), run="running"))
        self.put(work("T22", pr=merged_pr(23)))
        self.put(work("T23", pr=merged_pr(24)))
        self.put(work("T24", pr=merged_pr(25), deciding=True))
        self.put(work("T25", pr=merged_pr(26), kind="review"))
        with store.lock:
            store.state["messages"].append({"id": "q1", "thread": "T22", "state": "queued", "text": "go on"})
            store.state["permissions"].append({"id": "p1", "thread": "T23", "state": "waiting", "tool": "Bash"})
        self.finish()
        for tid in ("T21", "T22", "T23", "T24", "T25"):
            self.assertNotEqual(self.thread(tid)["status"], "done", tid)

    def test_complete_thread_with_an_open_user_question_is_not_closed(self):
        self.auto_accept(True)
        self.put(work("T26", complete=True, needs="Which region should the deploy target?",
                      lastDecision={"kind": "ask-user", "at": stamp(7000)}))
        self.finish()
        self.assertEqual(self.thread("T26")["status"], "need")

    def test_orchestrator_is_never_touched(self):
        with store.lock:
            store.state["threads"]["ORCH"].update(complete=True, updated=stamp(99999), pr=merged_pr(99))
        self.finish()
        self.assertNotEqual(self.thread("ORCH").get("status"), "done")

    def test_a_change_after_planning_is_not_overwritten(self):
        self.put(work("T27", pr=merged_pr(28)))
        with store.lock:
            act = decisions.plan_finished("T27", store.state["threads"]["T27"], NOW, set(), None)
            store.state["threads"]["T27"]["updated"] = stamp(0)        # the user wrote meanwhile
        assert act is not None
        self.assertFalse(decisions._close_finished(act))
        self.assertEqual(self.thread("T27")["status"], "need")


class CompleteThreads(Base):
    def report(self, tid: str, answer: str) -> None:
        with store.lock:
            store.state["messages"].append({"id": f"m{tid}", "thread": tid, "state": "answered", "at": stamp(7300),
                                            "answeredAt": stamp(7250), "text": "Report the parser's head.",
                                            "answer": answer})

    def test_complete_read_only_thread_is_closed_after_grace_when_auto_accept_is_on(self):
        self.auto_accept(True)
        self.put(work("T30", complete=True, handoff={"item": "report"}, parked={"on": "orchestrator"}))
        self.report("T30", "The goal is reached. I ran `git rev-parse HEAD` which returned 0123abcd4567 and "
                           "`grep -c def board/parser.py` -> 12.\nDONE: reported the parser head and its function count; "
                           "goal reached\nLEFT: nothing\nNEEDS YOU: nothing")
        self.put(work("T31", age_s=60, complete=True))
        rep = self.finish()
        t = self.thread("T30")
        self.assertEqual(t["status"], "done")
        self.assertNotIn("handoff", t)
        self.assertNotIn("parked", t)
        self.assertEqual(rep["closed"], 1)
        self.assertEqual(self.thread("T31")["status"], "need")      # inside the grace window

    def test_auto_accept_guards_still_apply_a_refused_one_only_leaves_waiting(self):
        self.auto_accept(True)
        self.put(work("T32", complete=True, handoff={"item": "report"}, parked={"on": "orchestrator"}))
        self.report("T32", "Read the three parser modules and summarised them.\n\nDONE: summary written\n"
                           "LEFT: nothing\nNEEDS YOU: nothing")
        rep = self.finish()
        t = self.thread("T32")
        self.assertEqual(t["status"], "need")
        self.assertNotIn("handoff", t)
        self.assertNotIn("parked", t)
        self.assertEqual((rep["closed"], rep["surfaced"]), (0, 1))
        self.assertIn("auto-accept-held", decisions_of("T32"))

    def test_without_auto_accept_a_complete_zombie_only_leaves_waiting_for_the_accept_row(self):
        self.put(work("T33", complete=True, handoff={"item": "report"}, parked={"on": "orchestrator"}))
        self.put(work("T34", complete=True))
        rep = self.finish()
        t = self.thread("T33")
        self.assertEqual(t["status"], "need")
        self.assertTrue(t["complete"])
        self.assertNotIn("handoff", t)
        self.assertNotIn("parked", t)
        self.assertEqual(rep["surfaced"], 1)
        self.assertIn("complete-surfaced", decisions_of("T33"))
        self.assertEqual(self.thread("T34")["status"], "need")      # already in the accept row: nothing to do
        self.assertEqual(rep["closed"], 0)


class ClosedPullRequests(Base):
    def test_superseded_closed_pr_is_closed_and_unexplained_one_escalated_once(self):
        self.put(work("T50", pr=closed_pr(50), supersededBy="acme/tools#51",
                      hold={"why": "paused", "by": "orchestrator", "stop": False}))
        self.put(work("T51", pr=closed_pr(52), lifecyclePrs={"acme/tools#53": {"state": "MERGED"}}))
        self.put(work("T52", pr=closed_pr(54)))
        self.finish()
        self.finish()
        self.assertEqual(self.thread("T50")["status"], "done")
        self.assertEqual(self.thread("T51")["status"], "done")
        self.assertEqual(self.thread("T52")["status"], "need")
        esc = super_escalations("T52")
        self.assertEqual(len(esc), 1)
        self.assertIn("closed without merging", esc[0]["message"])

    def test_recently_closed_pr_waits(self):
        self.put(work("T53", age_s=600, pr=closed_pr(55), supersededBy="acme/tools#56"))
        self.finish()
        self.assertEqual(self.thread("T53")["status"], "need")
        self.assertEqual(super_escalations("T53"), [])


class PullRequestRefresh(Base):
    def test_idle_open_pr_is_probed_and_a_new_merge_closes_the_thread(self):
        def runner(args, cwd, timeout):
            self.gh_calls.append(list(args))
            return 0, json.dumps({"state": "MERGED", "mergedAt": "2026-12-30T10:00:00Z", "closedAt": "2026-12-30T10:00:00Z",
                                  "headRefOid": "a" * 40, "url": "https://github.com/acme/tools/pull/60"}), ""
        ghcalls.RUNNER = runner
        self.put(work("T60", handoff={"item": "wait for merge"},
                      pr={"repo": "acme/tools", "number": 60, "ref": "acme/tools#60", "state": "OPEN"}))
        rep = self.finish(probe_prs=True)
        self.assertEqual(len(self.gh_calls), 1)
        self.assertEqual(self.gh_calls[0][:4], ["pr", "view", "60", "-R"])
        self.assertEqual(rep["prsProbed"], 1)
        t = self.thread("T60")
        self.assertEqual(t["status"], "done")
        self.assertTrue(t["pr"]["verified"])

    def test_probe_budget_and_recheck_interval_bound_github_calls(self):
        ghcalls.RUNNER = lambda args, cwd, timeout: (self.gh_calls.append(list(args)) or 0,
                                                     json.dumps({"state": "OPEN"}), "")
        for i in range(8):
            self.put(work(f"T6{i + 1}", pr={"repo": "acme/tools", "number": 70 + i, "ref": f"acme/tools#{70 + i}",
                                            "state": "OPEN"}))
        self.finish(probe_prs=True)
        self.assertEqual(len(self.gh_calls), decisions.PR_PROBE_BUDGET)
        ghcalls.reset()
        self.gh_calls.clear()
        self.finish(probe_prs=True)
        self.assertEqual(len(self.gh_calls), 8 - decisions.PR_PROBE_BUDGET)    # the checked ones wait PR_RECHECK_S
        self.gh_calls.clear()
        self.finish()
        self.assertEqual(self.gh_calls, [])                                     # probe_prs off: no GitHub at all
        self.assertTrue(all(self.thread(f"T6{i + 1}")["status"] == "need" for i in range(8)))


class OrphanedHandoffs(Base):
    def test_orphaned_handoff_is_continued_up_to_the_cap_then_escalated_once(self):
        self.put(work("T40", handoff={"item": "finish the migration"}, parked={"on": "orchestrator"}))
        self.assertNotIn("T40", rounds.box()["seen"])

        for n in (1, 2):
            planned = self.handoffs()
            self.assertEqual([p["thread"] for p in planned], ["T40"])
            t = self.thread("T40")
            self.assertEqual(t[rounds.ORPHAN_CONTINUES], n)
            self.assertNotIn("handoff", t)
            self.assertEqual(self.started[-1][0], "T40")
            self.assertIn("hand-over", self.started[-1][1]["text"])
            self.assertEqual(self.started[-1][1].get("decider"), "engine")
            # the run "answers" and the thread falls back into a stale handoff
            with store.lock:
                for m in store.state["messages"]:
                    if m["thread"] == "T40":
                        m["state"] = "answered"
                t = store.state["threads"]["T40"]
                t.update(status="need", run="idle", handoff={"item": "finish the migration"}, updated=stamp(7200))
        self.assertEqual(decisions_of("T40").count("orphan-handoff-continue"), 2)

        self.handoffs()
        t = self.thread("T40")
        self.assertEqual(t["status"], "need")
        self.assertNotIn("handoff", t)
        self.assertIn("hand-over", t["needs"])
        self.assertTrue(t["options"])
        self.assertEqual(len(super_escalations("T40")), 1)
        self.assertEqual(len(self.started), 2)
        # the same blocker again is not reported twice
        with store.lock:
            store.state["threads"]["T40"].update(handoff={"item": "finish the migration"}, updated=stamp(7200))
        self.handoffs()
        self.assertEqual(len(super_escalations("T40")), 1)

    def test_exhausted_or_conflicted_handoff_is_escalated_without_a_continue(self):
        self.put(work("T41", handoff={"item": "retry deploy"}, retry={"exhausted": True, "counts": {}}))
        self.put(work("T42", handoff={"item": "rebase"}, chainExhausted=True))
        self.put(work("T43", handoff={"item": "resolve"}, mergeConflict=True))
        self.handoffs()
        self.assertEqual(self.started, [])
        for tid in ("T41", "T42", "T43"):
            t = self.thread(tid)
            self.assertEqual(t["status"], "need", tid)
            self.assertNotIn("handoff", t)
            self.assertEqual(len(super_escalations(tid)), 1, tid)

    def test_held_snoozed_fresh_waiting_or_limited_handoffs_wait(self):
        self.put(work("T44", handoff={"item": "a"}, hold={"why": "flow", "by": "orchestrator", "stop": False}))
        self.put(work("T45", handoff={"item": "b"}, snoozeUntil=stamp(-3600)))
        self.put(work("T46", age_s=60, handoff={"item": "c"}))
        self.put(work("T47", handoff={"item": "d"}, limit={"until": stamp(-3600), "why": "usage limit"}))
        self.put(work("T48", handoff={"item": "e"}, waitFor={"kind": "pr", "ref": "acme/tools#9"}))
        self.put(work("T49", handoff={"item": "f"}, run="running"))
        self.assertEqual(self.handoffs(), [])
        self.assertEqual(self.started, [])
        for tid in ("T44", "T45", "T46", "T47", "T48", "T49"):
            self.assertIn("handoff", self.thread(tid), tid)
            self.assertEqual(super_escalations(tid), [], tid)

    def test_a_handoff_beside_a_run_the_restart_brings_back_is_left_to_it(self):
        # a reboot cut the run off (cutOff) or the cloud observer watches its turn: not a stale handoff for the user,
        # even when it is otherwise blocked, and a round that listed it does not count a miss while it comes back
        self.put(work("T60", handoff={"item": "a"}, cutOff="m60", cloud=True, cloudSid="session_a"))
        self.put(work("T61", handoff={"item": "b"}, observingCloud=True, cloud=True))
        self.put(work("T62", handoff={"item": "c"}, cutOff="m62", retry={"exhausted": True, "counts": {}}))
        self.put(work("T63", handoff={"item": "d"}, cloudObservedPending="m63", cloud=True))
        with store.lock:
            store.state["messages"].append({"id": "round63", "thread": "ORCH", "text": "round", "state": "answered",
                                            "answer": "nothing for T63"})
            rounds.box()["seen"]["T63"] = {"msg": "round63", "misses": 2, "handoff": {"item": "d"}}
        for _ in range(3):
            self.assertEqual(self.handoffs(), [])
        self.assertEqual(self.started, [])
        for tid in ("T60", "T61", "T62", "T63"):
            t = self.thread(tid)
            self.assertIn("handoff", t, tid)
            self.assertEqual(t["status"], "need", tid)
            self.assertEqual(t["needs"], "", tid)
            self.assertEqual(super_escalations(tid), [], tid)
        with store.lock:
            self.assertEqual(rounds.box()["seen"]["T63"]["misses"], 2)

    def test_a_handoff_the_round_listed_stays_with_the_round(self):
        self.put(work("T55", handoff={"item": "review the plan"}))
        with store.lock:
            rounds.box()["seen"]["T55"] = {"sig": "x", "at": NOW, "misses": 0, "handoff": {"item": "review the plan"}}
        self.assertEqual(self.handoffs(), [])
        self.assertIn("handoff", self.thread("T55"))

    def test_a_running_review_round_gets_one_interval_to_list_a_handoff_first(self):
        with store.lock:
            rounds.box().update(on=True, every_min=30)
        self.put(work("T57", age_s=1200, handoff={"item": "check the logs"}))
        self.assertEqual(self.handoffs(), [])                       # stale, but the round may still list it
        with store.lock:
            rounds.box()["on"] = False
        self.assertEqual([p["thread"] for p in self.handoffs()], ["T57"])   # rounds off: nobody else will

    def test_a_continuation_the_user_only_backstop_keeps_leaves_its_question_with_the_user(self):
        self.put(work("T58", handoff={"item": "merge the release PR into main"}))
        self.handoffs()
        t = self.thread("T58")
        self.assertEqual(self.started, [])                          # nothing ran: only the user may merge
        self.assertNotIn("handoff", t)
        self.assertEqual(t["lastDecision"]["kind"], "ask-user")
        self.assertIn("only you may approve", t["needs"])           # the backstop's question is not wiped
        with store.lock:
            self.assertTrue(rounds.status.asks_user("T58", store.state["threads"]["T58"]))

    def test_without_a_caller_to_continue_an_unblocked_orphan_waits(self):
        self.put(work("T56", handoff={"item": "go on"}))
        self.assertEqual(self.handoffs(take=False), [])
        self.assertIn("handoff", self.thread("T56"))


class WatchdogAndSurface(Base):
    def test_stalled_thread_check_runs_both_passes(self):
        self.put(work("T90", pr=merged_pr(100)))
        self.put(work("T91", handoff={"item": "finish the docs"}))
        res = watchdog.check_stalled_threads(NOW)
        self.assertEqual(res["finishedClosed"], 1)
        self.assertEqual(res["handoffsContinued"], 1)
        self.assertEqual(self.thread("T90")["status"], "done")
        self.assertNotIn("handoff", self.thread("T91"))
        self.assertEqual(self.started[-1][0], "T91")

    def test_a_merged_pr_is_found_and_closed_before_its_stale_handoff_is_continued(self):
        def runner(args, cwd, timeout):
            self.gh_calls.append(list(args))
            return 0, json.dumps({"state": "MERGED", "mergedAt": "2026-12-30T10:00:00Z", "closedAt": "2026-12-30T10:00:00Z",
                                  "headRefOid": "a" * 40, "url": "https://github.com/acme/tools/pull/92"}), ""
        ghcalls.RUNNER = runner
        self.put(work("T92", handoff={"item": "finish the release notes"},
                      pr={"repo": "acme/tools", "number": 92, "ref": "acme/tools#92", "state": "OPEN"}))
        res = watchdog.check_stalled_threads(NOW)
        self.assertEqual((res["prsProbed"], res["finishedClosed"]), (1, 1))
        self.assertEqual(res.get("handoffsContinued", 0), 0)
        self.assertEqual(self.thread("T92")["status"], "done")
        self.assertEqual(self.started, [])

    def test_watchdog_keeps_its_five_invariants(self):
        self.assertEqual([name for name, _ in watchdog.INVARIANTS],
                         ["pr_recovery", "cloud_observe", "delivery_receipts", "stalled_threads", "nightly_ci"])

    def test_no_standalone_reconciler_module_route_or_setting(self):
        self.assertFalse((HERE / "board" / "reconciler.py").exists())
        self.assertNotIn("/api/reconciler/run", web.RELAY_ACTIONS)
        self.assertNotIn("/api/reconciler/run", (HERE / "board" / "web.py").read_text(encoding="utf-8"))
        example = json.loads((HERE / "board-settings.example.json").read_text(encoding="utf-8"))
        self.assertNotIn("zombie_reconciler", example)
        self.assertNotIn("_zombie_reconciler", example)
        code, _out = _post("/api/reconciler/run", {"dry_run": True})
        self.assertEqual(code, 404)


if __name__ == "__main__":
    unittest.main()
