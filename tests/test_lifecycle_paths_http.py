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

    def assert_stage(self, report, name, values, *, pending=0, invalid=0, censored=0):
        ordered = sorted(values)
        stage = report["stages"][name]
        self.assertEqual((stage["n"], stage["pending"], stage["invalid"], stage["censored"]),
                         (len(ordered), pending, invalid, censored), name)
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
        self.assertEqual(first_run["outcome"], "stopped")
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

    def test_second_launch_in_one_episode_keeps_the_first_start(self):
        orch = self.caller("ORCH")
        work = self.enterContext(scratch_dir("lifecycle-retry-"))
        brief = {"title": "Check the parser", "goal": "Check the parser", "first_message": "Check the parser.",
                 "cwd": str(work), "cloud": False, "engine": "claude", "size": "small"}
        tid = self.post_as(orch, NEW, brief)["thread"]
        self.addCleanup(self.request, "/api/stop", {"thread": tid})
        self.until(lambda: self.events(tid), lambda rows: any(e["kind"] == "process-started" for e in rows))
        self.request("/api/stop", {"thread": tid})
        self.until(lambda: self.events(tid), lambda rows: any(e["kind"] == "ended" for e in rows))
        self.until(lambda: self.snapshot()["threads"][tid], lambda t: t.get("run") != "running")
        # The stopped thread is relaunched in the same episode by the user's next message.
        self.request("/api/send", {"thread": tid, "text": "Please carry on."})
        rows = self.until(lambda: self.events(tid), lambda rows: sum(e["kind"] == "process-started" for e in rows) >= 2)
        starts = sorted(e["occurred_at"] for e in rows if e["kind"] == "process-started")
        self.assertEqual({e["episode_id"] for e in rows}, {tid})
        self.assertEqual(len({e["run_id"] for e in rows if e["kind"] == "process-started"}), len(starts))
        body = self.body(tid)
        self.assertEqual(body["firstStartedAt"], starts[0])
        self.assertNotIn("lifecycleReopenedAt", body)
        requests = sorted(e["occurred_at"] for e in rows if e["kind"] == "requested")
        enqueued = sorted(e["occurred_at"] for e in rows if e["kind"] == "enqueued")
        self.assertEqual(len(requests), 2)

        report = json.loads(self.request(REPORT)[1])
        self.assertEqual(self.offline(), report)
        # The cycle keeps its first request and first start; both launches count as burn starts.
        self.assert_stage(report, "queueWait", [(starts[0] - enqueued[0]) / 60])
        self.assert_stage(report, "requestToStart", [(starts[0] - requests[0]) / 60], pending=1)
        launches = [r for r in self.ledger_runs().values() if r.get("thread") == tid]
        groups = {(g["serviceTier"], g["complexity"], g["reopened"]): g for g in report["groups"]}
        self.assertEqual(groups["unreported", "small", False]["burn"]["starts"], len(launches))
        self.assertEqual(len(launches), len(starts))


DAY = BASE + 86_400                                  # 2026-01-02T00:00:00Z


class FilterBoundaries(Rows, HTTPBoard):
    """UTC from/to/asOf boundaries, run strata filters, invalid intervals and a decision-engine close."""

    def prepare_seed(self, seed):
        hold = seed["threads"]["T6"]["hold"]
        seed["threads"]["T7"] = dict(seed["threads"]["T6"], id="T7", title="late work", hold=hold)
        seed["threads"]["T5"].update(size="small", requestedAt=DAY - 120, receivedAt=DAY - 60, enqueuedAt=DAY - 60,
                                    firstStartedAt=DAY + 60, complete=True)
        seed["threads"]["T6"].update(size="small", requestedAt=DAY, receivedAt=DAY + 30, enqueuedAt=DAY + 30,
                                    firstStartedAt=DAY + 90)
        # Received before it was requested (clock skew): an invalid interval, never a negative duration.
        seed["threads"]["T7"].update(size="medium", requestedAt=DAY + 86_399, receivedAt=DAY + 86_340,
                                    firstStartedAt=DAY + 86_460)
        seed["threads"]["T5"] = self.evaluate('''
from board import cycle, settle
t = json.loads(sys.argv[2])
# The decision engine's accept-done path: close as the decider, then record who accepted.
cycle.close("T5", t, "decider", False, actor=settle.DECIDER)
t.update(status="done", complete=False)
t["acceptedBy"] = {"by": settle.DECIDER, "at": "2026-01-03T00:00:00Z", "reason": "tests green"}
print(json.dumps(t))''', json.dumps(seed["threads"]["T5"]))
        launch = {"kind": "work", "sizeSource": "triage", "ev": "start"}
        runs = [
            dict(launch, run="t5a", thread="T5", engine="codex", model="model-a", effort="high", where="local",
                 serviceTier="ultrafast", size="small", at=DAY + 60),
            {"ev": "end", "run": "t5a", "end": DAY + 180, "tokens": 600, "outcome": "answered"},
            dict(launch, run="t5b", thread="T5", engine="codex", model="model-a", effort="high", where="local",
                 serviceTier="ultrafast", size="small", at=DAY + 200),
            {"ev": "end", "run": "t5b", "end": DAY + 260, "tokens": 100, "outcome": "failed"},
            dict(launch, run="t6a", thread="T6", engine="claude", model="model-b", effort="low", where="cloud",
                 size="small", at=DAY + 90),
            {"ev": "end", "run": "t6a", "end": DAY + 150, "tokens": 300, "outcome": "answered"},
            dict(launch, run="t7a", thread="T7", engine="codex", model="model-a", effort="low", where="local",
                 serviceTier="ultrafast", size="medium", at=DAY + 86_460),
            {"ev": "end", "run": "t7a", "end": DAY + 86_520, "tokens": 900, "outcome": "answered"},
        ]
        self.data.joinpath("usage.jsonl").write_text("".join(json.dumps(r) + "\n" for r in runs), encoding="utf-8")

    def expected(self, lo=None, hi=None, as_of=None, strata=None):
        """The report rebuilt from the thread rows and the usage ledger with the published boundary rules."""
        strata = strata or {}
        runs = {rid: dict(run) for rid, run in self.ledger_runs().items()}
        if as_of is not None:
            runs = {rid: run for rid, run in runs.items() if run["at"] <= as_of}
            for run in runs.values():
                if run.get("end", 0) > as_of:
                    run.pop("end")
        selected, timed = {}, set()
        for tid in ("T5", "T6", "T7"):
            body = self.body(tid)
            facts = {k: body[k] for k in ("requestedAt", "receivedAt", "enqueuedAt", "firstStartedAt", "closedAt", "acceptedAt")
                     if k in body}
            at = facts["requestedAt"]
            if (lo is not None and at < lo) or (hi is not None and at >= hi) or (as_of is not None and at > as_of):
                continue
            timed.add(tid)
            facts["censored"] = {k for k, v in facts.items() if as_of is not None and v > as_of}
            for field in facts["censored"]:
                facts.pop(field)
            if "closedAt" in facts:
                facts["terminalAt"] = facts["closedAt"]
            elif "closedAt" in facts["censored"]:
                facts["censored"].add("terminalAt")
            facts["open"] = "terminalAt" not in facts
            launches = [r for r in runs.values() if r["thread"] == tid]
            if all({r.get(field) for r in launches} <= set(values) for field, values in strata.items()):
                selected[tid] = facts
        filtered = [r for r in runs.values() if r["thread"] in timed
                    and any(r.get(field) not in values for field, values in strata.items())]
        counted = [r for r in runs.values() if r["thread"] in timed and r not in filtered]
        return selected, filtered, counted, sum(r["thread"] not in timed for r in runs.values())

    def check(self, query, cli, **bounds):
        report = json.loads(self.request(REPORT + query)[1])
        self.assertEqual(self.offline(*cli), report, query)
        selected, filtered, counted, outside = self.expected(**bounds)
        self.assertEqual(report["threads"], len(selected), query)
        for name in ("requestToReceived", "receivedToStart", "queueWait", "endToEnd", "requestToAcceptance"):
            start, end = STAGES[name]
            values, invalid, pending, censored = [], 0, 0, 0
            for facts in selected.values():
                if start in facts and end in facts:
                    if facts[end] < facts[start]:
                        invalid += 1
                    else:
                        values.append((facts[end] - facts[start]) / 60)
                elif start in facts and end in facts["censored"]:
                    censored += 1
                elif start in facts and facts["open"]:
                    pending += 1
            self.assert_stage(report, name, values, pending=pending, invalid=invalid, censored=censored)
        self.assertEqual(report["exclusions"].get("filteredLaunch", 0), len(filtered), query)
        self.assertEqual(report["exclusions"].get("outsideSelectedThreads", 0), outside, query)
        burn = defaultdict(lambda: [0, 0])
        for run in counted:
            key = (run.get("serviceTier") or "unreported", run["size"])
            burn[key][0] += 1
            burn[key][1] += "end" not in run
        reported = {(g["serviceTier"], g["complexity"]): g["burn"] for g in report["groups"] if g["burn"]["starts"]}
        self.assertEqual({key: [b["starts"], b["exclusions"].get("endUnreported", 0)] for key, b in reported.items()},
                         dict(burn), query)
        return report

    def test_boundaries_filters_and_invalid_intervals_reconcile_with_rows(self):
        def stamp(seconds):
            return iso(seconds).replace(":", "%3A")

        everything = self.check("", ())
        # A decision-engine close still ends the cycle; only the user's acceptance stage stays unmeasured.
        self.assertEqual(everything["outcomes"], {"closed": 1, "open": 2})
        self.assertEqual(everything["stages"]["endToEnd"]["n"], 1)
        self.assertEqual(everything["stages"]["requestToAcceptance"]["missing"], 1)
        self.assertEqual(everything["stages"]["requestToReceived"]["invalid"], 1)
        kinds = Counter(e["kind"] for e in self.events("T5"))
        self.assertEqual((kinds["closed"], kinds["accepted"]), (1, 0))
        self.assertEqual(self.body("T5")["outcome"], "closed")

        day = self.check(f"?from={stamp(DAY)}&to={stamp(DAY + 86_400)}", ("--from", iso(DAY), "--to", iso(DAY + 86_400)),
                         lo=DAY, hi=DAY + 86_400)
        self.assertEqual(day["threads"], 2)                     # midnight is inclusive, the next midnight exclusive
        before = self.check(f"?to={stamp(DAY)}", ("--to", iso(DAY)), hi=DAY)
        self.assertEqual(before["threads"], 1)
        last = self.check(f"?from={stamp(DAY + 86_399)}", ("--from", iso(DAY + 86_399)), lo=DAY + 86_399)
        self.assertEqual((last["threads"], last["stages"]["requestToReceived"]["invalid"]), (1, 1))
        cut = self.check(f"?asOf={stamp(DAY + 100)}", ("--as-of", iso(DAY + 100)), as_of=DAY + 100)
        self.assertEqual((cut["threads"], cut["stages"]["endToEnd"]["censored"]), (2, 1))

        codex = self.check("?engine=codex", ("--engine", "codex"), strata={"engine": ["codex"]})
        self.assertEqual((codex["threads"], codex["exclusions"]["filteredLaunch"]), (2, 1))
        cloud = self.check("?where=cloud", ("--where", "cloud"), strata={"where": ["cloud"]})
        self.assertEqual((cloud["threads"], cloud["exclusions"]["filteredLaunch"]), (1, 3))
        narrow = self.check("?model=model-a&effort=high", ("--model", "model-a", "--effort", "high"),
                            strata={"model": ["model-a"], "effort": ["high"]})
        self.assertEqual((narrow["threads"], narrow["exclusions"]["filteredLaunch"]), (1, 2))
        self.request(REPORT + f"?from={stamp(DAY)}&to={stamp(DAY)}", expected=400)
        self.request(REPORT + "?to=2026-01-02T00%3A00%3A00", expected=400)       # no time zone


class RequestedTierPerAttempt(Rows, HTTPBoard):
    """Each launch keeps its own requested tier, configuration and size in its durable process-started row."""

    def prepare_seed(self, seed):
        seed["threads"]["T5"].update(size="small", kind="work", requestedAt=BASE, receivedAt=BASE + 30)

    def test_each_attempt_persists_its_requested_tier_and_the_offline_launch_count_matches(self):
        with self.database() as con:
            [(uid,)] = con.execute("SELECT id FROM threads WHERE display_id='T5'").fetchall()
        # A body saved before identities were attached has no uuid; the running board's thread carries the row id.
        self.assertNotIn("uuid", self.body("T5"))
        thread = dict(self.body("T5"), uuid=uid)
        # Three attempts of one episode through the launcher's own recorder: a tier switch, then a launch sending none.
        attempts = [("a1", "ultrafast", BASE + 60), ("a2", "priority", BASE + 120), ("a3", None, BASE + 180)]
        for run, tier, at in attempts:
            self.evaluate('''
from board import usage
t, run, tier, at = json.loads(sys.argv[2]), sys.argv[3], sys.argv[4] or None, float(sys.argv[5])
usage.record_start("T5", run, t, {"id": "m-" + run}, engine="codex", model="model-a", effort="high", kind="work",
                   serviceTier=tier, started_at=at)
print("null")''', json.dumps(thread), run, tier or "", at)
        ledger = self.ledger_runs()
        rows = {e["run_id"]: e for e in self.events("T5") if e["kind"] == "process-started"}
        self.assertEqual(set(rows), {run for run, _, _ in attempts})
        for run, tier, at in attempts:
            row, start = rows[run], ledger[run]
            evidence = json.loads(row["evidence_json"])
            self.assertEqual((row["occurred_at"], row["episode_id"], row["thread_id"], row["message_id"]),
                             (at, "T5", thread["uuid"], "m-" + run))
            self.assertEqual(evidence["serviceTier"], tier or "normal", run)    # no tier sent is a normal launch
            self.assertNotIn("servedServiceTier", evidence)                     # no served tier is claimed
            self.assertEqual(evidence, {k: start[k] for k in ("kind", "engine", "model", "effort", "where", "size",
                                                              "sizeSource", "serviceTier")})
            self.assertEqual((evidence["engine"], evidence["where"], evidence["size"], evidence["sizeSource"]),
                             ("codex", "local", "small", "triage"))

        report = json.loads(self.request(REPORT)[1])
        self.assertEqual(self.offline(), report)
        burn = {g["serviceTier"]: g["burn"]["starts"] for g in report["groups"] if g["burn"]["starts"]}
        self.assertEqual(burn, dict(Counter(json.loads(r["evidence_json"])["serviceTier"] for r in rows.values())),
                         report["exclusions"])
        self.assertNotIn("outsideSelectedThreads", report["exclusions"])
        # The offline count of launch start rows reconciles with the persisted process-started rows.
        recon = self.offline("--reconcile")["reconciliation"]
        lines = (self.data / "usage.jsonl").read_text(encoding="utf-8").splitlines()
        starts = [row for row in map(json.loads, lines) if row.get("ev") == "start"]
        self.assertEqual((recon["runStarts"], recon["runStartsWithoutEvent"], recon["runTimestampConflicts"]),
                         (len(starts), 0, 0))
        self.assertEqual(recon["events"]["process-started"], len(rows))


class OutOfOrderPolls(Rows, HTTPBoard):
    """Each PR observation is saved by the board's writer as it arrives, including stale ones."""

    def prepare_seed(self, seed):
        seed["threads"]["T5"].update(size="medium", requestedAt=BASE, receivedAt=BASE + 30, firstStartedAt=BASE + 60)
        result = self.evaluate('''
import sqlite3
from contextlib import closing
from pathlib import Path
from board import status
from board.db import SqliteBoardStore
state, path = json.loads(sys.argv[2]), Path(sys.argv[3])
db, t = SqliteBoardStore(path), state["threads"]["T5"]
a, repo = t["requestedAt"], "workspace/project"
def iso(s): return __import__("time").strftime("%Y-%m-%dT%H:%M:%SZ", __import__("time").gmtime(s))
def count():
    with closing(sqlite3.connect(path)) as con:
        return con.execute("SELECT count(*) FROM lifecycle_events WHERE display_id='T5'").fetchone()[0]
steps = [("OPEN", {"createdAt": a + 120, "updatedAt": a + 120}, ""), ("CLOSED", {"closedAt": a + 300, "updatedAt": a + 300}, ""),
         ("OPEN", {"updatedAt": a + 400}, ""), ("CLOSED", {"closedAt": a + 300, "updatedAt": a + 300}, ""),
         ("MERGED", {}, iso(a + 600)), ("OPEN", {"updatedAt": a + 400}, "")]
counts = []
for phase, times, merged in steps:
    status.bind_pr(t, repo, 9, verified=True, state=phase, pr_times=times, merged_at=merged)
    db.write_state(state)
    counts.append(count())
print(json.dumps({"thread": t, "counts": counts}))''', json.dumps(seed), str(self.data / "board.db"))
        seed["threads"]["T5"] = result["thread"]
        self.counts = result["counts"]

    def test_stale_observations_add_no_rows_and_the_report_follows_the_rows(self):
        # The late CLOSED (older than the reopen) and the late OPEN (after the merge) change nothing.
        self.assertEqual(self.counts[3], self.counts[2])
        self.assertEqual(self.counts[5], self.counts[4])
        self.assertLess(self.counts[2], self.counts[4])
        rows = [e for e in self.events("T5") if e["pr_ref"] == "workspace/project#9"]
        by_kind = defaultdict(list)
        for e in rows:
            by_kind[e["kind"]].append(e["occurred_at"])
        self.assertEqual(by_kind["pr-created"], [BASE + 120])
        self.assertEqual(by_kind["pr-closed"], [BASE + 300])
        self.assertEqual(by_kind["pr-merged"], [BASE + 600])
        self.assertEqual(len(by_kind["pr-reopen-observed"]), 1)
        self.assertEqual(self.body("T5")["lifecyclePrs"]["workspace/project#9"]["state"], "MERGED")

        report = json.loads(self.request(REPORT)[1])
        self.assertEqual(self.offline(), report)
        requested = self.body("T5")["requestedAt"]
        self.assertEqual(report["outcomes"], {"merged": 1, "open": 1})
        self.assert_stage(report, "requestToFinalMerge", [(by_kind["pr-merged"][0] - requested) / 60])
        self.assert_stage(report, "lastPrToOutcome", [(by_kind["pr-merged"][0] - by_kind["pr-created"][0]) / 60])
        self.assert_stage(report, "requestToPrClose", [])
        self.assert_stage(report, "startToFirstPr", [(by_kind["pr-created"][0] - self.body("T5")["firstStartedAt"]) / 60])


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
