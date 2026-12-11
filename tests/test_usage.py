"""The run ledger (board/usage.py): what a run's lines say, the backfill from old logs, and the dashboard's counts.
No agent runs. Run:  python -I tests\\test_usage.py
"""
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-usage-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, runs, store, usage
assert config.DATA == TMP, "tests must never touch the real data folder"


def stamp(at):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


class Ledger(unittest.TestCase):
    def setUp(self):
        usage.LEDGER = TMP / f"usage-{self._testMethodName}.jsonl"
        usage._repo_cache.clear()

    def test_start_update_end_merge_into_one_run(self):
        t = {"id": "T5", "engine": "codex", "effort": "medium", "cwd": str(TMP), "model": "gpt-x"}
        with mock.patch.object(usage, "repo_of", return_value="osnova-gmbh/board"):
            usage.record_start("T5", "r1", t, {"id": "m1"})
        usage.seen("r1", {"type": "system", "subtype": "init", "model": "claude-opus-5-5"})
        usage.record_end("r1", {"state": "answered", "cost": 0.5})
        got, filled = usage.load()
        self.assertFalse(filled)
        r = got["r1"]
        self.assertEqual((r["thread"], r["engine"], r["effort"], r["repo"], r["where"], r["kind"], r["msg"]),
                         ("T5", "codex", "medium", "osnova-gmbh/board", "local", "work", "m1"))
        self.assertEqual(r["model"], "claude-opus-5-5")          # what the run's own log says wins
        self.assertEqual((r["outcome"], r["cost"]), ("answered", 0.5))

    def test_kinds_engines_and_where(self):
        self.assertEqual(usage.kind_of("ORCH", {}), "orchestrator")
        self.assertEqual(usage.kind_of("T1", {"kind": "review"}), "review")
        self.assertEqual(usage.kind_of("T1", {"kind": "probe"}), "probe")
        self.assertEqual(usage.kind_of("T1", {}), "work")
        self.assertEqual(usage.effort_of({"engine": "claude", "effort": "high"}), "default")
        self.assertEqual(usage.effort_of({"engine": "pi", "effort": "low"}), "low")
        self.assertEqual(usage.model_of({"engine": "claude", "model": "gpt-6-astra"}), "")
        self.assertTrue(usage.model_of({"engine": "claude", "cloud": True}).startswith("claude-"))
        usage.seen("r2", {"type": "board.cloud", "session": "s"})
        self.assertEqual(usage.load()[0]["r2"]["where"], "cloud")

    def test_repository_names(self):
        self.assertEqual(usage._repo_name("https://github.com/osnova-gmbh/board.git"), "osnova-gmbh/board")
        self.assertEqual(usage._repo_name("git@github.com:osnova-gmbh/agent-db.git"), "osnova-gmbh/agent-db")
        self.assertEqual(usage._repo_name("https://x:secret@github.com/o/r"), "o/r")
        self.assertEqual(usage.repo_of(r"C:\nowhere\proj\.worktrees\feat"), "folder: proj")
        self.assertEqual(usage.repo_of(""), "(no folder)")
        self.assertEqual(usage.repo_of("nowhere/proj2"), "folder: proj2")   # relative: never looked up from here

    def test_a_review_run_names_its_own_engine(self):
        self.assertEqual(runs.launch_facts([config.CLAUDE, "-p"]), {"engine": "claude", "model": "", "effort": "default"})
        self.assertEqual(runs.launch_facts(["codex", "exec", "--json", "-m", "gpt-y", "-c", "model_reasoning_effort=xhigh", "p"]),
                         {"engine": "codex", "model": "gpt-y", "effort": "xhigh"})
        self.assertEqual(runs.launch_facts(["codex", "exec", "p"])["model"], "codex (default)")

    def test_a_broken_ledger_never_stops_a_run(self):
        usage.LEDGER = TMP / "no-such-dir" / "usage.jsonl"
        usage.record_start("T5", "r1", {"cwd": ""})            # no exception
        usage.record_end("r1", {"state": "answered"})


class Backfill(unittest.TestCase):
    def setUp(self):
        usage.LEDGER = TMP / f"usage-{self._testMethodName}.jsonl"
        self.logs = TMP / f"logs-{self._testMethodName}"
        self.logs.mkdir()

    def log(self, name, lines):
        (self.logs / name).write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

    def test_old_logs_become_runs_with_their_guesses_named(self):
        now = time.time()
        self.log("T1-aaaa1111.jsonl", [{"type": "system", "subtype": "hook_started"},
                                       {"type": "system", "subtype": "init", "model": "claude-opus-5-5", "cwd": str(TMP)}])
        self.log("T2-bbbb2222.jsonl", [{"type": "thread.started", "thread_id": "x"}, {"type": "turn.started"}])
        self.log("T3-cccc3333.jsonl", [{"type": "board.cloud", "session": "s"}, {"type": "assistant"}])
        self.log("GONE-dddd4444.jsonl", [{"type": "assistant"}])
        state = {"threads": {"T1": {"engine": "claude", "cwd": "elsewhere"},
                             "T2": {"engine": "codex", "effort": "low", "model": "gpt-z", "cwd": str(TMP), "kind": "review"},
                             "T3": {"engine": "claude", "cloud": True, "cwd": str(TMP)}},
                 "messages": [{"id": "m1", "thread": "T1", "startedAt": stamp(now), "state": "answered", "cost": 1.25}]}
        rows = {r["run"]: r for r in usage.backfill(state, logs=self.logs, archive=TMP / "none", known=["eeee"])}
        self.assertEqual(set(rows), {"aaaa1111", "bbbb2222", "cccc3333", "dddd4444"})
        a = rows["aaaa1111"]
        self.assertEqual((a["engine"], a["model"], a["cwd"], a["kind"], a["msg"], a["outcome"], a["cost"]),
                         ("claude", "claude-opus-5-5", str(TMP), "work", "m1", "answered", 1.25))
        self.assertNotIn("guessed", a)                         # everything came from its own log
        b = rows["bbbb2222"]
        self.assertEqual((b["engine"], b["model"], b["effort"], b["kind"]), ("codex", "gpt-z", "low", "review"))
        self.assertEqual(set(b["guessed"]), {"model", "effort", "cwd"})
        self.assertEqual(rows["cccc3333"]["where"], "cloud")
        self.assertIn("kind", rows["dddd4444"]["guessed"])
        self.assertTrue(all(r["backfilled"] for r in rows.values()))

    def test_backfill_runs_once_and_skips_runs_the_ledger_has(self):
        self.log("T1-aaaa1111.jsonl", [{"type": "assistant"}])
        self.log("T1-ffff9999.jsonl", [{"type": "assistant"}])
        usage.record_start("T1", "ffff9999", {"cwd": ""})
        store.state.setdefault("threads", {})
        store.state.setdefault("messages", [])
        with mock.patch.object(config, "LOGS", self.logs):
            usage.ensure_backfill()
            usage.ensure_backfill()
        lines = [json.loads(x) for x in usage.LEDGER.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([x.get("run") for x in lines if x.get("backfilled")], ["aaaa1111"])
        self.assertEqual(sum(1 for x in lines if x["ev"] == "backfill"), 1)


class Stats(unittest.TestCase):
    NOW = time.mktime((2026, 12, 11, 15, 30, 0, 0, 0, -1))

    def runs(self):
        h, d = 3600, 86400
        return {
            "a": {"run": "a", "thread": "T1", "at": self.NOW - 10, "engine": "claude", "model": "claude-opus-5-5", "repo": "o/board", "where": "local", "kind": "work", "effort": "default"},
            "b": {"run": "b", "thread": "T1", "at": self.NOW - 2 * h, "engine": "claude", "model": "claude-opus-5-5", "repo": "o/board", "where": "local", "kind": "work", "effort": "default"},
            "c": {"run": "c", "thread": "T2", "at": self.NOW - 2 * h, "engine": "codex", "model": "gpt-x", "repo": "o/core", "where": "local", "kind": "review", "effort": "high", "backfilled": True, "guessed": ["model"]},
            "d": {"run": "d", "thread": "T3", "at": self.NOW - 3 * d, "engine": "claude", "model": "", "repo": "o/core", "where": "cloud", "kind": "work", "effort": "default"},
            "e": {"run": "e", "thread": "T4", "at": self.NOW - 40 * d, "engine": "pi", "model": "p", "repo": "o/x", "where": "local", "kind": "work", "effort": "low"},
        }

    def test_day_is_24_hourly_bars_with_threads(self):
        s = usage.stats("day", "engine", runs=self.runs(), now=self.NOW)
        self.assertEqual(len(s["buckets"]), 24)
        self.assertEqual(s["totals"], {"threads": 2, "runs": 3, "perThread": 1.5, "backfilled": 1})
        series = {x["key"]: x["counts"] for x in s["series"]}
        self.assertEqual(series["claude"][-1], 1)              # this hour
        self.assertEqual(series["claude"][-3], 1)
        self.assertEqual(series["codex"][-3], 1)
        self.assertEqual(s["buckets"][-3]["threads"], 2)

    def test_week_month_breakdown_and_filters(self):
        s = usage.stats("week", "repo", runs=self.runs(), now=self.NOW)
        self.assertEqual(len(s["buckets"]), 7)
        self.assertEqual(s["totals"]["runs"], 4)
        self.assertEqual([(b["value"], b["runs"], b["threads"]) for b in s["breakdown"]], [("o/board", 2, 1), ("o/core", 2, 2)])
        self.assertEqual(s["options"]["where"], ["cloud", "local"])
        f = usage.stats("week", "model", {"repo": ["o/core"], "nonsense": ["x"]}, runs=self.runs(), now=self.NOW)
        self.assertEqual(f["totals"]["runs"], 2)
        self.assertEqual({b["value"]: b["guessed"] for b in f["breakdown"]}, {"gpt-x": 1, "(unknown)": 0})
        self.assertEqual(f["filters"], {"repo": ["o/core"]})
        self.assertEqual(usage.stats("month", "engine", runs=self.runs(), now=self.NOW)["totals"]["runs"], 4)

    def test_unknown_period_and_dimension_fall_back(self):
        s = usage.stats("year", "secret", runs={}, now=self.NOW)
        self.assertEqual((s["period"], s["by"], s["totals"]["runs"], s["totals"]["perThread"]), ("week", "engine", 0, 0))

    def test_no_prompt_or_answer_reaches_the_page(self):
        r = self.runs()
        r["a"]["text"] = "the user's secret prompt"
        self.assertNotIn("secret prompt", json.dumps(usage.stats("day", "kind", runs=r, now=self.NOW)))


if __name__ == "__main__":
    unittest.main()
