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
from board import config, reviews, runs, store, usage, web
assert config.DATA == TMP, "tests must never touch the real data folder"


def stamp(at):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


# This host's free memory is not under test here: a busy runner under the local_free_mb_min floor would cap local runs
# (runs.memory_short) and make these checks depend on the machine. The memory floor itself is not what these tests check.
_MEMORY = mock.patch.object(runs, "memory_short", return_value=False)


def setUpModule():
    _MEMORY.start()


def tearDownModule():
    _MEMORY.stop()


class Ledger(unittest.TestCase):
    def setUp(self):
        usage.LEDGER = TMP / f"usage-{self._testMethodName}.jsonl"
        usage._repo_cache.clear()

    def test_finished_run_ext_uses_reported_facts_and_own_tokens(self):
        import sqlite3
        with mock.patch.object(usage, "now_s", side_effect=[100, 102.5]):
            usage.record_start("T5", "telemetry", {"cloud": True}, engine="codex", model="initial", effort="high")
            usage.seen("telemetry", {"type": "board.engine", "model": "actual"})
            counts = usage.TokenCount()
            counts.add("actual", 10, 2, 5, 6, 0.25)
            usage.record_end("telemetry", {"id": "m1", "state": "answered"}, counts)
        with sqlite3.connect(TMP / "board.db") as con:
            row = con.execute("SELECT payload_json FROM audit_events WHERE correlation_id='telemetry' AND causation_id='m1'").fetchone()
        self.assertEqual(json.loads(row[0])["ext"], dict(engine="codex", model="actual", reasoning_effort="high", cloud=True,
                         input_tokens=12, output_tokens=5, cached_tokens=6, cost_usd=0.25, duration_ms=2500))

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
        # a local Claude run is started with the thread's effort and a model: the ledger says both, never "default"
        self.assertEqual(usage.effort_of({"engine": "claude", "effort": "xhigh"}), "xhigh")
        self.assertEqual(usage.effort_of({"engine": "claude"}), "medium")       # on Opus: Opus's default effort
        self.assertEqual(usage.effort_of({"engine": "claude", "effort": "ultra"}), "max")
        self.assertEqual(usage.effort_of({"engine": "pi", "effort": "low"}), "low")
        self.assertEqual(usage.model_of({"engine": "claude", "model": "gpt-6-astra"}), "claude-opus-5-5")
        self.assertEqual(usage.model_of({"engine": "claude", "model": "sonnet"}), "claude-sonnet-5-5")
        self.assertTrue(usage.model_of({"engine": "claude", "cloud": True}).startswith("claude-"))
        usage.seen("r2", {"type": "board.cloud", "session": "s"})
        self.assertEqual(usage.load()[0]["r2"]["where"], "cloud")

    def test_repository_names(self):
        self.assertEqual(usage._repo_name("https://github.com/osnova-gmbh/board.git"), "osnova-gmbh/board")
        self.assertEqual(usage._repo_name("git@github.com:osnova-gmbh/agent-db.git"), "osnova-gmbh/agent-db")
        self.assertEqual(usage._repo_name("https://x:secret@github.com/o/r"), "o/r")
        self.assertEqual(usage._repo_name("https://ghp_TOKEN@example.com/repo"), "")     # never the sign-in or the host
        self.assertEqual(usage._repo_name("ssh://git@host:22/o/r.git"), "o/r")
        for local in ("C:/repos/foo", "/srv/git/foo", "file:///c/x/y", "../foo", "C:\\repos\\foo"):
            self.assertEqual(usage._repo_name(local), "")
        # a sign-in never reaches the name: userinfo in a URL, the user of the scp form, with one path part or two
        for signed in ("https://ghp_TOKEN@example.com/repo", "https://ghp_TOKEN@example.com/repo.git/",
                       "ghp_TOKEN@example.com:repo", "https://user:ghp_TOKEN@example.com/o/r", "ghp_TOKEN@github.com:o/r.git"):
            self.assertNotIn("ghp_TOKEN", usage._repo_name(signed))
        self.assertEqual(usage._repo_name("https://user:ghp_TOKEN@example.com/o/r"), "o/r")
        self.assertEqual(usage._repo_name("ghp_TOKEN@github.com:o/r.git"), "o/r")
        self.assertEqual(usage._repo_name("github.com:o/r"), "o/r")
        self.assertEqual(usage._repo_name("https://[broken/o/r"), "")

    def test_an_old_ledger_line_with_a_sign_in_is_never_shown(self):
        lines = [{"ev": "start", "run": "r1", "thread": "T1", "at": time.time() - 60, "repo": "ghp_TOKEN@example.com/repo",
                  "cwd": r"C:\nowhere\proj"},
                 {"ev": "start", "run": "r2", "thread": "T1", "at": time.time() - 30, "repo": "https://x@h/o/r"}]
        usage.LEDGER.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
        got = usage.load()[0]
        self.assertEqual(got["r1"]["repo"], "folder: proj")
        self.assertEqual(got["r2"]["repo"], "(unknown)")
        self.assertNotIn("ghp_TOKEN", json.dumps(usage.stats("week", "repo", runs=got)))
        self.assertEqual(usage.repo_of(r"C:\nowhere\proj\.worktrees\feat"), "folder: proj")
        self.assertEqual(usage.repo_of(""), "(no folder)")
        self.assertEqual(usage.repo_of("nowhere/proj2"), "folder: proj2")   # relative: never looked up from here

    def test_a_review_run_names_its_own_engine(self):
        # no --model or --effort: left open (usage.missing names it) until the engine's own report fills it (usage.seen)
        self.assertEqual(runs.launch_facts([config.CLAUDE, "-p"]), {"engine": "claude", "model": "", "effort": ""})
        self.assertEqual(runs.launch_facts([config.CLAUDE, "-p", "--model", "claude-fable-5-2", "--effort", "xhigh"]),
                         {"engine": "claude", "model": "claude-fable-5-2", "effort": "xhigh"})
        self.assertEqual(runs.launch_facts([config.CLAUDE, "-p", "--effort", "low"])["effort"], "low")
        self.assertEqual(runs.launch_facts(["codex", "exec", "--json", "-m", "gpt-y", "-c", "model_reasoning_effort=xhigh", "p"]),
                         {"engine": "codex", "model": "gpt-y", "effort": "xhigh", "serviceTier": "normal"})
        self.assertEqual(runs.launch_facts(["codex", "exec", "p"])["model"], "")

    def test_every_engine_records_what_its_command_line_asks_for(self):
        claude = [config.CLAUDE, "-p", "--model", "claude-sonnet-5-5", "--effort", "medium"]
        self.assertEqual(runs.launch_facts(["python", "steer_runner.py", "run.json"], {"engine": "claude", "argv": claude}),
                         {"engine": "claude", "model": "claude-sonnet-5-5", "effort": "medium"})
        pi = ["pi", "--mode", "rpc", "--thinking", "xhigh", "--model", "openrouter/x/y"]
        self.assertEqual(runs.launch_facts([], {"engine": "pi", "argv": pi}),
                         {"engine": "pi", "model": "openrouter/x/y", "effort": "xhigh"})
        agy = ["agy", "--model", "gemini-z", "--effort", "max"]
        self.assertEqual(runs.launch_facts([], {"engine": "antigravity", "argv": agy}),
                         {"engine": "antigravity", "model": "gemini-z", "effort": "max"})
        self.assertEqual(runs.launch_facts([], {"engine": "antigravity", "argv": ["agy", "--model", "gemini-z-low"]})["effort"],
                         "low")
        self.assertEqual(runs.launch_facts([], {"codex": "codex", "model": "gpt-q", "effort": "medium", "tier": "priority"}),
                         {"engine": "codex", "model": "gpt-q", "effort": "medium", "serviceTier": "priority"})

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

    def test_a_copied_log_keeps_its_day(self):
        # a copy keeps the last write but gets a new creation time: the run stays on the day it ran
        self.log("T1-aaaa1111.jsonl", [{"type": "assistant"}])
        old = time.time() - 10 * 86400
        os.utime(self.logs / "T1-aaaa1111.jsonl", (old, old))
        rows = usage.backfill({"threads": {}, "messages": []}, logs=self.logs, archive=TMP / "none")
        self.assertAlmostEqual(rows[0]["at"], old, delta=2)
        self.assertGreaterEqual(rows[0]["end"], rows[0]["at"])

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


class Race(unittest.TestCase):
    def setUp(self):
        usage.LEDGER = TMP / f"usage-{self._testMethodName}.jsonl"

    def test_a_run_that_starts_during_the_backfill_keeps_its_own_lines(self):
        live = {"ev": "start", "run": "r1", "thread": "T1", "at": 100.0, "engine": "codex", "model": "gpt-x"}
        old = {"ev": "start", "run": "r1", "thread": "T1", "at": 5.0, "engine": "claude", "model": "", "backfilled": True,
               "guessed": ["model"]}
        for order in ([live, old], [old, live]):
            usage.LEDGER.write_text("".join(json.dumps(x) + "\n" for x in order), encoding="utf-8")
            r = usage.load()[0]["r1"]
            self.assertEqual((r["at"], r["engine"], r["model"]), (100.0, "codex", "gpt-x"))
            self.assertNotIn("backfilled", r)
            self.assertNotIn("guessed", r)


class Hooks(unittest.TestCase):
    """The ledger lines a real start, log and end write (runs.py), and the page's route (web.py)."""
    def setUp(self):
        usage.LEDGER = TMP / f"usage-{self._testMethodName}.jsonl"
        store.state["threads"], store.state["messages"] = {}, []

    def test_start_model_and_end_of_a_run(self):
        t = {"id": "T7", "title": "x", "engine": "claude", "run": "idle", "status": "idle", "cwd": str(TMP), "options": []}
        store.state["threads"]["T7"] = t
        msg = {"id": "m7", "thread": "T7", "text": "go", "state": "queued", "at": store.now()}
        store.state["messages"].append(msg)

        class P:
            pid = 999_999
        with mock.patch.object(runs, "spawn", return_value=P()), mock.patch.object(runs.threading, "Thread"),                 mock.patch.object(store, "save_and_push"):
            runs.start_run("T7", msg)
        rid = t["runId"]
        start = usage.load()[0][rid]
        self.assertEqual((start["thread"], start["engine"], start["kind"], start["where"], start["msg"]),
                         ("T7", "claude", "work", "local", "m7"))
        # the model and effort it was started with, from its own command line
        self.assertEqual((start["model"], start["effort"]), ("claude-opus-5-5", "medium"))   # Opus's default effort
        argv = json.loads((config.DATA / "runs" / f"T7-{rid}" / "run.json").read_text(encoding="utf-8"))["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "claude-opus-5-5")
        self.assertEqual(argv[argv.index("--effort") + 1], "medium")
        lines = [{"type": "system", "subtype": "init", "model": "claude-opus-5-5", "cwd": str(TMP)},
                 {"type": "result", "is_error": False, "result": "all done", "total_cost_usd": 0.03}]
        with mock.patch.object(runs, "tail", return_value=iter(json.dumps(x) for x in lines)),                 mock.patch.object(store, "save_and_push"), mock.patch.object(runs.summaries, "summarize_then_settle"),                 mock.patch.object(runs.decisions, "decide_next"), mock.patch.object(runs.buttons, "match_decision_buttons"):
            runs.read_run("T7", msg, 0, config.LOGS / f"T7-{rid}.jsonl")
        r = usage.load()[0][rid]
        self.assertEqual((r["model"], r["outcome"], r["cost"]), ("claude-opus-5-5", "answered", 0.03))

    def test_a_claude_review_records_its_own_model_and_effort(self):
        store.state["threads"]["T7"] = {"id": "T7", "title": "x", "engine": "claude", "run": "idle", "cwd": str(TMP),
                                        "options": []}
        store.state["threads"]["T8"] = {"id": "T8", "title": "review", "engine": "claude", "kind": "review", "run": "idle",
                                        "cwd": str(TMP), "reviewOf": "T7", "reviewKind": "quality",
                                        "model": "claude-fable-5-2", "effort": "max", "reviewLevel": "deep", "options": []}
        msg = {"id": "m8", "thread": "T8", "text": "review", "review": "quality", "state": "queued", "at": store.now()}
        store.state["messages"].append(msg)
        seen = []

        class P:
            pid = 999_998
        with mock.patch.object(runs, "spawn", side_effect=lambda args, *a, **k: seen.append(args) or P()), \
                mock.patch.object(runs.threading, "Thread"), mock.patch.object(store, "save_and_push"), \
                mock.patch.object(reviews, "review_prompt", return_value="review it"):
            reviews.start_review("T8", msg, "quality")
        self.assertIn("--effort", seen[0])
        r = usage.load()[0][store.state["threads"]["T8"]["runId"]]
        self.assertEqual((r["engine"], r["model"], r["effort"], r["kind"]), ("claude", "claude-fable-5-2", "max", "review"))

    def test_the_stats_route_answers_counts(self):
        class Req(web.H):
            def __init__(self, path):
                self.path = path
                self.headers = {"Host": f"127.0.0.1:{config.PORT}", "Cookie": f"{web.COOKIE}={config.SESSION}"}
                self.out = None

            def _json(self, code, obj):
                self.out = (code, obj)
        usage.record_start("T1", "r1", {"engine": "codex", "cwd": ""})
        r = Req("/api/stats?period=day&by=engine&engine=codex&kind=bogus")
        with mock.patch.object(usage, "ensure_backfill"):
            r.do_GET()
        code, out = r.out
        self.assertEqual(code, 200)
        self.assertEqual((out["period"], out["by"], out["filters"]), ("day", "engine", {"engine": ["codex"], "kind": ["bogus"]}))
        self.assertEqual(out["totals"]["runs"], 0)              # no run of kind "bogus"
        r = Req("/api/stats?period=day&by=engine")
        with mock.patch.object(usage, "ensure_backfill"):
            r.do_GET()
        self.assertEqual(r.out[1]["totals"]["runs"], 1)
        # A warm request serves the immutable snapshot even when backfill is unavailable.
        with mock.patch.object(usage, "ensure_backfill", side_effect=OSError("C:/secret/path")):
            r.do_GET()
        self.assertEqual(r.out[0], 200)
        self.assertEqual(r.out[1]["totals"]["runs"], 1)
        # Errors assembling a response must still redact private paths.
        from board import scorecard
        with mock.patch.object(scorecard, "report", side_effect=OSError("C:/secret/path")):
            r.do_GET()
        self.assertEqual(r.out, (500, {"error": "couldn't count the runs: OSError"}))


if __name__ == "__main__":
    unittest.main()
