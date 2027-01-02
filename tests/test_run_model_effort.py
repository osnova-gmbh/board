"""Every run records the model and effort that really ran: one line at the start of its log, and its row in
data/usage.jsonl, taken from the agent's own command line (or the engine's own report), never from the thread's
settings. A run that records neither fails the check. No real agent runs. Run:  python -I tests\\test_run_model_effort.py
"""
import json
import os
import pathlib
import sys
import tempfile
import unittest
from typing import ClassVar
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-effort-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import agents, config, decider, intake, runs, store, summaries, usage
from board.engines import antigravity
assert config.DATA == TMP, "tests must never touch the real data folder"
# No floor of free memory for local runs here (0: off): what these tests check must not depend on how much memory the
# machine running them has free (CI runners were under the 2048 MB default). tests/test_host_memory.py tests the floor.
config.LOCAL_FREE_MB_MIN = 0


# This host's free memory is not under test here: a busy runner under the local_free_mb_min floor would cap local runs
# (runs.memory_short) and make these checks depend on the machine. The memory floor itself is not what these tests check.
_MEMORY = mock.patch.object(runs, "memory_short", return_value=False)


def setUpModule():
    _MEMORY.start()


def tearDownModule():
    _MEMORY.stop()


class P:
    pid = 999_997


class Check(unittest.TestCase):
    def setUp(self):
        usage.LEDGER = TMP / f"usage-{self._testMethodName}.jsonl"

    def test_a_run_without_a_recorded_model_or_effort_fails(self):
        usage.record_start("T1", "good", {"cwd": ""}, engine="claude", model="claude-opus-5-5", effort="high")
        usage.record_start("T1", "nomodel", {"cwd": ""}, engine="claude", model="", effort="high")
        usage.record_start("T1", "noeffort", {"cwd": ""}, engine="codex", model="gpt-x", effort="")
        usage.record_start("T1", "cli-default", {"cwd": ""}, engine="claude", model="claude (default)", effort="default")
        usage.record_call("decider", {"engine": "claude", "model": "claude-sonnet-5-5", "effort": ""})
        usage.record_call("summary", {"engine": "claude", "model": "claude-haiku-5-5", "effort": "low"})
        got = dict(usage.unrecorded())
        self.assertEqual(got, {"nomodel": ["model"], "noeffort": ["effort"], "cli-default": ["model", "effort"],
                               "call:decider": ["effort"]})
        self.assertEqual(usage.load()[0]["nomodel"]["missing"], ["model"])
        # the engine's own report fills what the command line left open
        usage.seen("nomodel", {"type": "system", "subtype": "init", "model": "claude-opus-5-5"})
        usage.seen("noeffort", {"type": "board.engine", "model": "gpt-x", "effort": "medium"})
        got = dict(usage.unrecorded())
        self.assertNotIn("nomodel", got)
        self.assertNotIn("noeffort", got)
        r = usage.load()[0]["noeffort"]
        self.assertEqual((r["effort"], r["reported"]), ("medium", ["model", "effort"]))
        self.assertNotIn("missing", r)

    def test_a_cloud_run_says_its_effort_is_unknown_and_passes(self):
        usage.record_start("T1", "cl1", {"cwd": "", "cloud": True}, engine="claude", model="claude-opus-5-5",
                           effort="unknown (cloud)")
        usage.record_start("T1", "cl2", {"cwd": "", "cloud": True})       # (no facts: the same from the thread)
        self.assertEqual(usage.unrecorded(), [])
        self.assertEqual(usage.load()[0]["cl1"]["effort"], "unknown (cloud)")
        # only that exact value: a local run can't use it to pass, any other "unknown" still fails
        self.assertEqual(usage.missing({"model": "m", "effort": "unknown"}), ["effort"])
        self.assertEqual(usage.missing({"model": "m", "effort": "(unknown)"}), ["effort"])

    def test_engine_calls_are_no_runs_of_a_thread(self):
        usage.record_call("decider", {"engine": "codex", "model": "gpt-x", "effort": "low"})
        self.assertEqual(usage.load()[0], {})
        self.assertEqual([(c["kind"], c["model"], c["effort"]) for c in usage.calls()], [("decider", "gpt-x", "low")])


class CommandLines(unittest.TestCase):
    """What each engine's command line says, read by usage.facts_of / runs.launch_facts."""

    def test_every_engine(self):
        f = usage.facts_of
        self.assertEqual(f([config.CLAUDE, "-p", "--model", "claude-sonnet-5-5", "--effort", "medium"]),
                         {"engine": "claude", "model": "claude-sonnet-5-5", "effort": "medium"})
        self.assertEqual(f(["codex", "exec", "--json", "-m", "gpt-y", "-c", "model_reasoning_effort=xhigh", "p"]),
                         {"engine": "codex", "model": "gpt-y", "effort": "xhigh", "serviceTier": "normal"})
        self.assertEqual(f([], {"codex": "codex", "model": "gpt-q", "effort": "medium", "tier": "ultrafast"}),
                         {"engine": "codex", "model": "gpt-q", "effort": "medium", "serviceTier": "ultrafast"})
        self.assertEqual(f([], {"engine": "pi", "argv": ["node", "cli.js", "--thinking", "xhigh", "--model", "openrouter/x/y"]}),
                         {"engine": "pi", "model": "openrouter/x/y", "effort": "xhigh"})
        self.assertEqual(f(["node", "cli.js", "-p", "--model", "openrouter/x/y", "--thinking", "low"])["engine"], "pi")
        self.assertEqual(f([], {"engine": "antigravity", "argv": ["agy", "--model", "gemini-z", "--effort", "max"]}),
                         {"engine": "antigravity", "model": "gemini-z", "effort": "max"})
        self.assertEqual(f([], {"engine": "antigravity", "argv": ["agy", "--model", "gemini-z-low"]})["effort"], "low")

    def test_a_runner_is_read_from_its_run_json(self):
        rdir = TMP / "runs" / "T2-abc"
        rdir.mkdir(parents=True, exist_ok=True)
        cfg = {"engine": "claude", "argv": [config.CLAUDE, "-p", "--model", "claude-opus-5-5", "--effort", "xhigh"]}
        (rdir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        args = [sys.executable, "-I", str(config.HERE / "board" / "runners" / "steer_runner.py"), str(rdir / "run.json")]
        self.assertEqual(runs.launch_facts(args), {"engine": "claude", "model": "claude-opus-5-5", "effort": "xhigh"})
        (rdir / "run.json").write_text(json.dumps({"model": "claude-sonnet-5-5", "repos": ["o/r"]}), encoding="utf-8")
        cloud = [sys.executable, "-I", str(config.HERE / "board" / "runners" / "cloud_runner.py"), str(rdir / "run.json")]
        # the cloud session runs on its run.json's model; its effort is the cloud's own, which nothing can set or read:
        # said as such, and accepted by the check as that one known limit
        facts = runs.launch_facts(cloud)
        self.assertEqual(facts, {"engine": "claude", "model": "claude-sonnet-5-5", "effort": "unknown (cloud)"})
        self.assertEqual(usage.header(facts)["effort"], "unknown (cloud)")
        self.assertNotIn("missing", usage.header(facts))
        self.assertEqual(usage.effort_of({"cloud": True}), "medium")     # on Opus: Opus's default effort


class LogHeader(unittest.TestCase):
    def test_the_first_line_of_a_run_log_names_model_and_effort(self):
        log = TMP / "logs" / "T3-hdr1.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        rdir = TMP / "runs" / "T3-hdr1"
        rdir.mkdir(parents=True, exist_ok=True)
        fake = rdir / "agent.py"
        fake.write_text('import json; print(json.dumps({"type": "system", "subtype": "init", "model": "m"}), flush=True)\n',
                        encoding="utf-8")
        cfg = {"engine": "pi", "argv": ["node", "cli.js", "--mode", "rpc", "--thinking", "medium", "--model", "openrouter/a/b"]}
        (rdir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        # a stand-in for steer_runner.py: same name, so the board reads the agent's command line from its run.json
        runner = rdir / "steer_runner.py"
        runner.write_text(fake.read_text(encoding="utf-8"), encoding="utf-8")
        p = runs.spawn([sys.executable, "-I", str(runner), str(rdir / "run.json")], str(rdir), log, runs.agent_env())
        p.wait(60)
        lines = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if x.strip()]
        self.assertEqual(lines[0], {"type": "board.run", "engine": "pi", "model": "openrouter/a/b", "effort": "medium",
                                    "from": "command line"})
        self.assertEqual(lines[1]["type"], "system")          # the agent's own lines follow it

    def test_a_program_that_is_no_agent_gets_no_header(self):
        log = TMP / "logs" / "T3-plain.jsonl"
        p = runs.spawn([sys.executable, "-I", "-c", "print('hi')"], str(TMP), log, runs.agent_env())
        p.wait(60)
        self.assertEqual(log.read_text(encoding="utf-8").strip(), "hi")

    def test_a_header_says_what_is_missing(self):
        self.assertEqual(usage.header({"engine": "claude", "model": "", "effort": "high"})["missing"], ["model"])
        self.assertNotIn("missing", usage.header({"engine": "claude", "model": "claude-opus-5-5", "effort": "high"}))


class EveryKindOfRun(unittest.TestCase):
    """Work threads, reviews, the orchestrator's intake, probes, compactions, the decider and summaries: each writes
    what its own command line asks for, never the thread's settings."""

    def setUp(self):
        usage.LEDGER = TMP / f"usage-{self._testMethodName}.jsonl"
        store.state["threads"], store.state["messages"] = {}, []

    def start(self, t, text="go"):
        store.state["threads"][t["id"]] = t
        msg = {"id": "m-" + t["id"], "thread": t["id"], "text": text, "state": "queued", "at": store.now()}
        store.state["messages"].append(msg)
        seen = []
        with mock.patch.object(runs, "spawn", side_effect=lambda args, *a, **k: seen.append(args) or P()), \
                mock.patch.object(runs.threading, "Thread"), mock.patch.object(store, "save_and_push"):
            runs.start_run(t["id"], msg)
        return usage.load()[0][t["runId"]], runs.launch_facts(seen[-1])

    def test_threads_of_every_engine_record_their_command_line(self):
        base = {"title": "x", "run": "idle", "status": "idle", "cwd": str(TMP), "options": []}
        with mock.patch.object(agents, "find_codex", return_value="codex"), \
                mock.patch.object(config, "pi_command", return_value=["node", "cli.js"]), \
                mock.patch.object(config, "agy_command", return_value="agy"), \
                mock.patch.object(antigravity, "gate", return_value=str(TMP)), \
                mock.patch.object(agents, "pi_gate", return_value={}), \
                mock.patch.object(agents, "owner_access"), mock.patch.object(agents, "runtime", return_value=(TMP, "x")):
            for i, t in enumerate([dict(base, engine="claude"), dict(base, engine="claude", kind="probe"),
                                   dict(base, engine="codex", model="gpt-x", effort="medium"),
                                   dict(base, engine="codex", model="gpt-x", effort="low", steering=True),
                                   dict(base, engine="pi", model="openrouter/a/b", effort="xhigh", pi_sid="s"),
                                   dict(base, engine="antigravity", model="gemini-z", effort="high")]):
                t["id"] = f"T{20 + i}"
                with self.subTest(engine=t["engine"], kind=t.get("kind"), steering=t.get("steering")):
                    row, facts = self.start(t)
                    self.assertEqual((row["engine"], row.get("model", ""), row.get("effort", "")),
                                     (facts["engine"], facts["model"], facts["effort"]))
                    self.assertEqual(usage.missing(row), [])

    def test_the_decider_and_summaries_record_their_calls(self):
        class R:
            stdout, stderr, returncode = "", "", 0
        with mock.patch.object(decider.subprocess, "run", return_value=R()), \
                mock.patch.object(agents, "find_codex", return_value="codex"), \
                mock.patch.object(config, "pi_command", return_value=["node", "cli.js"]):
            decider.run_engine_claude("p", str(TMP))
            decider.run_engine_codex("p", str(TMP))
            decider.run_engine_pi("p", str(TMP))
        with mock.patch("subprocess.run", return_value=R()), mock.patch.object(agents, "engine_missing", side_effect=lambda e: e != "claude"):
            summaries.summarize({"thread": "T1", "answer": "did it", "text": "do it"})
        got = [(c["kind"], c["engine"], c["model"], c["effort"]) for c in usage.calls()]
        self.assertEqual(got, [("decider", "claude", "claude-sonnet-5-5", "low"),
                               ("decider", "codex", config.codex_model(), "low"),
                               ("decider", "pi", config.pi_model(), "low"),
                               ("summary", "claude", "claude-haiku-5-5", "low")])
        self.assertEqual(usage.unrecorded(), [])

    def test_a_claude_compaction_gives_its_effort_and_reports_its_model(self):
        t = {"id": "T30", "title": "x", "engine": "claude", "run": "idle", "status": "idle", "cwd": str(TMP),
             "options": [], "ccid": "c1", "effort": "xhigh"}
        store.state["threads"]["T30"] = t
        msg = {"id": "mc", "thread": "T30", "text": "/compact", "compact": True, "state": "queued", "at": store.now()}
        store.state["messages"].append(msg)
        seen = []
        with mock.patch.object(runs, "spawn", side_effect=lambda args, *a, **k: seen.append((args, a[1])) or P()), \
                mock.patch.object(runs, "compact_blocked", return_value=""), \
                mock.patch.object(runs.threading, "Thread"), mock.patch.object(store, "save_and_push"):
            runs.start_compact("T30", msg)
        args, log = seen[-1]
        self.assertEqual(args[args.index("--effort") + 1], "xhigh")
        self.assertEqual(args[args.index("--model") + 1], agents.claude_model("T30", t))
        rid = usage.run_id_of(log)
        self.assertEqual((usage.load()[0][rid]["effort"], usage.load()[0][rid]["kind"]), ("xhigh", "compact"))
        log.write_text(json.dumps(usage.header(runs.launch_facts(args))) + "\n" + json.dumps(
            {"type": "result", "is_error": False, "modelUsage": {"claude-opus-5-5": {"inputTokens": 1}}}) + "\n",
            encoding="utf-8")

        class Done:
            def wait(self, _):
                return 0
        with mock.patch.object(store, "save_and_push"):
            runs._compact_wait("T30", msg, Done(), log, {"status": "idle", "needs": ""}, False)
        r = usage.load()[0][rid]
        self.assertEqual((r["model"], r["effort"], r["outcome"]), ("claude-opus-5-5", "xhigh", "answered"))
        self.assertEqual(msg["title"], "conversation compacted")     # the board's first line didn't hide the result

    def _compact_wait_row(self, tid, lines):
        t = {"id": tid, "title": "x", "engine": "claude", "run": "idle", "status": "idle", "cwd": str(TMP),
             "options": [], "ccid": "c1"}
        store.state["threads"][tid] = t
        msg = {"id": "m" + tid, "thread": tid, "text": "/compact", "compact": True, "state": "queued", "at": store.now()}
        store.state["messages"].append(msg)
        log = TMP / f"compact-{tid}.log"
        log.write_text("\n".join([json.dumps(usage.header({"engine": "claude", "kind": "compact"}))]
                                  + [json.dumps(x) for x in lines]) + "\n", encoding="utf-8")

        class Done:
            def wait(self, _):
                return 0
        with mock.patch.object(store, "save_and_push"):
            runs._compact_wait(tid, msg, Done(), log, {"status": "idle", "needs": ""}, False)
        return usage.compaction_events()[-1]

    CUM: ClassVar[dict] = {"claude-haiku-5-5": {"inputTokens": 900, "outputTokens": 20000, "cacheReadInputTokens": 500000,
                                "cacheCreationInputTokens": 40000, "costUSD": 0.149376}}

    def test_a_stream_json_compaction_records_only_its_own_share(self):
        own = {"claude-haiku-5-5": {"inputTokens": 5, "outputTokens": 3407, "cacheReadInputTokens": 90000,
                                    "cacheCreationInputTokens": 0, "costUSD": 0.016838}}
        row = self._compact_wait_row("T31", [
            {"type": "system", "subtype": "compact_boundary",
             "compact_metadata": {"pre_tokens": 95000, "post_tokens": 6100, "cumulative_dropped_tokens": 1, "duration_ms": 9}},
            {"type": "result", "is_error": False, "usage": {}, "modelUsage": self.CUM, "total_cost_usd": 0.149376,
             "model_usage_since_last_result": own}])
        self.assertEqual(row["overheadUsd"], 0.016838)
        self.assertEqual((row["overheadTokens"]["cw"], row["overheadTokens"]["out"]), (0, 3407))
        self.assertEqual(row["postContextTokens"], 6100)
        self.assertEqual(row["preContextTokens"], 95000)

    def test_a_legacy_json_compaction_never_records_the_cumulative_totals(self):
        row = self._compact_wait_row("T32", [
            {"type": "result", "is_error": False, "usage": {"input_tokens": 0, "output_tokens": 0},
             "modelUsage": self.CUM, "total_cost_usd": 0.149376}])
        self.assertIsNone(row["overheadUsd"])
        self.assertEqual(row["overheadTokens"]["total"], 0)
        self.assertEqual(row["overheadTokens"]["cw"], 0)

    def test_the_orchestrator_intake_records_its_run(self):
        store.state["threads"]["ORCH"] = {"id": "ORCH", "title": "orchestrator", "engine": "claude", "run": "running",
                                          "cwd": str(TMP), "options": [], "runId": "main1"}
        lead = {"id": "mi", "thread": "ORCH", "text": "hi", "state": "queued", "at": store.now()}
        store.state["messages"].append(lead)
        seen = []
        with mock.patch.object(runs, "spawn", side_effect=lambda args, *a, **k: seen.append(args) or P()), \
                mock.patch.object(agents, "engine_missing", return_value=""), mock.patch.object(intake.threading, "Thread"), mock.patch.object(intake.threading, "Timer"), \
                mock.patch.object(store, "save_and_push"), mock.patch.object(intake.orch, "board_view", return_value=""):
            intake.box()["cur"] = {"run": "ir1", "msgs": [lead["id"]]}
            intake.start("ir1", [lead])
        r = usage.load()[0]["ir1"]
        self.assertEqual((r["thread"], r["kind"], r["engine"]), (intake.LANE, "orchestrator", "claude"))
        self.assertEqual((r.get("model", ""), r.get("effort", "")),
                         (runs.launch_facts(seen[-1])["model"], runs.launch_facts(seen[-1])["effort"]))
        self.assertEqual(usage.missing(r), [])


class EngineReports(unittest.TestCase):
    def setUp(self):
        usage.LEDGER = TMP / f"usage-{self._testMethodName}.jsonl"

    def test_codex_says_what_it_ran_with_in_its_session_file(self):
        f = TMP / "rollout-x.jsonl"
        f.write_text("\n".join(json.dumps(x) for x in [
            {"type": "session_meta", "payload": {"id": "s"}},
            {"type": "turn_context", "payload": {"model": "gpt-a", "effort": "low"}},
            {"type": "turn_context", "payload": {"model": "gpt-b", "effort": "xhigh"}}]) + "\n", encoding="utf-8")
        self.assertEqual(usage.codex_reported("0123abcd", lambda sid: str(f)), {"model": "gpt-b", "effort": "xhigh"})
        self.assertEqual(usage.codex_reported("0123abcd", lambda sid: ""), {})
        self.assertEqual(usage.codex_reported("not a session id"), {})      # (the real lookup refuses it)

    def test_agy_says_its_model_and_effort_in_its_transcript(self):
        # the shape of a real transcript_full.jsonl of agy 1.5 on this PC (a planner step names the model it ran on)
        f = TMP / "agy-transcript.jsonl"
        f.write_text("\n".join(json.dumps(x) for x in [
            {"step_index": 0, "source": "USER", "type": "USER_INPUT", "status": "DONE"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
             "model": "gemini-4-hydrogen-medium", "input_tokens": 10, "output_tokens": 2},
            {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
             "model": "gemini-4-hydrogen-high", "input_tokens": 12, "output_tokens": 3}]) + "\n", encoding="utf-8")
        self.assertEqual(usage.agy_reported("cc3a3a77", lambda sid: str(f)),
                         {"model": "gemini-4-hydrogen-high", "effort": "high"})
        # a conversation that ran no turn (agy's quota error: its transcript names no model) reports nothing
        empty = TMP / "agy-empty.jsonl"
        empty.write_text(json.dumps({"step_index": 0, "source": "USER", "type": "USER_INPUT"}) + "\n", encoding="utf-8")
        self.assertEqual(usage.agy_reported("cc3a3a77", lambda sid: str(empty)), {})
        self.assertEqual(usage.agy_reported("cc3a3a77", lambda sid: ""), {})
        self.assertEqual(usage.agy_reported("not a conversation id"), {})

    def test_an_agy_run_takes_the_report_at_its_end(self):
        store.state["threads"]["T41"] = t = {"id": "T41", "title": "x", "engine": "antigravity", "run": "running",
                                             "cwd": str(TMP), "options": []}
        msg = {"id": "m41", "thread": "T41", "text": "go", "state": "running", "at": store.now()}
        store.state["messages"] = [msg]
        usage.record_start("T41", "ag1", t, msg, engine="antigravity", model="", effort="low")
        lines = [{"type": "board.session", "engine": "antigravity", "id": "cc3a3a77-257c", "model": ""},
                 {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
                 {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}]
        reported = {"model": "gemini-4-hydrogen-low", "effort": "low"}
        with mock.patch.object(runs, "tail", return_value=iter(json.dumps(x) for x in lines)), \
                mock.patch.object(usage, "agy_reported", return_value=reported), \
                mock.patch.object(store, "save_and_push"), mock.patch.object(runs.summaries, "summarize_then_settle"), \
                mock.patch.object(runs.decisions, "decide_next"), mock.patch.object(runs.buttons, "match_decision_buttons"):
            runs.read_run("T41", msg, 0, config.LOGS / "T41-ag1.jsonl")
        r = usage.load()[0]["ag1"]
        self.assertEqual((r["model"], r["effort"], r["reported"]), ("gemini-4-hydrogen-low", "low", ["model", "effort"]))
        self.assertNotIn("missing", r)

    def test_a_codex_run_takes_the_report_at_its_end(self):
        store.state["threads"]["T40"] = t = {"id": "T40", "title": "x", "engine": "codex", "run": "running",
                                             "cwd": str(TMP), "options": []}
        msg = {"id": "m40", "thread": "T40", "text": "go", "state": "running", "at": store.now()}
        store.state["messages"] = [msg]
        usage.record_start("T40", "cx1", t, msg, engine="codex", model="", effort="medium")
        lines = [{"type": "thread.started", "thread_id": "0123abcd"},
                 {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
                 {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}]
        with mock.patch.object(runs, "tail", return_value=iter(json.dumps(x) for x in lines)), \
                mock.patch.object(usage, "codex_reported", return_value={"model": "gpt-b", "effort": "medium"}), \
                mock.patch.object(store, "save_and_push"), mock.patch.object(runs.summaries, "summarize_then_settle"), \
                mock.patch.object(runs.decisions, "decide_next"), mock.patch.object(runs.buttons, "match_decision_buttons"):
            runs.read_run("T40", msg, 0, config.LOGS / "T40-cx1.jsonl")
        r = usage.load()[0]["cx1"]
        self.assertEqual((r["model"], r["effort"], r["reported"]), ("gpt-b", "medium", ["model", "effort"]))
        self.assertNotIn("missing", r)


if __name__ == "__main__":
    unittest.main()
