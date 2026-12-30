"""The offline cycle report's --by-engine and --json views, checked against a real SQLite board.db and ledgers.
Run:  python -I tests/test_cycle_time_report.py
"""
import contextlib
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-cycle-time-report-test-"))
os.environ["BOARD_DATA"] = str(TMP)
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board.db import SqliteBoardStore

SCRIPT = HERE / "scripts" / "cycle_time_report.py"
BASE = 1_767_225_600
MIN = 60


def iso(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def thread(n, minutes):
    """A work thread requested at BASE and rejected `minutes` later, so its end-to-end time is exactly that."""
    return {"id": f"T{n}", "uuid": f"00000000-0000-4000-8000-{n:012d}", "kind": "work", "status": "done", "created": iso(BASE),
            "requestedAt": BASE, "receivedAt": BASE + MIN, "firstStartedAt": BASE + 2 * MIN, "outcome": "rejected",
            "rejectedAt": BASE + minutes * MIN, "closedAt": BASE + minutes * MIN}


def start(run, tid, engine, tier, size, at):
    return {"ev": "start", "run": run, "thread": tid, "kind": "work", "engine": engine, "serviceTier": tier,
            "size": size, "sizeSource": "triage", "at": BASE + at * MIN}


def end(run, at, tokens):
    row = {"ev": "end", "run": run, "end": BASE + at * MIN, "outcome": "answered"}
    return {**row, "tokens": tokens} if tokens is not None else row


def snapshot(name, threads, ledger):
    data = TMP / name
    data.mkdir()
    SqliteBoardStore(data / "board.db").write_state({"threads": {t["id"]: t for t in threads}, "messages": [], "permissions": []})
    (data / "usage.jsonl").write_text("".join(json.dumps(r) + "\n" for r in ledger), encoding="utf-8")
    (data / "decisions-2026-01.jsonl").write_text("", encoding="utf-8")
    return data


def run_report(data, *flags):
    env = {k: v for k, v in os.environ.items() if k != "BOARD_DATA"}
    return subprocess.run([sys.executable, "-I", str(SCRIPT), "--data", str(data), *flags], env=env, timeout=90,
                          capture_output=True, text=True)


def cells(report, engine):
    [row] = [e for e in report["engines"] if e["engine"] == engine]
    return row, {(c["serviceTier"], c["complexity"]): c for c in row["cells"]}


class ByEngine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        threads = [thread(1, 20), thread(2, 40), thread(3, 30), thread(4, 50), thread(5, 10)]
        ledger = [
            # claude, priority x medium: 10 min / 6000 tokens and 5 min / 6000 tokens
            start("c1", "T1", "claude", "priority", "medium", 2), end("c1", 12, 6000),
            start("c2", "T2", "claude", "priority", "medium", 2), end("c2", 7, 6000),
            # codex, normal x small: one measured run, one that never reported an end time
            start("x1", "T3", "codex", "normal", "small", 2), end("x1", 22, 20_000),
            start("x2", "T3", "codex", "normal", "small", 3),
            # antigravity ran but reported no tokens
            start("a1", "T4", "antigravity", "normal", "large", 2), end("a1", 32, None),
            # a thread that used two engines belongs to neither engine's thread counts
            start("m1", "T5", "claude", "normal", "small", 2), end("m1", 4, 1000),
            start("m2", "T5", "codex", "normal", "small", 5), end("m2", 8, 3000),
        ]
        cls.data = snapshot("mixed-fleet", threads, ledger)
        cls.report = json.loads(run_report(cls.data, "--by-engine", "--json").stdout)

    def test_claude_cell_reconciles_to_the_fixture_arithmetic(self):
        row, by_cell = cells(self.report, "claude")
        cell = by_cell["priority", "medium"]
        self.assertEqual((cell["threads"], cell["starts"], cell["measuredRuns"]), (2, 2, 2))
        self.assertEqual((cell["tokens"], cell["activeMinutes"]), (12_000, 15))
        self.assertEqual(cell["pooledTokensPerMinute"], 800)
        self.assertAlmostEqual(cell["pooledMinutesPerMillionTokens"], 1250)
        # per run: 600 and 1200 tokens/min -> median 900; 1/600 and 1/1200 min/token -> 1666.67 and 833.33
        self.assertEqual(cell["perRun"]["tokensPerMinute"]["median"], 900)
        self.assertAlmostEqual(cell["perRun"]["minutesPerMillionTokens"]["median"], 1250)
        end_to_end = cell["endToEndMinutes"]
        self.assertEqual((end_to_end["n"], end_to_end["unreported"], end_to_end["median"], end_to_end["status"]),
                         (2, 0, 30, "measured"))
        self.assertEqual(end_to_end["p90"], 40)
        self.assertEqual(cell["status"], "measured")
        # the engine total adds the other cell (T5 is mixed, so it is not in this engine's counts)
        self.assertEqual((row["starts"], row["episodes"]), (3, 2))
        self.assertEqual(row["tokens"], 13_000)      # plus T5's claude run, in a cell with no unmixed thread

    def test_missing_end_and_missing_tokens_are_named_not_guessed(self):
        _, codex = cells(self.report, "codex")
        cell = codex["normal", "small"]
        self.assertEqual((cell["starts"], cell["measuredRuns"], cell["tokens"], cell["activeMinutes"]),
                         (3, 2, 23_000, 23))      # T5's codex run counts as a run here, though T5 is a mixed thread
        self.assertEqual(cell["exclusions"], {"endUnreported": 1})
        self.assertEqual(cell["pooledTokensPerMinute"], 1000)
        self.assertEqual((cell["threads"], cell["perRun"]["tokensPerMinute"]["n"], cell["perRun"]["tokensPerMinute"]["unreported"]),
                         (1, 2, 1))
        _, agy = cells(self.report, "antigravity")
        cell = agy["normal", "large"]
        self.assertEqual((cell["status"], cell["tokens"], cell["pooledTokensPerMinute"]), ("unreported", None, None))
        self.assertEqual(cell["exclusions"], {"tokensUnreported": 1})
        self.assertEqual(cell["perRun"]["tokensPerMinute"]["n"], 0)

    def test_every_figure_reconciles_to_the_unsplit_report(self):
        recon = self.report["reconciliation"]
        self.assertEqual((recon["ok"], recon["problems"]), (True, []))
        self.assertEqual(self.report["episodes"], 5)
        self.assertEqual(self.report["mixedEngineEpisodes"], 1)
        plain = json.loads(run_report(self.data).stdout)
        self.assertEqual(plain["episodes"], 5)
        total = {k: sum(e[k] or 0 for e in self.report["engines"]) for k in ("starts", "measuredRuns", "tokens")}
        burn = {k: sum(g["burn"][k] or 0 for g in plain["groups"]) for k in ("starts", "measuredRuns", "tokens")}
        self.assertEqual(total, burn)
        self.assertEqual(burn, {"starts": 7, "measuredRuns": 5, "tokens": 36_000})

    def test_an_engine_without_launches_reads_not_measured(self):
        data = snapshot("claude-only", [thread(1, 20)], [start("c1", "T1", "claude", "normal", "small", 2), end("c1", 12, 5000)])
        report = json.loads(run_report(data, "--by-engine", "--json").stdout)
        self.assertEqual([e["engine"] for e in report["engines"]], ["claude", "codex", "antigravity"])
        for name in ("codex", "antigravity"):
            row, _ = cells(report, name)
            self.assertEqual((row["status"], row["cells"], row["tokens"], row["pooledTokensPerMinute"]),
                             ("not measured", [], None, None))
        row, _ = cells(report, "claude")
        self.assertEqual((row["status"], row["tokens"], row["activeMinutes"]), ("measured", 5000, 10))

    def test_table_output_and_engine_filter(self):
        shown = run_report(self.data, "--by-engine")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn("reconciliation ok", shown.stdout)
        self.assertIn("unreported", shown.stdout)
        self.assertNotIn('"engines"', shown.stdout)
        only = json.loads(run_report(self.data, "--by-engine", "--json", "--engine", "codex").stdout)
        self.assertEqual([e["engine"] for e in only["engines"]], ["codex"])
        self.assertTrue(only["reconciliation"]["ok"])

    def test_inputs_are_never_modified(self):
        names = ("board.db", "usage.jsonl", "decisions-2026-01.jsonl")
        before = {n: (self.data / n).read_bytes() for n in names}
        before_files = sorted(p.name for p in self.data.iterdir())
        self.assertEqual(run_report(self.data, "--by-engine", "--json").returncode, 0)
        self.assertEqual({n: (self.data / n).read_bytes() for n in names}, before)
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), before_files)


class ExitCodes(unittest.TestCase):
    def test_plain_report_and_json_flag_match(self):
        data = snapshot("plain", [thread(1, 20)], [start("c1", "T1", "claude", "normal", "small", 2), end("c1", 12, 5000)])
        plain, flagged = run_report(data), run_report(data, "--json")
        self.assertEqual((plain.returncode, flagged.returncode), (0, 0))
        self.assertEqual(json.loads(plain.stdout), json.loads(flagged.stdout))

    def test_bad_input_exits_two_with_a_message(self):
        data = snapshot("bad-input", [thread(1, 20)], [])
        for flags in (("--by-engine", "--from", "yesterday"), ("--by-engine", "--tier", "bogus"), ("--bogus",)):
            result = run_report(data, *flags)
            self.assertEqual(result.returncode, 2, flags)
            self.assertEqual(result.stdout, "", flags)
            self.assertTrue(result.stderr.strip(), flags)
        missing = run_report(TMP / "nowhere", "--by-engine")
        self.assertEqual(missing.returncode, 2)
        self.assertIn("board.db unavailable", missing.stderr)

    def test_a_split_that_loses_a_run_fails_reconciliation_and_exits_three(self):
        # A measurements stub whose engine-filtered reports lose a run: the split no longer adds up.
        sys.path.insert(0, str(HERE / "scripts"))
        import cycle_time_report

        burn = {"starts": 2, "measuredRuns": 2, "tokens": 10, "activeMinutes": 1, "exclusions": {},
                "pooledTokensPerMinute": 10, "pooledMinutesPerMillionTokens": 1,
                "tokensPerMinute": {}, "minutesPerMillionTokens": {}}
        group = {"serviceTier": "normal", "complexity": "small", "kind": "work", "reopened": False, "threads": 1,
                 "episodes": 1, "stages": {}, "burn": burn, "strata": [{"engine": "claude"}]}

        whole = {"tokenBasis": "x", "tierSource": "requested", "filters": {}, "coverage": {}, "episodes": 1}

        class Stub:
            @staticmethod
            def cycle_times(folder, query, database=None):
                if query.get("engine") == ["unreported"]:
                    return dict(whole, groups=[])
                lost = dict(group, burn=dict(burn, starts=1, tokens=5)) if query.get("engine") else group
                return dict(whole, groups=[lost])

        report = cycle_time_report.by_engine(Stub, ("claude",), TMP, {}, TMP / "board.db")
        self.assertFalse(report["reconciliation"]["ok"])
        self.assertTrue(any("starts" in p for p in report["reconciliation"]["problems"]))
        self.assertTrue(any("tokens" in p for p in report["reconciliation"]["problems"]))
        data = snapshot("exit-three", [thread(1, 20)], [])
        argv = ["cycle_time_report.py", "--data", str(data), "--by-engine", "--json"]
        with mock.patch.dict(os.environ), mock.patch.object(sys, "argv", argv), \
                mock.patch.object(cycle_time_report, "by_engine", return_value=report), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as code:
                cycle_time_report.main()
        self.assertEqual(code.exception.code, cycle_time_report.EXIT_RECONCILE)
        self.assertEqual(cycle_time_report.EXIT_RECONCILE, 3)
        self.assertIn("reconciliation failed", err.getvalue())


if __name__ == "__main__":
    unittest.main()
