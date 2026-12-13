"""Claude work threads run on a model that fits the work's size (agents.CLAUDE_ROUTES, setting "claude_routing"):
small and medium on Sonnet; large: Opus plans, Sonnet executes; hierarchical on Opus; the orchestrator on Opus.
No agent runs, except the runner test, which drives steer_runner.py with a stand-in for Claude.
Run:  python -I tests\\test_claude_routing.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-routing-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import agents, config, runs, store, usage
assert config.DATA == TMP, "tests must never touch the real data folder"

OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"


def settings(**kw):
    return mock.patch.object(config, "setting", lambda name, default=None: kw.get(name, default))


def flag(argv, name):
    return argv[argv.index(name) + 1]


class Route(unittest.TestCase):
    def test_the_model_follows_the_size(self):
        with settings():
            for size, want in (("small", SONNET), ("medium", SONNET), ("large", OPUS), ("hierarchical", OPUS),
                               ("", OPUS), ("huge", OPUS)):
                self.assertEqual(agents.claude_model("T1", {"engine": "claude", "size": size}), want, size)
            # large: Opus plans; once it has, its runs start on Sonnet
            self.assertEqual(agents.plan_switch("T1", {"size": "large"}), SONNET)
            self.assertEqual(agents.claude_model("T1", {"size": "large", "planned": True}), SONNET)
            self.assertEqual(agents.plan_switch("T1", {"size": "large", "planned": True}), "")
            for size in ("small", "medium", "hierarchical"):
                self.assertEqual(agents.plan_switch("T1", {"size": size}), "")

    def test_the_orchestrator_reviews_probes_and_unsized_threads_stay_on_opus(self):
        with settings():
            self.assertEqual(agents.claude_model("ORCH", {"size": "small", "model": "sonnet"}), OPUS)
            self.assertEqual(agents.claude_model("T2", {"kind": "probe", "size": "small"}), OPUS)
            self.assertEqual(agents.claude_model("T3", {"sizeEstimate": "small"}), OPUS)

    def test_a_thread_s_own_model_wins(self):
        with settings():
            self.assertEqual(agents.claude_model("T1", {"size": "small", "model": "opus"}), OPUS)
            self.assertEqual(agents.claude_model("T1", {"size": "hierarchical", "model": "sonnet"}), SONNET)
            self.assertEqual(agents.plan_switch("T1", {"size": "small", "model": "opusplan"}), SONNET)
            # another engine's model name on a Claude thread is never passed to Claude
            self.assertEqual(agents.claude_model("T1", {"size": "small", "model": "gpt-6-luna"}), SONNET)
            # a Pi or Codex thread never gets the switch
            self.assertEqual(agents.plan_switch("T1", {"engine": "pi", "size": "large"}), "")
            self.assertEqual(agents.plan_switch("T1", {"size": "large", "cloud": True}), "")

    def test_the_setting_switches_it_off(self):
        with settings(claude_routing=False):
            for size in ("small", "medium", "large", "hierarchical"):
                self.assertEqual(agents.claude_model("T1", {"size": size}), OPUS)
                self.assertEqual(agents.plan_switch("T1", {"size": size}), "")
            self.assertEqual(agents.claude_model("T1", {"size": "small", "model": "sonnet"}), SONNET)


class Start(unittest.TestCase):
    def setUp(self):
        usage.LEDGER = TMP / f"usage-{self._testMethodName}.jsonl"
        store.state["threads"], store.state["messages"] = {}, []

    def start(self, t):
        store.state["threads"][t["id"]] = t
        msg = {"id": "m-" + t["id"], "thread": t["id"], "text": "go", "state": "queued", "at": store.now()}
        store.state["messages"].append(msg)

        class P:
            pid = 999_997
        with mock.patch.object(runs, "spawn", return_value=P()), mock.patch.object(runs.threading, "Thread"), \
                mock.patch.object(store, "save_and_push"):
            runs.start_run(t["id"], msg)
        rid = t["runId"]
        cfg = json.loads((config.DATA / "runs" / f"{t['id']}-{rid}" / "run.json").read_text(encoding="utf-8"))
        return rid, cfg, msg

    def thread(self, tid, **kw):
        return {"id": tid, "title": "x", "engine": "claude", "run": "idle", "status": "idle", "cwd": str(TMP),
                "options": [], "effort": "high", **kw}

    def test_a_small_thread_starts_on_sonnet_and_the_ledger_says_so(self):
        with settings():
            rid, cfg, _ = self.start(self.thread("T5", size="small"))
        self.assertEqual(flag(cfg["argv"], "--model"), SONNET)
        self.assertNotIn("switch_model", cfg)
        self.assertEqual(usage.load()[0][rid]["model"], SONNET)

    def test_a_large_thread_plans_on_opus_then_goes_on_on_sonnet(self):
        with settings():
            t = self.thread("T6", size="large")
            rid, cfg, msg = self.start(t)
        self.assertEqual(flag(cfg["argv"], "--model"), OPUS)
        self.assertEqual(cfg["switch_model"]["to"], SONNET)
        self.assertIn("Edit", cfg["switch_model"]["at"])
        prompt = pathlib.Path(flag(cfg["argv"], "--append-system-prompt-file")).read_text(encoding="utf-8")
        self.assertIn(agents.CLAUDE_PLAN_NOTE, prompt)
        # the runner says the switch happened: the ledger records both models, the next run starts on Sonnet
        lines = [{"type": "system", "subtype": "init", "model": OPUS},
                 {"type": "board.model", "from": OPUS, "model": SONNET},
                 {"type": "result", "is_error": False, "result": "done", "total_cost_usd": 1.0}]
        with mock.patch.object(runs, "tail", return_value=iter(json.dumps(x) for x in lines)), \
                mock.patch.object(store, "save_and_push"), mock.patch.object(runs.summaries, "summarize_then_settle"), \
                mock.patch.object(runs.decisions, "decide_next"), mock.patch.object(runs.buttons, "match_decision_buttons"):
            runs.read_run("T6", msg, 0, config.LOGS / f"T6-{rid}.jsonl")
        self.assertTrue(t["planned"])
        self.assertEqual(usage.load()[0][rid]["model"], f"{OPUS} -> {SONNET}")
        t.update(run="idle", status="idle")
        with settings():
            _, cfg2, _ = self.start(t)
        self.assertEqual(flag(cfg2["argv"], "--model"), SONNET)
        self.assertNotIn("switch_model", cfg2)
        prompt = pathlib.Path(flag(cfg2["argv"], "--append-system-prompt-file")).read_text(encoding="utf-8")
        self.assertNotIn(agents.CLAUDE_PLAN_NOTE, prompt)

    def test_the_orchestrator_runs_on_opus_with_its_effort(self):
        with settings():
            args = agents.claude_args("ORCH", {"id": "ORCH", "cwd": str(TMP), "effort": "xhigh", "size": "small"}, "x", "r1",
                                      resume=False)
        self.assertEqual((flag(args, "--model"), flag(args, "--effort")), (OPUS, "xhigh"))


FAKE_CLAUDE = textwrap.dedent('''
    import json, sys
    model = sys.argv[sys.argv.index("--model") + 1]
    def out(o):
        sys.stdout.write(json.dumps(o) + "\\n"); sys.stdout.flush()
    log = open(sys.argv[sys.argv.index("--log") + 1], "a")
    for line in sys.stdin:
        ev = json.loads(line)
        log.write(line)
        log.flush()
        if ev.get("type") == "control_request" and ev["request"].get("subtype") == "set_model":
            model = ev["request"]["model"]
            out({"type": "control_response", "response": {"subtype": "success", "request_id": ev["request_id"],
                                                           "response": {"model": model}}})
        elif ev.get("type") == "user":
            out({"type": "assistant", "message": {"model": model, "content": [{"type": "tool_use", "name": "Read", "input": {}}]}})
            out({"type": "assistant", "message": {"model": model, "content": [{"type": "tool_use", "name": "Edit", "input": {}}]}})
            out({"type": "assistant", "message": {"model": model, "content": [{"type": "tool_use", "name": "Write", "input": {}}]}})
            out({"type": "result", "result": "done", "user_message_uuids": [ev["uuid"]]})
''')


class Runner(unittest.TestCase):
    def test_the_runner_switches_the_model_once_at_the_first_edit(self):
        d = pathlib.Path(tempfile.mkdtemp(prefix="board-routing-runner-"))
        fake, log = d / "fake_claude.py", d / "stdin.jsonl"
        fake.write_text(FAKE_CLAUDE, encoding="utf-8")
        cfg = {"engine": "claude", "argv": [sys.executable, str(fake), "--model", OPUS, "--log", str(log)], "cwd": str(d),
               "text": "go", "steer_dir": str(d / "steer"), "stop_file": str(d / "stop"),
               "switch_model": {"to": SONNET, "at": list(agents.CLAUDE_EDIT_TOOLS)}}
        (d / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        out = subprocess.run([sys.executable, "-I", str(HERE / "steer_runner.py"), str(d / "run.json")],
                             capture_output=True, text=True, timeout=60).stdout
        evs = [json.loads(x) for x in out.splitlines() if x.strip()]
        sent = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
        asks = [e for e in sent if e.get("type") == "control_request"]
        self.assertEqual(len(asks), 1, sent)                         # once, though Edit and Write both came
        self.assertEqual(asks[0]["request"], {"subtype": "set_model", "model": SONNET})
        switched = [e for e in evs if e.get("type") == "board.model"]
        self.assertEqual(switched, [{"type": "board.model", "from": OPUS, "model": SONNET}])
        self.assertTrue(any(e.get("type") == "board.finished" for e in evs))


if __name__ == "__main__":
    unittest.main()
