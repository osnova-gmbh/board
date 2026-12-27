"""Run end, acceptance, close and reopen through the real board, then reconcile every cycle stage and burn
exclusion that the HTTP report and the offline report give with the persisted SQLite and ledger rows."""

import json
import math
import sqlite3
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

from http_board import HTTPBoard, scratch_dir
from test_decision_admission_real import DecisionAdmission

REPORT = "/api/stats/cycle-times"
NEW = "/api/threads/new"
BASE = 1_767_225_600
ROOT = Path(__file__).resolve().parents[1]
# The stage definitions the report publishes: (start field, end field).
STAGES = {
    "requestToReceived": ("requestedAt", "receivedAt"), "receivedToStart": ("receivedAt", "firstStartedAt"),
    "requestToStart": ("requestedAt", "firstStartedAt"), "queueWait": ("enqueuedAt", "firstStartedAt"),
    "startToFirstPr": ("firstStartedAt", "firstPrAt"), "startToLastPr": ("firstStartedAt", "lastPrAt"),
    "firstToLastPr": ("firstPrAt", "lastPrAt"), "lastPrToOutcome": ("lastPrAt", "terminalAt"),
    "endToEnd": ("requestedAt", "terminalAt"), "requestToFirstMerge": ("requestedAt", "firstMergedAt"),
    "requestToFinalMerge": ("requestedAt", "mergedAt"), "requestToPrClose": ("requestedAt", "prClosedAt"),
    "requestToAcceptance": ("requestedAt", "acceptedAt"), "mergeToAcceptance": ("mergedAt", "acceptedAt"),
}


def iso(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


class Rows:
    """Read the persisted rows directly with sqlite3, independent of the board's own readers."""

    def database(self):
        return closing(sqlite3.connect(f"{(self.data / 'board.db').resolve().as_uri()}?mode=ro", uri=True, timeout=10))

    def events(self, display_id):
        with self.database() as con:
            con.row_factory = sqlite3.Row
            return [dict(row) for row in con.execute(
                "SELECT * FROM lifecycle_events WHERE display_id=? ORDER BY observed_at, source_id", (display_id,))]

    def body(self, display_id):
        with self.database() as con:
            [(raw,)] = con.execute("SELECT body_json FROM threads WHERE display_id=?", (display_id,)).fetchall()
        return json.loads(raw)

    def ledger_runs(self):
        runs = defaultdict(dict)
        for line in (self.data / "usage.jsonl").read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            runs[row["run"]].update(row)
        return runs

    def offline(self, *args):
        output = subprocess.check_output([sys.executable, "-I", str(ROOT / "scripts" / "cycle_time_report.py"),
                                          "--data", str(self.data), *args], env=self.env, timeout=60, text=True)
        return json.loads(output)

    def assert_stage(self, report, name, values, *, pending=0):
        ordered = sorted(values)
        stage = report["stages"][name]
        self.assertEqual((stage["n"], stage["pending"], stage["invalid"]), (len(ordered), pending, 0), name)
        if not ordered:
            self.assertEqual((stage["median"], stage["p90"], stage["status"]), (None, None, "not measured"), name)
            return
        self.assertAlmostEqual(stage["median"], statistics.median(ordered), places=6, msg=name)
        self.assertAlmostEqual(stage["p90"], ordered[math.ceil(len(ordered) * 0.9) - 1], places=6, msg=name)


class RealPaths(Rows, DecisionAdmission):
    ratio = 0

    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        requested = time.time() - 600
        # A completed thread the user accepts below; the hold keeps every automatic close away from it.
        seed["threads"]["T6"].update(engine="claude", kind="work", complete=True, needs="", options=[],
                                    created=iso(requested), requestedAt=requested, receivedAt=requested + 1,
                                    requestedBy="user", entryChannel="page-typed", outcome="open")

    def test_run_end_close_acceptance_and_reopen_persist_and_reconcile(self):
        orch = self.caller("ORCH")
        work = self.enterContext(scratch_dir("lifecycle-paths-"))
        brief = {"title": "Check the parser", "goal": "Check the parser", "first_message": "Check the parser.",
                 "cwd": str(work), "cloud": False, "engine": "claude", "size": "small"}
        tid = self.post_as(orch, NEW, brief)["thread"]
        self.addCleanup(self.request, "/api/stop", {"thread": tid})
        self.until(lambda: self.records(self.calls), lambda rows: any(row["kind"] == "run" for row in rows))

        # Run end: the user's stop ends the process; the ledger end and the event row agree.
        self.request("/api/stop", {"thread": tid})
        events = self.until(lambda: self.events(tid), lambda rows: any(e["kind"] == "ended" for e in rows))
        [first_run] = [r for r in self.ledger_runs().values() if r.get("thread") == tid]
        self.until(lambda: self.ledger_runs()[first_run["run"]], lambda run: "end" in run)
        first_run = self.ledger_runs()[first_run["run"]]
        [ended] = [e for e in events if e["kind"] == "ended"]
        [started] = [e for e in events if e["kind"] == "process-started"]
        self.assertEqual((ended["run_id"], ended["episode_id"]), (first_run["run"], tid))
        self.assertEqual(ended["occurred_at"], first_run["end"])
        self.assertEqual(json.loads(ended["evidence_json"])["outcome"], first_run["outcome"])
        self.assertLessEqual(started["occurred_at"], ended["occurred_at"])
        self.until(lambda: self.snapshot()["threads"][tid], lambda t: t.get("run") != "running")

        # Close without acceptance: the thread was not complete.
        self.request("/api/status", {"thread": tid, "status": "done", "by": "you"})
        closed_body = self.body(tid)
        self.assertEqual(closed_body["outcome"], "closed")
        self.assertNotIn("acceptedAt", closed_body)
        [closed] = [e for e in self.events(tid) if e["kind"] == "closed"]
        self.assertEqual((closed["occurred_at"], closed["episode_id"]), (closed_body["closedAt"], tid))

        # Acceptance: the user accepts a completed thread.
        self.request("/api/status", {"thread": "T6", "status": "done", "by": "you"})
        accepted_body = self.body("T6")
        self.assertEqual(accepted_body["acceptedAt"], accepted_body["closedAt"])
        kinds = {e["kind"]: e["occurred_at"] for e in self.events("T6")}
        self.assertEqual((kinds["accepted"], kinds["closed"]), (accepted_body["acceptedAt"], accepted_body["closedAt"]))

        # Reopen: a new message to the closed thread starts a new episode; the first episode's rows stay.
        self.request("/api/send", {"thread": tid, "text": "One more change, please."})
        reopened_body = self.body(tid)
        episode = reopened_body["episodeId"]
        self.assertNotEqual(episode, tid)
        self.assertEqual(reopened_body["outcome"], "open")
        self.assertNotIn("closedAt", reopened_body)
        rows = self.until(lambda: self.events(tid),
                          lambda rows: sum(e["kind"] == "process-started" for e in rows) == 2)
        [reopened] = [e for e in rows if e["kind"] == "reopened"]
        self.assertEqual((reopened["episode_id"], reopened["occurred_at"]), (episode, reopened_body["lifecycleReopenedAt"]))
        self.assertIn(closed, rows)
        second = {e["kind"]: e for e in rows if e["episode_id"] == episode and e["source"] == "message"}
        self.assertEqual(set(second), {"requested", "received", "enqueued"})
        # The message that reopens the thread is received first; the reopen follows within the same request.
        self.assertLessEqual(second["requested"]["occurred_at"], reopened["occurred_at"])
        self.assertLess(closed["occurred_at"], second["requested"]["occurred_at"])

        # Reconcile the HTTP and offline reports with these rows.
        report = json.loads(self.request(REPORT)[1])
        self.assertEqual(self.offline(), report)
        episodes = defaultdict(dict)
        for e in rows:
            if e["kind"] in ("requested", "received", "enqueued", "process-started", "closed"):
                field = {"process-started": "firstStartedAt"}.get(e["kind"], e["kind"] + "At")
                previous = episodes[e["episode_id"]].get(field)
                pick = max if e["kind"] == "closed" else min
                episodes[e["episode_id"]][field] = e["occurred_at"] if previous is None else pick(previous, e["occurred_at"])
        first, later = episodes[tid], episodes[episode]
        self.assertEqual((report["episodes"], report["outcomes"]), (3, {"closed": 2, "open": 1}))
        self.assert_stage(report, "queueWait", [(t["firstStartedAt"] - t["enqueuedAt"]) / 60 for t in (first, later)])
        self.assert_stage(report, "requestToStart",
                          [(t["firstStartedAt"] - t["requestedAt"]) / 60 for t in (first, later)])
        self.assert_stage(report, "requestToAcceptance",
                          [(kinds["accepted"] - accepted_body["requestedAt"]) / 60], pending=1)
        self.assert_stage(report, "endToEnd", [(first["closedAt"] - first["requestedAt"]) / 60,
                                               (kinds["closed"] - accepted_body["requestedAt"]) / 60], pending=1)
        groups = {(g["serviceTier"], g["complexity"], g["reopened"]): g for g in report["groups"]}
        runs = self.ledger_runs()
        for reopened_flag, run in ((False, first_run), (True, next(r for r in runs.values()
                                                                   if r.get("thread") == tid and r["run"] != first_run["run"]))):
            burn = groups["unreported", "small", reopened_flag]["burn"]
            exclusions = burn["exclusions"]
            self.assertEqual(burn["starts"], 1)
            self.assertEqual(exclusions.get("endUnreported", 0), 0 if "end" in runs[run["run"]] else 1)
            self.assertEqual(burn["measuredRuns"] + sum(exclusions.values()), 1)
            self.assertNotIn("invalidDuration", exclusions)


class StageReconciliation(Rows, HTTPBoard):
    def prepare_seed(self, seed):
        seed["threads"]["T5"].update(size="medium", requestedAt=BASE, receivedAt=BASE + 60, enqueuedAt=BASE + 90,
                                    firstStartedAt=BASE + 120)
        seed["threads"]["T6"].update(size="medium", requestedAt=BASE + 60, receivedAt=BASE + 120, enqueuedAt=BASE + 150,
                                    firstStartedAt=BASE + 300)
        built = self.evaluate('''
import time
from board import status
merged, unmerged = json.loads(sys.argv[2]), json.loads(sys.argv[3]); a = merged["requestedAt"]; repo = "workspace/project"
def iso(s): return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(s))
status.bind_pr(merged, repo, 1, verified=True, state="OPEN", pr_times={"createdAt": a + 300, "updatedAt": a + 300})
status.bind_pr(merged, repo, 1, verified=True, state="MERGED", merged_at=iso(a + 400))
status.bind_pr(merged, repo, 2, verified=True, state="OPEN", pr_times={"createdAt": a + 480, "updatedAt": a + 480})
status.bind_pr(merged, repo, 2, verified=True, state="MERGED", merged_at=iso(a + 720))
status.close_lifecycle(merged, accepted=True)
status.bind_pr(unmerged, repo, 3, verified=True, state="OPEN", pr_times={"createdAt": a + 420, "updatedAt": a + 420})
status.bind_pr(unmerged, repo, 3, verified=True, state="CLOSED", pr_times={"closedAt": a + 600, "updatedAt": a + 600})
status.close_lifecycle(unmerged)
print(json.dumps([merged, unmerged]))''', json.dumps(seed["threads"]["T5"]), json.dumps(seed["threads"]["T6"]))
        seed["threads"]["T5"], seed["threads"]["T6"] = built
        work = {"kind": "work", "engine": "codex", "size": "medium", "sizeSource": "triage"}
        runs = [
            {"ev": "start", "run": "measured", "thread": "T5", "serviceTier": "ultrafast", "at": BASE + 120, **work},
            {"ev": "end", "run": "measured", "end": BASE + 240, "tokens": 1200, "outcome": "answered",
             "use": {"model": {"in": 1000, "cw": 0, "out": 200, "cr": 800, "re": 20}}},
            {"ev": "start", "run": "unended", "thread": "T5", "serviceTier": "ultrafast", "at": BASE + 250, **work},
            {"ev": "start", "run": "instant", "thread": "T6", "serviceTier": "priority", "at": BASE + 300, **work},
            {"ev": "end", "run": "instant", "end": BASE + 300, "tokens": 50, "outcome": "failed"},
            {"ev": "start", "run": "silent", "thread": "T6", "serviceTier": "priority", "at": BASE + 310, **work},
            {"ev": "end", "run": "silent", "end": BASE + 400, "outcome": "answered"},
        ]
        self.data.joinpath("usage.jsonl").write_text("".join(json.dumps(r) + "\n" for r in runs), encoding="utf-8")

    def thread_facts(self, display_id):
        """The report's inputs for a first episode, rebuilt from the body row and its event rows."""
        facts = {k: v for k, v in self.body(display_id).items()
                 if k in ("requestedAt", "receivedAt", "enqueuedAt", "firstStartedAt")}
        prs = defaultdict(dict)
        for e in self.events(display_id):
            if e["pr_ref"] and e["kind"] in ("pr-created", "pr-merged", "pr-closed"):
                prs[e["pr_ref"]][e["kind"]] = e["occurred_at"]
            elif e["kind"] in ("accepted", "closed"):
                facts[e["kind"] + "At"] = max(facts.get(e["kind"] + "At", 0), e["occurred_at"])
        created = [p["pr-created"] for p in prs.values()]
        latest = max(prs.values(), key=lambda p: p["pr-created"])
        facts.update(firstPrAt=min(created), lastPrAt=max(created))
        if merges := [p["pr-merged"] for p in prs.values() if "pr-merged" in p]:
            facts["firstMergedAt"] = min(merges)
        if "pr-merged" in latest:
            facts.update(mergedAt=latest["pr-merged"], terminalAt=latest["pr-merged"], outcome="merged")
        else:
            facts.update(prClosedAt=latest["pr-closed"], terminalAt=latest["pr-closed"], outcome="closed")
        return facts

    def expected_exclusions(self, selected):
        groups = defaultdict(lambda: {"starts": 0, "measured": 0, "exclusions": defaultdict(int)})
        outside = 0
        for run in self.ledger_runs().values():
            if run["thread"] not in selected:
                outside += 1
                continue
            group = groups[run["serviceTier"], run["size"]]
            group["starts"] += 1
            if "end" not in run:
                group["exclusions"]["endUnreported"] += 1
            elif run["at"] >= run["end"]:
                group["exclusions"]["invalidDuration"] += 1
            elif not isinstance(run.get("tokens"), int):
                group["exclusions"]["tokensUnreported"] += 1
            else:
                group["measured"] += 1
        return groups, outside

    def check(self, report, selected):
        facts = {tid: self.thread_facts(tid) for tid in selected}
        self.assertEqual(report["outcomes"], dict(Counter(f["outcome"] for f in facts.values())))
        for name, (start, end) in STAGES.items():
            values = [(f[end] - f[start]) / 60 for f in facts.values() if start in f and end in f]
            self.assert_stage(report, name, values)
        groups, outside = self.expected_exclusions(selected)
        self.assertEqual(report["exclusions"].get("outsideSelectedThreads", 0), outside)
        burn = {(g["serviceTier"], g["complexity"]): g["burn"] for g in report["groups"]}
        self.assertEqual(set(burn), set(groups))
        for key, expected in groups.items():
            self.assertEqual((burn[key]["starts"], burn[key]["measuredRuns"]), (expected["starts"], expected["measured"]), key)
            self.assertEqual(burn[key]["exclusions"], dict(expected["exclusions"]), key)

    def test_every_stage_and_exclusion_reconciles_with_persisted_rows(self):
        report = json.loads(self.request(REPORT)[1])
        self.assertEqual(self.offline(), report)
        self.check(report, ("T5", "T6"))
        # The merged thread's merge stages and the unmerged close are present, not merely empty.
        for name in ("requestToFirstMerge", "requestToFinalMerge", "requestToPrClose", "mergeToAcceptance",
                     "requestToAcceptance"):
            self.assertEqual(report["stages"][name]["n"], 1, name)
        self.assertEqual(report["stages"]["requestToFirstMerge"]["median"], 400 / 60)
        self.assertEqual(report["stages"]["requestToFinalMerge"]["median"], 720 / 60)
        self.assertEqual(report["stages"]["requestToPrClose"]["median"], 540 / 60)
        self.assertEqual(report["stages"]["lastPrToOutcome"]["n"], 2)
        self.assertEqual((report["stages"]["queueWait"]["median"], report["stages"]["queueWait"]["p90"]), (1.5, 2.5))
        self.assertEqual(report["exclusions"], {})

        bounded = "?from=" + iso(BASE + 30).replace(":", "%3A")
        subset = json.loads(self.request(REPORT + bounded)[1])
        self.assertEqual(self.offline("--from", iso(BASE + 30)), subset)
        self.check(subset, ("T6",))
