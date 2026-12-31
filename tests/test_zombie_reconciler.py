"""The periodic zombie & handoff reconciler (board/reconciler.py): merged, complete and superseded threads are closed,
orphaned handoffs are continued and then escalated to Super, open pull requests and held work are never closed, a dry
run changes nothing, and POST /api/reconciler/run runs it for the page or a signed supervisor only."""
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-zombie-reconciler-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import (config, db, ghcalls, multi_orch, reconciler, result_cards, rounds, runs, store, super_agent,
                   threads, watchdog, web)

assert config.DATA == TMP, "tests must never touch the real data folder"

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)

NOW = time.time()
CFG = dict(reconciler.DEFAULTS)


def stamp(age_s: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - age_s))


def work(tid: str, *, age_s: float = 7200, **extra):
    t = {"id": tid, "title": f"Refactor parser step {tid}", "status": "need", "run": "idle", "needs": "",
         "options": [], "updated": stamp(age_s), "cwd": str(TMP / tid), "repo": "acme/tools"}
    t.update(extra)
    return t


def merged_pr(num: int = 11) -> dict:
    return {"repo": "acme/tools", "number": num, "ref": f"acme/tools#{num}", "state": "MERGED", "verified": True}


def super_escalations() -> list[dict]:
    return [i for i in super_agent.get_feed(limit=100)["feed"] if i.get("kind") == "escalation"]


def decisions_of(tid: str) -> list[str]:
    return [str(d.get("decision")) for d in store.recent_decisions(tid, 50)]


class ReconcilerBase(unittest.TestCase):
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
        reconciler.reset()
        ghcalls.reset()
        self.started: list[tuple[str, dict]] = []
        self._start_run, self._runner = runs.start_run, ghcalls.RUNNER
        runs.start_run = lambda tid, msg: self.started.append((tid, msg))      # no agent process is started here
        self.gh_calls: list[list[str]] = []

    def tearDown(self):
        runs.start_run, ghcalls.RUNNER = self._start_run, self._runner
        ghcalls.reset()

    def put(self, t: dict) -> None:
        with store.lock:
            store.state["threads"][t["id"]] = t

    def thread(self, tid: str) -> dict:
        with store.lock:
            return json.loads(json.dumps(store.state["threads"][tid]))

    def sweep(self, **kw) -> dict:
        return reconciler.run(NOW, force=True, cfg=dict(CFG, **kw.pop("cfg", {})), **kw)


class MergedPullRequests(ReconcilerBase):
    def test_merged_pr_waiting_on_handoff_is_closed_and_its_card_settled(self):
        self.put(work("T10", pr=merged_pr(), handoff={"item": "merge done, report back"},
                      parked={"on": "orchestrator", "why": "handoff"}))
        card = result_cards.record_turn_card("T10", self.thread("T10"),
                                             {"id": "m10", "thread": "T10", "state": "answered", "answer": "Merged"})
        assert card is not None

        rep = self.sweep()

        t = self.thread("T10")
        self.assertEqual(t["status"], "done")
        self.assertTrue(t["complete"])
        self.assertNotIn("handoff", t)
        self.assertNotIn("parked", t)
        self.assertEqual(t["outcome"], "merged")
        self.assertEqual(rep["closed"], 1)
        self.assertIn("zombie-reconciled-done", decisions_of("T10"))
        self.assertEqual(result_cards.get_card(card["card_id"])["status"], "settled")

    def test_merged_pr_with_a_soft_flow_hold_is_closed(self):
        self.put(work("T11", pr=merged_pr(12),
                      hold={"why": "waiting for CI and merge", "by": "orchestrator", "at": stamp(9000), "stop": False}))
        self.sweep()
        t = self.thread("T11")
        self.assertEqual(t["status"], "done")
        self.assertNotIn("hold", t)

    def test_merge_queue_merged_thread_is_closed(self):
        self.put(work("T12", trunkQueue={"state": "merged", "ref": "acme/tools#13"}))
        self.sweep()
        self.assertEqual(self.thread("T12")["status"], "done")

    def test_merged_pr_under_an_owner_hold_is_escalated_once_not_closed(self):
        self.put(work("T13", pr=merged_pr(14),
                      hold={"why": "keep until I check it", "by": "user", "at": stamp(9000), "stop": False}))
        first = self.sweep()
        second = self.sweep()

        t = self.thread("T13")
        self.assertEqual(t["status"], "need")
        self.assertEqual(t["hold"]["by"], "user")
        self.assertEqual(first["escalated"], 1)
        self.assertEqual(second["escalated"], 0)                # the same blocker is reported once
        esc = [i for i in super_escalations() if i["refs"].get("thread_id") == "T13"]
        self.assertEqual(len(esc), 1)
        self.assertEqual(esc[0]["tier"], 2)
        self.assertIn("already merged", esc[0]["message"])

    def test_recent_merge_waits_for_the_grace_period(self):
        self.put(work("T14", age_s=60, pr=merged_pr(15)))
        self.sweep()
        self.assertEqual(self.thread("T14")["status"], "need")


class NeverClosed(ReconcilerBase):
    def test_open_unmerged_pr_is_never_closed_even_when_complete_and_idle(self):
        self.put(work("T20", age_s=86400, complete=True,
                      pr={"repo": "acme/tools", "number": 21, "ref": "acme/tools#21", "state": "OPEN", "verified": True,
                          }, **{reconciler.PR_CHECKED: NOW}))
        rep = self.sweep()
        self.assertEqual(self.thread("T20")["status"], "need")
        self.assertEqual(rep["closed"], 0)

    def test_running_thread_queued_message_and_open_card_are_left_alone(self):
        self.put(work("T21", pr=merged_pr(22), run="running"))
        self.put(work("T22", pr=merged_pr(23)))
        self.put(work("T23", pr=merged_pr(24)))
        with store.lock:
            store.state["messages"].append({"id": "q1", "thread": "T22", "state": "queued", "text": "go on"})
            store.state["permissions"].append({"id": "p1", "thread": "T23", "state": "waiting", "tool": "Bash"})
        self.sweep()
        for tid in ("T21", "T22", "T23"):
            self.assertNotEqual(self.thread(tid)["status"], "done", tid)

    def test_complete_thread_with_an_open_user_question_is_not_closed(self):
        self.put(work("T24", complete=True, needs="Which region should the deploy target?"))
        self.sweep()
        self.assertEqual(self.thread("T24")["status"], "need")

    def test_orchestrator_is_never_touched(self):
        with store.lock:
            store.state["threads"]["ORCH"].update(complete=True, updated=stamp(99999), pr=merged_pr(99))
        self.sweep()
        self.assertNotEqual(self.thread("ORCH").get("status"), "done")


class CompleteThreads(ReconcilerBase):
    def auto_accept(self, on: bool) -> None:
        example = json.loads((HERE / "board-settings.example.json").read_text(encoding="utf-8"))
        example["auto_accept_complete"] = on
        path = TMP / f"settings-{on}.json"
        path.write_text(json.dumps(example), encoding="utf-8")
        old = config.SETTINGS_FILE
        config.SETTINGS_FILE = path
        self.addCleanup(setattr, config, "SETTINGS_FILE", old)

    def test_complete_read_only_thread_is_closed_after_grace_when_auto_accept_is_on(self):
        self.auto_accept(True)
        self.put(work("T30", complete=True, handoff={"item": "report"}, parked={"on": "orchestrator"}))
        self.put(work("T31", age_s=60, complete=True))
        self.sweep()
        t = self.thread("T30")
        self.assertEqual(t["status"], "done")
        self.assertNotIn("handoff", t)
        self.assertEqual(self.thread("T31")["status"], "need")

    def test_last_decision_complete_counts_as_complete(self):
        self.auto_accept(True)
        self.put(work("T32", lastDecision={"kind": "complete", "at": stamp(9000)}))
        self.sweep()
        self.assertEqual(self.thread("T32")["status"], "done")

    def test_without_auto_accept_a_complete_zombie_only_leaves_waiting_for_the_accept_row(self):
        self.auto_accept(False)
        self.put(work("T33", complete=True, handoff={"item": "report"}, parked={"on": "orchestrator"}))
        self.put(work("T34", complete=True))
        rep = self.sweep()
        t = self.thread("T33")
        self.assertEqual(t["status"], "need")
        self.assertTrue(t["complete"])
        self.assertNotIn("handoff", t)
        self.assertNotIn("parked", t)
        self.assertEqual(rep["surfaced"], 1)
        self.assertIn("zombie-complete-surfaced", decisions_of("T33"))
        self.assertEqual(self.thread("T34")["status"], "need")      # already in the accept row: nothing to do
        self.assertEqual(rep["closed"], 0)


class OrphanedHandoffs(ReconcilerBase):
    def test_orphaned_handoff_is_continued_up_to_the_cap_then_escalated_once(self):
        self.put(work("T40", handoff={"item": "finish the migration"}, parked={"on": "orchestrator"}))
        self.assertNotIn("T40", rounds.box()["seen"])

        for n in (1, 2):
            rep = self.sweep()
            self.assertEqual(rep["continued"], 1)
            t = self.thread("T40")
            self.assertEqual(t[reconciler.CONTINUES], n)
            self.assertNotIn("handoff", t)
            self.assertEqual(self.started[-1][0], "T40")
            self.assertIn("hand-over", self.started[-1][1]["text"])
            # the run "answers" and the thread falls back into a stale handoff
            with store.lock:
                for m in store.state["messages"]:
                    if m["thread"] == "T40":
                        m["state"] = "answered"
                t = store.state["threads"]["T40"]
                t.update(status="need", run="idle", handoff={"item": "finish the migration"}, updated=stamp(7200))
        self.assertEqual(decisions_of("T40").count("zombie-handoff-continued"), 2)

        rep = self.sweep()
        t = self.thread("T40")
        self.assertEqual(rep["escalated"], 1)
        self.assertEqual(t["status"], "need")
        self.assertNotIn("handoff", t)
        self.assertIn("hand-over", t["needs"])
        self.assertTrue(t["options"])
        self.assertIn("zombie-blocker-escalated", decisions_of("T40"))
        self.assertEqual(len([i for i in super_escalations() if i["refs"].get("thread_id") == "T40"]), 1)
        self.assertEqual(len(self.started), 2)

    def test_exhausted_handoff_is_escalated_without_a_continue(self):
        self.put(work("T41", handoff={"item": "retry deploy"}, retry={"exhausted": True}))
        rep = self.sweep()
        self.assertEqual(rep["escalated"], 1)
        self.assertEqual(self.started, [])

    def test_held_snoozed_or_fresh_handoffs_wait(self):
        self.put(work("T42", handoff={"item": "a"}, hold={"why": "flow", "by": "orchestrator", "stop": False}))
        self.put(work("T43", handoff={"item": "b"}, snoozeUntil=stamp(-3600)))
        self.put(work("T44", age_s=60, handoff={"item": "c"}))
        self.put(work("T45", handoff={"item": "d"}, limit={"until": stamp(-3600), "why": "usage limit"}))
        rep = self.sweep()
        self.assertEqual(rep["continued"] + rep["escalated"], 0)
        self.assertEqual(self.started, [])


class ClosedPullRequests(ReconcilerBase):
    def test_superseded_closed_pr_is_closed_and_unexplained_one_escalated(self):
        closed = {"repo": "acme/tools", "number": 50, "ref": "acme/tools#50", "state": "CLOSED", "verified": True}
        self.put(work("T50", pr=dict(closed), supersededBy="acme/tools#51",
                      hold={"why": "paused", "by": "orchestrator", "stop": False}))
        self.put(work("T51", pr=dict(closed, number=52, ref="acme/tools#52"),
                      lifecyclePrs={"acme/tools#53": {"state": "MERGED"}}))
        self.put(work("T52", pr=dict(closed, number=54, ref="acme/tools#54")))
        self.sweep()
        self.sweep()
        self.assertEqual(self.thread("T50")["status"], "done")
        self.assertEqual(self.thread("T51")["status"], "done")
        self.assertEqual(self.thread("T52")["status"], "need")
        esc = [i for i in super_escalations() if i["refs"].get("thread_id") == "T52"]
        self.assertEqual(len(esc), 1)
        self.assertIn("closed without merging", esc[0]["message"])


class PullRequestRefresh(ReconcilerBase):
    def test_idle_open_pr_is_probed_and_a_new_merge_closes_the_thread(self):
        def runner(args, cwd, timeout):
            self.gh_calls.append(list(args))
            return 0, json.dumps({"state": "MERGED", "mergedAt": "2026-12-30T10:00:00Z", "closedAt": "2026-12-30T10:00:00Z",
                                  "headRefOid": "a" * 40, "url": "https://github.com/acme/tools/pull/60"}), ""
        ghcalls.RUNNER = runner
        self.put(work("T60", handoff={"item": "wait for merge"},
                      pr={"repo": "acme/tools", "number": 60, "ref": "acme/tools#60", "state": "OPEN"}))
        rep = self.sweep()
        self.assertEqual(len(self.gh_calls), 1)
        self.assertEqual(self.gh_calls[0][:4], ["pr", "view", "60", "-R"])
        self.assertEqual(rep["probed"][0]["state"], "MERGED")
        t = self.thread("T60")
        self.assertEqual(t["status"], "done")
        self.assertTrue(t["pr"]["verified"])

    def test_probe_budget_and_recheck_interval_bound_github_calls(self):
        ghcalls.RUNNER = lambda args, cwd, timeout: (self.gh_calls.append(list(args)) or 0,
                                                     json.dumps({"state": "OPEN"}), "")
        for i in range(5):
            self.put(work(f"T6{i + 1}", pr={"repo": "acme/tools", "number": 70 + i, "ref": f"acme/tools#{70 + i}",
                                            "state": "OPEN"}))
        self.sweep(cfg={"pr_probe_budget": 2})
        self.assertEqual(len(self.gh_calls), 2)
        ghcalls.reset()
        self.gh_calls.clear()
        self.sweep(cfg={"pr_probe_budget": 10})
        self.assertEqual(len(self.gh_calls), 3)                 # the two checked ones wait PR_RECHECK_S


class DryRunAndCadence(ReconcilerBase):
    def test_dry_run_plans_exact_actions_without_changing_anything(self):
        self.put(work("T70", pr=merged_pr(80), handoff={"item": "x"}))
        self.put(work("T71", handoff={"item": "keep going"}))
        self.put(work("T72", pr={"repo": "acme/tools", "number": 81, "ref": "acme/tools#81", "state": "OPEN"}))
        ghcalls.RUNNER = lambda args, cwd, timeout: (self.gh_calls.append(list(args)) or 0, "{}", "")
        with store.lock:
            before = json.dumps(store.state["threads"], sort_keys=True)

        rep = self.sweep(dry_run=True)

        with store.lock:
            self.assertEqual(json.dumps(store.state["threads"], sort_keys=True), before)
        planned = {(a["thread"], a["action"]) for a in rep["planned"]}
        self.assertEqual(planned, {("T70", "close"), ("T71", "continue"), ("T72", "probe")})
        self.assertEqual(self.gh_calls, [])
        self.assertEqual(self.started, [])
        self.assertEqual((rep["closed"], rep["continued"], rep["escalated"]), (0, 0, 0))

    def test_first_unforced_sweep_waits_one_interval_after_start(self):
        reconciler._last_sweep = NOW
        self.assertEqual(reconciler.run(NOW + 5, cfg=dict(CFG))["reason"], "throttled")
        self.assertTrue(reconciler.run(NOW + 5, cfg=dict(CFG), force=True)["ran"])

    def test_interval_throttles_unforced_sweeps_and_disabled_skips(self):
        cfg = dict(CFG, interval_s=300)
        self.assertTrue(reconciler.run(NOW, cfg=cfg)["ran"])
        self.assertEqual(reconciler.run(NOW + 10, cfg=cfg)["reason"], "throttled")
        self.assertTrue(reconciler.run(NOW + 301, cfg=cfg)["ran"])
        self.assertEqual(reconciler.run(NOW + 9999, cfg=dict(cfg, enabled=False))["reason"], "disabled")

    def test_settings_read_board_settings_block(self):
        cfg = reconciler.settings({"enabled": False, "interval_s": "60", "batch_limit": -4, "pr_probe_budget": "x"})
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["interval_s"], 60)
        self.assertEqual(cfg["batch_limit"], CFG["batch_limit"])
        self.assertEqual(cfg["pr_probe_budget"], CFG["pr_probe_budget"])

    def test_batch_limit_bounds_one_sweep(self):
        for i in range(5):
            self.put(work(f"T8{i}", pr=merged_pr(90 + i)))
        rep = self.sweep(cfg={"batch_limit": 2})
        self.assertEqual(rep["closed"], 2)

    def test_watchdog_runs_it_and_reports_health(self):
        self.put(work("T90", pr=merged_pr(100)))
        res = watchdog.run_once(NOW, only=("zombie_reconciler",))
        self.assertEqual(res["zombie_reconciler"]["closed"], 1)
        inv = watchdog.health()["invariants"]["zombie_reconciler"]
        self.assertEqual(inv["lastResult"]["closed"], 1)
        self.assertEqual(inv["lastError"], "")
        self.assertEqual(self.thread("T90")["status"], "done")


class ReconcilerRoute(ReconcilerBase):
    def test_page_runs_dry_then_live_and_an_agent_is_refused(self):
        self.put(work("T95", pr=merged_pr(110)))
        self.put(work("T96", status="need"))
        with store.lock:
            store.procs.clear()

        code, out = _post("/api/reconciler/run", {"dry_run": True}, agent="T96")
        self.assertEqual(code, 403, out)

        code, out = _post("/api/reconciler/run", {"dry_run": "yes"})
        self.assertEqual(code, 400, out)

        code, out = _post("/api/reconciler/run", {"dry_run": True})
        self.assertEqual(code, 200, out)
        self.assertTrue(out["dryRun"])
        self.assertIn({"thread": "T95", "action": "close"},
                      [{"thread": a["thread"], "action": a["action"]} for a in out["planned"]])
        self.assertEqual(self.thread("T95")["status"], "need")

        code, out = _post("/api/reconciler/run", {"dry_run": False, "force": True})
        self.assertEqual(code, 200, out)
        self.assertEqual(out["closed"], 1)
        self.assertEqual(self.thread("T95")["status"], "done")
        self.assertIn("zombie-reconciler-run", decisions_of("BOARD"))

    def test_relay_may_call_the_route(self):
        self.assertTrue(web.relay_may("/api/reconciler/run", {"dry_run": True}))


if __name__ == "__main__":
    unittest.main()
