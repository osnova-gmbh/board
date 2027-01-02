"""Performance and latency numbers (board/perfstats.py) and their route, GET /api/stats/performance.
Run:  python -I tests\\test_perfstats.py
"""
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-perf-test-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, perfstats
assert config.DATA == TMP / "data", "tests must never touch the real data folder"

NOW = time.mktime((2026, 12, 11, 12, 0, 0, 0, 0, -1))
HOUR = 3600


def stamp(at):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def run(at, secs, engine="claude", outcome="answered"):
    return {"at": at, "end": at + secs, "engine": engine, "outcome": outcome}


class Percentile(unittest.TestCase):
    def test_nearest_rank(self):
        self.assertIsNone(perfstats.percentile([], 0.5))
        self.assertEqual(perfstats.percentile([5], 0.95), 5)
        values = list(range(1, 101))
        self.assertEqual(perfstats.percentile(values, 0.5), 50)
        self.assertEqual(perfstats.percentile(values, 0.95), 95)
        self.assertEqual(perfstats.percentile([3, 1, 2], 0.5), 2)


class Edges(unittest.TestCase):
    def test_a_run_that_began_before_the_window_still_finishes_inside_it(self):
        edge = perfstats.report({}, [], "day", NOW)["buckets"][0]["at"]
        runs = {"x": run(edge - 1, 2)}                       # starts one second before, ends one second inside
        out = perfstats.report(runs, [], "day", NOW)
        self.assertEqual(sum(b["started"] for b in out["buckets"]), 0)
        self.assertEqual(sum(b["finished"] for b in out["buckets"]), 1)
        self.assertEqual(out["buckets"][0]["finished"], 1)
        self.assertEqual(out["engines"], [])                 # health follows the runs that started in the window
        failing = perfstats.report({"y": run(edge - 1, 2, outcome="failed")}, [], "day", NOW)
        self.assertEqual(failing["buckets"][0]["failed"], 1)

    def test_a_run_that_ends_after_the_window_is_a_start_only(self):
        out = perfstats.report({"x": run(NOW - 5, 7200)}, [], "day", NOW)
        self.assertEqual((sum(b["started"] for b in out["buckets"]), sum(b["finished"] for b in out["buckets"])), (1, 0))


@unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset")
class ClockChanges(unittest.TestCase):
    def setUp(self):
        self._tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        self.addCleanup(self._restore)

    def _restore(self):
        if self._tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self._tz
        time.tzset()

    def local(self, y, mo, d, h=0, mi=0):
        return time.mktime((y, mo, d, h, mi, 0, 0, 0, -1))

    def check(self, now, days):
        """An event just after each local midnight is in that day's bucket, one just before it in the day before's."""
        out = perfstats.report({}, [], "week", now)
        labels = [b["label"] for b in out["buckets"]]
        runs = {}
        for i, (y, mo, d) in enumerate(days):
            runs[f"a{i}"] = run(self.local(y, mo, d, 0, 10), 1)
            runs[f"b{i}"] = run(self.local(y, mo, d, 23, 50), 1)
        out = perfstats.report(runs, [], "week", now)
        self.assertEqual(labels[-len(days):], [time.strftime("%b %d", time.localtime(self.local(*d, 12))) for d in days])
        for b in out["buckets"][-len(days):]:
            self.assertEqual(b["started"], 2, out["buckets"])          # the 00:10 and the 23:50 of that one day
        self.assertEqual(sum(b["started"] for b in out["buckets"]), 2 * len(days))

    def test_spring_forward_day_of_23_hours(self):
        self.check(self.local(2026, 3, 10, 12), [(2026, 3, 7), (2026, 3, 8), (2026, 3, 9), (2026, 3, 10)])

    def test_fall_back_day_of_25_hours(self):
        self.check(self.local(2026, 11, 3, 12), [(2026, 10, 31), (2026, 11, 1), (2026, 11, 2), (2026, 11, 3)])

    def test_the_last_bucket_reaches_the_next_local_midnight(self):
        now = self.local(2026, 11, 1, 12)                    # the 25-hour day itself
        late = self.local(2026, 11, 1, 23, 59)
        out = perfstats.report({"z": run(late, 1)}, [], "week", now)
        self.assertEqual(out["buckets"][-1]["started"], 1)


class Report(unittest.TestCase):
    def test_throughput_health_and_latency(self):
        runs = {"a": run(NOW - HOUR * 2, 600), "b": run(NOW - HOUR * 2 + 5, 60, "codex", "failed"),
                "c": run(NOW - HOUR * 2 + 9, 120, "codex"), "old": run(NOW - 40 * 86400, 5),
                "open": {"at": NOW - 600, "engine": "claude"}, "junk": {"at": "x"}}
        decisions = [{"source": "engine", "engine_secs": s, "at": stamp(NOW - HOUR * 2)} for s in (1, 2, 3, 4, 10)]
        decisions += [{"source": "orchestrator", "engine_secs": 99, "at": stamp(NOW - HOUR * 2)},
                      {"source": "engine", "engine_secs": "slow", "at": stamp(NOW - HOUR * 2)},
                      {"source": "engine", "engine_secs": -3, "at": stamp(NOW - HOUR * 2)},
                      {"source": "engine", "engine_secs": 7, "at": stamp(NOW - 30 * 86400)}]
        out = perfstats.report(runs, decisions, "day", NOW)
        self.assertEqual(len(out["buckets"]), 24)
        self.assertEqual(sum(b["started"] for b in out["buckets"]), 4)        # the old run and the junk one are out
        self.assertEqual(sum(b["finished"] for b in out["buckets"]), 3)       # the open run has not finished
        self.assertEqual(sum(b["failed"] for b in out["buckets"]), 1)
        self.assertEqual(out["latency"], {"n": 5, "p50": 3, "p95": 10})
        self.assertEqual(sum(b["decisions"] for b in out["buckets"]), 5)
        by = {e["engine"]: e for e in out["engines"]}
        self.assertEqual((by["codex"]["runs"], by["codex"]["failed"], by["codex"]["failRate"]), (2, 1, 0.5))
        self.assertEqual(by["claude"]["finished"], 1)
        self.assertEqual(by["claude"]["medianSecs"], 600)
        self.assertEqual(out["engines"][0]["engine"] in ("claude", "codex"), True)
        json.dumps(out, allow_nan=False)

    def test_empty_and_unknown_period(self):
        out = perfstats.report({}, [], "bogus", NOW)
        self.assertEqual(out["period"], "week")
        self.assertEqual(len(out["buckets"]), 7)
        self.assertEqual(out["latency"], {"n": 0, "p50": None, "p95": None})
        self.assertEqual(out["engines"], [])

    def test_concurrent_reads_do_not_interfere(self):
        runs = {str(i): run(NOW - i * 60, 30) for i in range(500)}
        decisions = [{"source": "engine", "engine_secs": i % 9, "at": stamp(NOW - i * 30)} for i in range(500)]
        results, errors = [], []

        def work():
            try:
                results.append(json.dumps(perfstats.report(runs, decisions, "week", NOW), sort_keys=True))
            except Exception as e:      # pragma: no cover
                errors.append(e)

        threads = [threading.Thread(target=work) for _ in range(8)]
        [t.start() for t in threads]
        [t.join(30) for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(len(set(results)), 1)


if __name__ == "__main__":
    unittest.main()
