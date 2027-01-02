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
