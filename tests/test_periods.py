"""Comparing periods (board/periods.py): spend, threads, decisions and reviews of a span of time, by model and effort,
recorded as a baseline and set against one. No agent runs. Run:  python -I tests\\test_periods.py
"""
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-periods-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, periods, web
assert config.DATA == TMP, "tests must never touch the real data folder"

DAY = 86400
NOW = time.mktime((2026, 12, 20, 12, 0, 0, 0, 0, -1))
OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"


def stamp(at):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def run(rid, tid, at, kind="work", model=OPUS, effort="high", spend=None, turns=None):
    r = {"run": rid, "thread": tid, "at": at, "end": at + 600, "kind": kind, "engine": "claude", "model": model,
         "effort": effort, "repo": "o/board", "where": "local"}
    if spend is not None:
        r.update(spend=spend, spendBy={model: spend})
    if turns is not None:
        r["agentTurns"] = turns
    return r


def data():
    d1, d2 = NOW - 2 * DAY, NOW - DAY
    runs = [
        # T1 on Opus: two runs, a review with a must-fix, then the fix
        run("a", "T1", d1, spend=4.0, turns=30), run("b", "T1", d2, spend=2.0, turns=10),
        # T2 on Sonnet: one run, a review that found nothing, finished
        run("c", "T2", d1, model=SONNET, effort="medium", spend=1.0, turns=12),
        # the reviews (on Sonnet) and the orchestrator
        run("r1", "T8", d1 + 600, kind="review", model=SONNET, effort="low", spend=0.5),
        run("r2", "T9", d1 + 900, kind="review", model=SONNET, effort="low", spend=0.25),
        run("o", "ORCH", d1, kind="orchestrator", spend=3.0),
        # long before the period
        run("z", "T0", NOW - 40 * DAY, spend=100.0),
    ]
    decisions = [
        {"thread": "T1", "decision": "review-thread", "child": "T8", "at": stamp(d1 + 500)},
        {"thread": "T1", "decision": "review-result", "from": "T8", "verdict": "concerns", "must_fix": "a; b",
         "passed": False, "must_count": 2, "should_count": 0, "failed": False, "at": stamp(d1 + 1200)},
        {"thread": "T1", "decision": "review-findings", "from": "T8", "reopens": False, "at": stamp(d1 + 1200)},
        {"thread": "T1", "decision": "review-fixed", "from": "T8", "at": stamp(d2 + 600)},
        {"thread": "T2", "decision": "review-thread", "child": "T9", "at": stamp(d1 + 800)},
        {"thread": "T2", "decision": "review-result", "from": "T9", "verdict": "ok", "must_fix": "nothing",
         "passed": True, "must_count": 0, "should_count": 0, "failed": False, "at": stamp(d1 + 1500)},
        {"thread": "T2", "decision": "complete", "at": stamp(d1 + 2000)},
        # the decision engine's calls: on a work thread, on the orchestrator, and one repeat that cost nothing new
        {"thread": "T1", "decision": "continue", "cost_usd": 0.5, "at": stamp(d1 + 50)},
        {"thread": "ORCH", "decision": "continue", "cost_usd": 0.25, "at": stamp(d1 + 60)},
        {"thread": "T1", "decision": "continue", "cost_usd": 0.5, "cost_dup": True, "at": stamp(d1 + 70)},
    ]
    events = [{"at": d1 + 100, "thread": "T1", "why": "card"}, {"at": d2 + 100, "thread": "T1", "why": "engine"}]
    return periods.gather({r["run"]: r for r in runs}, decisions, events)


class Period(unittest.TestCase):
    def setUp(self):
        self.p = periods.period(NOW - 7 * DAY, NOW, data())

    def test_finished_thread_cost_uses_the_finished_threads_spend(self):
        total = self.p["total"]
        self.assertEqual((total["finished"], total["spendPerFinished"], total["workSpend"]), (1, 1.0, 7.5))

    def test_spend_overall_and_by_kind(self):
        t = self.p["total"]
        self.assertEqual(t["spend"], 11.5)              # the run 40 days ago is outside
        self.assertEqual(t["spendByKind"], {"work": 7.0, "review": 0.75, "orchestrator": 3.0, "probe": 0, "engine": 0.75})
        self.assertEqual((t["spendPerDay"], t["workSpend"]), (round(11.5 / 7, 2), 7.5))
        self.assertEqual(t["spendByModel"][OPUS], 9.0)

    def test_threads_decisions_runs_and_turns(self):
        t = self.p["total"]
        self.assertEqual((t["threads"], t["finished"], t["decisions"]), (2, 1, 2))
        self.assertEqual((t["decisionsPerThread"], t["runsPerThread"], t["turnsPerThread"]), (1.0, 1.5, 26.0))

    def test_reviews(self):
        t = self.p["total"]
        self.assertEqual((t["reviewsStarted"], t["reviews"], t["reviewsPassed"], t["reviewsMustFix"]), (2, 2, 1, 1))
        self.assertEqual((t["reviewsSignificant"], t["reviewsNothing"], t["reviewsNothingShare"]), (1, 1, 0.5))
        self.assertEqual((t["rework"], t["reworkShare"], t["reviewCost"]), (1, 0.5, 0.75))
        self.assertEqual((t["reviewsMustFixShare"], t["reviewsSignificantShare"]), (0.5, 0.5))

    def test_by_model_and_effort(self):
        by = {(g["model"], g["effort"]): g for g in self.p["by"]}
        self.assertEqual(set(by), {(OPUS, "high"), (SONNET, "medium")})
        opus, sonnet = by[(OPUS, "high")], by[(SONNET, "medium")]
        self.assertEqual((opus["threads"], opus["spend"], opus["rework"], opus["reviewCost"]), (1, 6.5, 1, 0.5))
        self.assertEqual((sonnet["finished"], sonnet["reviewsNothing"], sonnet["reviewCost"]), (1, 1, 0.25))
        rv = self.p["reviewers"]
        self.assertEqual([(g["model"], g["effort"], g["reviews"], g["cost"]) for g in rv], [(SONNET, "low", 2, 0.75)])

    def test_an_older_review_line_without_counts(self):
        d = data()
        for x in d["decisions"]:
            if x.get("decision") == "review-result":
                for k in ("must_count", "should_count", "failed"):
                    x.pop(k)
        d["decisions"] = [x for x in d["decisions"] if x.get("decision") != "review-fixed"]
        t = periods.period(NOW - 7 * DAY, NOW, d)["total"]
        # a fix still followed: a work run of T1 started within a day after the verdict
        self.assertEqual((t["reviewsMustFix"], t["reviewsSignificant"], t["reviewsNothing"]), (1, 1, 1))
        self.assertEqual(t["reviewsSignificantEstimated"], 1)      # labelled as an estimate
        rows = {r["metric"]: r for r in periods.compare(NOW - 7 * DAY, NOW, periods.record("x", NOW - 7 * DAY, NOW, "", d)["id"], d)["rows"]}
        self.assertEqual(rows["reviewsSignificant"]["estimated"], 1)

    def test_recorded_reviews_are_not_estimates(self):
        self.assertEqual(periods.period(NOW - 7 * DAY, NOW, data())["total"]["reviewsSignificantEstimated"], 0)


class Baselines(unittest.TestCase):
    def test_record_list_and_compare(self):
        d = data()
        b = periods.record("before sonnet", NOW - 7 * DAY, NOW, "all on opus", d)
        self.assertTrue((TMP / "baselines" / f"{b['id']}.json").is_file())
        self.assertIn(b["id"], [x["id"] for x in periods.baselines()])
        c = periods.compare(NOW - 7 * DAY, NOW, b["id"], d)
        rows = {r["metric"]: r for r in c["rows"]}
        self.assertEqual(rows["spendPerDay"]["change"], 0.0)
        self.assertIsNone(rows["spendPerDay"]["verdict"])
        # a cheaper period is better
        d2 = data()
        for x in d2["decisions"]:
            x.pop("cost_usd", None)
        for r in d2["runs"]:
            if r.get("spend"):
                r["spend"] /= 2
        rows = {r["metric"]: r for r in periods.compare(NOW - 7 * DAY, NOW, b["id"], d2)["rows"]}
        self.assertEqual((rows["spendPerDay"]["verdict"], rows["spendPerDay"]["change"] < -0.4), ("better", True))
        self.assertEqual(len(periods.compare(NOW - 7 * DAY, NOW, b["id"], d2)["by"]), 2)

    def test_shares_of_must_fix_are_judged_counts_are_not(self):
        d = data()
        b = periods.record("one must-fix", NOW - 7 * DAY, NOW, "", d)
        d2 = data()
        for x in d2["decisions"]:
            if x.get("from") == "T9" and x.get("decision") == "review-result":
                x.update(must_count=1, must_fix="a leak", passed=False)          # now both reviews found must-fix
        rows = {r["metric"]: r for r in periods.compare(NOW - 7 * DAY, NOW, b["id"], d2)["rows"]}
        self.assertEqual((rows["reviewsMustFixShare"]["now"], rows["reviewsMustFixShare"]["verdict"]), (1.0, "worse"))
        self.assertEqual((rows["reviewsMustFix"]["now"], rows["reviewsMustFix"]["verdict"]), (2, None))

    def test_a_baseline_written_by_hand(self):
        (TMP / "baselines").mkdir(exist_ok=True)
        (TMP / "baselines" / "by-hand.json").write_text(json.dumps({
            "name": "by hand", "window": {"overnight": ["2026-12-12T18:00Z", "2026-12-13T06:00Z"]},
            "spend_usd": {"overnight": {"total": 500, "work_opus": 400}},
            "threads_overnight": {"work": 20}, "reviews_overnight": {"total": 40, "cost_usd": 60,
                                                                    "outcome": {"no_findings": 30, "significant_real_defect": 5}},
        }), encoding="utf-8")
        c = periods.compare(NOW - 7 * DAY, NOW, "by-hand", data())
        self.assertTrue(c["baseline"]["byHand"])
        base = c["baseline"]["total"]
        self.assertEqual(base["spendPerDay"], 1000.0)
        self.assertNotIn("spendPerThread", base)       # it counted threads created, not threads worked on
        self.assertEqual((base["reviewsNothingShare"], base["reviewCostPerDay"]), (0.75, 120.0))
        # its significant defects were judged by hand, not "must-fix, then fixed": not compared
        self.assertNotIn("reviewsSignificant", base)
        self.assertNotIn("reviewsSignificantShare", base)

    def test_unknown_or_unsafe_ids(self):
        for bid in ("nope", "../state", "a/b", ""):
            with self.assertRaises(KeyError):
                periods.load(bid)


class Spans(unittest.TestCase):
    def test_times(self):
        self.assertEqual(periods.parse_time("2026-12-13T05:30Z", 0), periods.parse_time("2026-12-13T05:30:00Z", 0))
        self.assertEqual(periods.parse_time("", 5), 5)
        self.assertEqual(periods.span({"days": ["2"]}, now=NOW), (NOW - 2 * DAY, NOW))
        with self.assertRaises(ValueError):
            periods.parse_time("yesterday", 0)
        with self.assertRaises(ValueError):
            periods.span({"from": ["2026-12-14"], "to": ["2026-12-13"]})

    def test_agents_may_record_a_baseline(self):
        self.assertIn("/api/stats/baseline", web.AGENT_PATHS)


class AgentReads(unittest.TestCase):
    """An agent's curl has no board cookie: it reads the period numbers, and nothing else."""

    def get(self, path, cookie=False):
        out = {}

        class Req(web.H):
            def __init__(self):
                self.path = path
                self.headers = {"Host": f"127.0.0.1:{config.PORT}"}
                if cookie:
                    self.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"

            def _agent(self):
                return "T5"

            def _agent_refused(self, *a):
                pass

            def _json(self, code, obj):
                out["r"] = (code, obj)

        Req().do_GET()
        return out["r"]

    def test_the_stats_json_is_open_to_agents(self):
        code, body = self.get("/api/stats/baselines")
        self.assertEqual(code, 200)
        self.assertIn("baselines", body)
        code, body = self.get("/api/stats/period?days=2")
        self.assertEqual(code, 200, body)
        self.assertIn("total", body)

    def test_an_agent_records_a_baseline(self):
        import io
        out = {}

        class Req(web.H):
            def __init__(self, body):
                raw = json.dumps(body).encode()
                self.path, self.rfile = "/api/stats/baseline", io.BytesIO(raw)
                self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                                "Host": f"127.0.0.1:{config.PORT}"}

            def _agent(self):
                return "ORCH"

            def _json(self, code, obj):
                out["r"] = (code, obj)

        Req({"name": "Agent's week", "from": "2026-12-01", "to": "2026-12-08"}).do_POST()
        code, body = out["r"]
        self.assertEqual(code, 200, body)
        saved = json.loads((TMP / "baselines" / f"{body['id']}.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["name"], "Agent's week")
        self.assertEqual(saved["window"]["from"], periods._iso(periods.parse_time("2026-12-01", 0)))
        self.assertIn("total", saved["metrics"])
        Req({"name": "x", "from": "2026-12-08", "to": "2026-12-01"}).do_POST()
        self.assertEqual(out["r"][0], 400)                  # a period that ends before it starts

    def test_other_reads_stay_closed(self):
        self.assertEqual(self.get("/api/stats")[0], 401)
        self.assertEqual(self.get("/api/messages")[0], 401)
        self.assertEqual(self.get("/api/stats", cookie=True)[0], 403)       # an agent with the cookie reads nothing


if __name__ == "__main__":
    unittest.main()
