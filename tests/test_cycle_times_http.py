"""Reconcile live HTTP and offline cycle reports with persisted thread and run facts."""

import json
import subprocess
import sys
from pathlib import Path

from http_board import HTTPBoard, scratch_dir
from test_decision_admission_real import DecisionAdmission

REPORT = "/api/stats/cycle-times"
NEW = "/api/threads/new"
START_WHEN = "/api/threads/start-when"
BASE = 1_767_225_600
ROOT = Path(__file__).resolve().parents[1]


class LifecycleDispatch(DecisionAdmission):
    ratio = 0

    def test_scheduled_release_rejection_and_decisions_persist(self):
        orch = self.caller("ORCH")
        work = self.enterContext(scratch_dir("lifecycle-work-"))
        brief = {"title": "Check the parser", "goal": "Check the parser", "first_message": "Check the parser.",
                 "cwd": str(work), "cloud": False, "engine": "claude", "size": "small",
                 "start_when": [{"thread": "T6"}]}
        tid = self.post_as(orch, NEW, brief)["thread"]
        pending = self.snapshot()["threads"][tid]
        self.assertEqual(pending["requestedBy"], "orchestrator")
        self.assertEqual(pending["entryChannel"], "scheduled")
        self.assertEqual(pending["scheduledVia"], "orchestrator")
        self.assertLessEqual(pending["requestedAt"], pending["receivedAt"])
        self.assertEqual(pending["scheduledAt"], pending["receivedAt"])
        self.assertNotIn("firstStartedAt", pending)
        self.assertNotIn("enqueuedAt", pending)
        [point] = pending["decisionPoints"].values()
        self.assertEqual((point["source"], point["decision"]), ("orchestrator", "thread-created"))
        self.assertTrue(point["at"])

        rejected = self.post_as(orch, NEW, brief)["thread"]
        self.post_as(orch, START_WHEN, {"thread": rejected, "action": "discard"})
        self.post_as(orch, START_WHEN, {"thread": tid, "action": "start"})
        self.addCleanup(self.request, "/api/stop", {"thread": tid})
        self.until(lambda: self.records(self.calls), lambda rows: any(row["kind"] == "run" for row in rows))
        saved = self.snapshot()["threads"]
        started = saved[tid]
        self.assertLess(started["receivedAt"], started["enqueuedAt"])
        self.assertLessEqual(started["enqueuedAt"], started["firstStartedAt"])
        [run] = [r for r in self.records(self.data / "usage.jsonl") if r.get("thread") == tid and r["ev"] == "start"]
        self.assertEqual((run["at"], run["threadUuid"]), (started["firstStartedAt"], started["uuid"]))
        dropped = saved[rejected]
        self.assertEqual((dropped["outcome"], dropped["rejectedAt"]), ("rejected", dropped["closedAt"]))
        self.assertLess(dropped["receivedAt"], dropped["rejectedAt"])
        self.assertNotIn("firstStartedAt", dropped)

        result = self.command(op="decide", thread="T5", message="previous-answer")
        self.addCleanup(self.request, "/api/stop", {"thread": "T5"})
        self.assertEqual(result["decision"], "continue")
        engine = self.snapshot()["threads"]["T5"]["decisionPoints"]
        [entry] = [r for r in self.decisions() if r.get("thread") == "T5" and r.get("pointId")]
        self.assertEqual(engine, {entry["id"]: {"at": entry["at"], "source": "engine", "decision": "continue"}})

    def test_authenticated_request_channels_persist(self):
        work = self.enterContext(scratch_dir("lifecycle-work-"))
        brief = {"title": "Check the parser", "goal": "Check the parser", "first_message": "Check the parser.",
                 "cwd": str(work), "cloud": False, "engine": "claude", "size": "small"}
        _, response = self.request(NEW, brief)
        page = json.loads(response)["thread"]
        self.addCleanup(self.request, "/api/stop", {"thread": page})
        via = "test-relay"
        header = self.evaluate(
            'from board import relay; print(json.dumps(relay.sign(relay.driver_key(sys.argv[2]),'
            'sys.argv[2], "POST", sys.argv[3], sys.argv[4].encode())))', via, NEW, json.dumps(brief))
        relayed = self.post_as(self.caller(), NEW, brief, extra_headers={"X-Board-Relay": header})["thread"]
        self.addCleanup(self.request, "/api/stop", {"thread": relayed})
        intake = self.post_as(self.caller("ORCH", intake="intake-test"), NEW, brief)["thread"]
        self.addCleanup(self.request, "/api/stop", {"thread": intake})
        saved = self.snapshot()["threads"]
        self.assertEqual((saved[page]["entryChannel"], saved[page]["requestedBy"]), ("page-typed", "user"))
        self.assertEqual((saved[relayed]["entryChannel"], saved[relayed]["requestedBy"]), ("supervisor-relay", f"supervisor:{via}"))
        self.assertEqual((saved[intake]["entryChannel"], saved[intake]["requestedBy"]), ("orch-intake", "orchestrator"))

    def test_usage_start_records_only_a_known_requested_service_tier(self):
        self.evaluate('''
from board import config, runs, usage
for tier in ("ultrafast", "priority", ""):
    cfg = {"codex": "codex", "model": "work-model", "effort": "high", "tier": tier}
    facts = runs.launch_facts(["python", "codex_runner.py", "run.json"], cfg, include_tier=True)
    usage.record_start("T5", tier or "default", {"id": "T5", "size": "medium"}, **facts)
facts = runs.launch_facts(["python", "codex_cloud_runner.py", "run.json"], {"model": "work-model"}, include_tier=True)
usage.record_start("T5", "cloud", {"id": "T5", "cloud": True, "size": "medium"}, **facts)
print(json.dumps(True))''')
        starts = {r["run"]: r.get("service_tier") for r in self.records(self.data / "usage.jsonl") if r.get("thread") == "T5"}
        self.assertEqual(starts, {"ultrafast": "ultrafast", "priority": "priority", "default": "normal", "cloud": None})


class CycleReports(HTTPBoard):
    def prepare_seed(self, seed):
        first = seed["threads"]["T5"]
        first.update(size="medium", requestedAt=BASE, receivedAt=BASE + 60, firstStartedAt=BASE + 120)
        seed["threads"]["T6"].update(size="medium", requestedAt=BASE + 60, receivedAt=BASE + 240,
                                    firstStartedAt=BASE + 300, outcome="rejected", rejectedAt=BASE + 900)
        seed["threads"]["T7"] = {"id": "T7", "status": "done", "pr": {"verified": True, "state": "CLOSED"}}
        seed["threads"]["T5"] = self.evaluate('''
from board import status
t = json.loads(sys.argv[2]); a = t["requestedAt"]; repo = "workspace/project"
status.bind_pr(t, repo, 1, verified=True, state="CLOSED",
               pr_times={"createdAt": a + 300, "closedAt": a + 360, "updatedAt": a + 360})
status.bind_pr(t, repo, 2, verified=True, state="OPEN",
               pr_times={"createdAt": a + 480, "updatedAt": a + 480})
status.bind_pr(t, repo, 2, verified=True, state="CLOSED",
               pr_times={"closedAt": a + 510, "updatedAt": a + 510})
status.bind_pr(t, repo, 2, verified=True, state="OPEN", pr_times={"updatedAt": a + 540})
status.bind_pr(t, repo, 2, verified=True, state="CLOSED",
               pr_times={"closedAt": a + 510, "updatedAt": a + 510})
assert t["outcome"] == "open" and "prClosedAt" not in t
status.bind_pr(t, repo, 2, verified=True, state="MERGED", merged_at="2026-01-01T00:12:00Z")
status.bind_pr(t, repo, 1, verified=True, state="CLOSED",
               pr_times={"createdAt": a + 300, "closedAt": a + 360, "updatedAt": a + 360})
print(json.dumps(t))''', json.dumps(first))
        runs = [
            {"ev": "start", "run": "one", "thread": "T5", "engine": "codex", "session": "same",
             "service_tier": "ultrafast", "size": "medium", "sizeSource": "triage", "kind": "work", "at": BASE + 120},
            {"ev": "end", "run": "one", "end": BASE + 240, "tokens": 1000, "outcome": "answered"},
            {"ev": "start", "run": "two", "thread": "T5", "engine": "codex", "session": "same",
             "service_tier": "ultrafast", "size": "medium", "sizeSource": "triage", "kind": "work", "at": BASE + 180},
            {"ev": "end", "run": "two", "end": BASE + 360, "tokens": 4000, "cum": True, "outcome": "failed"},
            {"ev": "start", "run": "three", "thread": "T6", "service_tier": "priority",
             "size": "medium", "sizeSource": "triage", "kind": "work", "at": BASE + 300},
            {"ev": "start", "run": "four", "thread": "T7", "kind": "work", "at": BASE + 300},
            {"ev": "start", "run": "helper", "thread": "T5", "kind": "review", "at": BASE + 300},
        ]
        self.data.joinpath("usage.jsonl").write_text("".join(json.dumps(r) + "\n" for r in runs), encoding="utf-8")
        decisions = [
            {"thread": "T5", "at": "2026-01-01T00:02:00Z", "source": "engine", "id": "a", "decision": "continue"},
            {"thread": "T5", "at": "2026-01-01T00:02:00Z", "source": "engine", "id": "a", "decision": "continue"},
            {"thread": "T6", "at": "2026-01-01T00:05:00Z", "source": "orchestrator", "decision": "card-answered"},
        ]
        self.data.joinpath("decisions-2026-01.jsonl").write_text("".join(json.dumps(r) + "\n" for r in decisions), encoding="utf-8")

    def test_snapshot_matches_http_and_all_durations_reconcile(self):
        saved = self.snapshot()["threads"]["T5"]
        self.assertEqual((saved["firstPrAt"], saved["lastPrAt"], saved["mergedAt"]), (BASE + 300, BASE + 480, BASE + 720))
        self.assertEqual(saved["lifecyclePrs"]["workspace/project#1"]["closedAt"], BASE + 360)
        self.assertNotIn("closedAt", saved["lifecyclePrs"]["workspace/project#2"])
        report = json.loads(self.request(REPORT, auth=False)[1])
        self.assertEqual(report["outcomes"], {"closed": 1, "rejected": 1, "merged": 1})
        self.assertEqual(report["decisionPoints"], {"engine": 1, "orchestrator": 1})
        self.assertEqual(report["threads"], 3)
        stages = {
            "requestToReceived": (2, 1, 2, 3), "receivedToStart": (2, 1, 1, 1),
            "startToFirstPr": (1, 2, 3, 3), "firstToLastPr": (1, 2, 3, 3),
            "lastPrToOutcome": (1, 2, 4, 4), "endToEnd": (2, 1, 13, 14),
        }
        for name, (n, unreported, median, p90) in stages.items():
            self.assertEqual(report["stages"][name], {"n": n, "unreported": unreported, "invalid": 0,
                                                      "median": median, "p90": p90, "status": "measured"})
        groups = {(g["serviceTier"], g["complexity"]): g for g in report["groups"]}
        self.assertEqual(set(groups), {("ultrafast", "medium"), ("priority", "medium"), ("unreported", "unreported")})
        ultra = groups["ultrafast", "medium"]
        self.assertEqual(ultra["stages"]["endToEnd"]["median"], 12)
        burn = ultra["burn"]
        self.assertEqual((burn["starts"], burn["threads"], burn["tokens"], burn["activeMinutes"], burn["wallMinutes"]),
                         (2, 1, 4000, 5, 4))
        self.assertEqual((burn["pooledTokensPerMinute"], burn["pooledMinutesPerMillionTokens"]), (800, 1250))
        self.assertEqual(burn["outcomes"], {"answered": 1, "failed": 1})
        self.assertEqual(burn["tokensPerMinute"]["median"], 750)
        self.assertEqual(burn["tokensPerMinute"]["p90"], 1000)
        self.assertEqual(burn["minutesPerMillionTokens"]["median"], 1500)
        self.assertEqual(burn["minutesPerMillionTokens"]["p90"], 2000)
        missing = groups["priority", "medium"]["burn"]["tokensPerMinute"]
        self.assertEqual(missing, {"status": "not measured", "n": 0, "unreported": 1, "median": None,
                                   "p90": None, "invalid": 0})

        paths = [self.data / name for name in ("board.db", "usage.jsonl", "decisions-2026-01.jsonl")]
        before = {p: p.read_bytes() for p in paths}
        output = subprocess.check_output([sys.executable, "-I", str(ROOT / "scripts/cycle_time_report.py"),
                                          "--data", str(self.data)], env=self.env, timeout=30, text=True)
        self.assertEqual(json.loads(output), report)
        self.assertEqual({p: p.read_bytes() for p in paths}, before)
        subset = json.loads(self.request(REPORT + "?from=2026-01-01T00%3A01%3A00Z", auth=False)[1])
        self.assertEqual(subset["threads"], 1)
        self.assertEqual(subset["outcomes"], {"rejected": 1})
        self.request(REPORT + "?from=yesterday", auth=False, expected=400)
