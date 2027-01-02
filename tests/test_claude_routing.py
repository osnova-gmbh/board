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
# No floor of free memory for local runs here (0: off): what these tests check must not depend on how much memory the
# machine running them has free (CI runners were under the 2048 MB default). tests/test_host_memory.py tests the floor.
config.LOCAL_FREE_MB_MIN = 0

OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"


def settings(**kw):
    kw.setdefault("local_free_mb_min", 0)          # a start must not wait on this host's free memory (a loaded CI worker)
    return mock.patch.object(config, "setting", lambda name, default=None: kw.get(name, default))


def flag(argv, name):
    return argv[argv.index(name) + 1]


# This host's free memory is not under test here: a busy runner under the local_free_mb_min floor would cap local runs
# (runs.memory_short) and make these checks depend on the machine. The memory floor itself is not what these tests check.
_MEMORY = mock.patch.object(runs, "memory_short", return_value=False)


def setUpModule():
    _MEMORY.start()


def tearDownModule():
    _MEMORY.stop()


class Route(unittest.TestCase):
    def test_the_model_follows_the_size(self):
        with settings():
            for size, want in (("small", SONNET), ("medium", SONNET), ("large", OPUS), ("hierarchical", OPUS),
                               ("", OPUS), ("huge", OPUS)):
                self.assertEqual(agents.claude_model("T1", {"engine": "claude", "size": size}), want, size)
            # Large work stays on Opus; opusplan remains an explicit thread choice.
            self.assertEqual(agents.plan_switch("T1", {"size": "large"}), "")
            self.assertEqual(agents.claude_model("T1", {"size": "large", "planned": True}), OPUS)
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
        # The stand-in has no reader thread to release its local slot when the test ends.
        self.addCleanup(store.procs.clear)
        store.state["threads"], store.state["messages"] = {}, []
        # runs another test file left in this process would fill the local slots and make the start wait
        store.procs.clear()
        runs._reserved.clear()
        runs._starting.clear()

    def start(self, t):
        store.state["threads"][t["id"]] = t
        msg = {"id": "m-" + t["id"], "thread": t["id"], "text": "go", "state": "queued", "at": store.now()}
        store.state["messages"].append(msg)

        class P:
            pid = 999_997
        with mock.patch.object(runs, "spawn", return_value=P()), mock.patch.object(runs.threading, "Thread"), \
                mock.patch.object(store, "save_and_push"):
            runs.start_run(t["id"], msg)
        if "runId" not in t:                       # say why the start was skipped (shared process state, a hold, a gate)
            from board import quiet
            self.fail(f"start_run did not start {t['id']}: restarting={quiet.RESTARTING.is_set()} "
                      f"starting={dict(runs._starting)} reserved={sorted(runs._reserved)} msg={msg.get('state')!r} "
                      f"thread={ {k: t.get(k) for k in ('run', 'status', 'hold', 'cloud', 'cloudPaused', 'engine')} } "
                      f"data={config.DATA} settings={config.SETTINGS_FILE.read_text(encoding='utf-8')[:300] if config.SETTINGS_FILE.is_file() else None!r} "
                      f"decisions={[d.get('decision') + ':' + str(d.get('reason'))[:80] for d in store.state.get('decisions', [])[-3:]]}")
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
            t = self.thread("T6", size="large", model="opusplan")
            rid, cfg, msg = self.start(t)
        self.assertEqual(flag(cfg["argv"], "--model"), OPUS)
        self.assertEqual(cfg["switch_model"]["to"], SONNET)
        self.assertIn("Edit", cfg["switch_model"]["at"])
        self.assertIn("Bash", cfg["switch_model"]["shell"])
        # Opus plans in this one run at most: even a run that never edits leaves the next runs on Sonnet
        self.assertTrue(t["planned"])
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

    def test_a_first_run_that_fails_to_start_leaves_the_plan_to_the_next(self):
        t = self.thread("T8", size="large", model="opusplan")
        store.state["threads"]["T8"] = t
        msg = {"id": "m-T8", "thread": "T8", "text": "go", "state": "queued", "at": store.now()}
        store.state["messages"].append(msg)
        with settings(), mock.patch.object(runs, "spawn", side_effect=OSError("no such program")), \
                mock.patch.object(store, "save_and_push"):
            runs.start_run("T8", msg)
        self.assertFalse(t.get("planned"))
        t.update(run="idle", status="idle")
        with settings():
            _, cfg, _ = self.start(t)
        self.assertEqual(flag(cfg["argv"], "--model"), OPUS)
        self.assertEqual(cfg["switch_model"]["to"], SONNET)
        self.assertTrue(t["planned"])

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
            for name, inp in json.load(open(sys.argv[sys.argv.index("--tools") + 1])):
                out({"type": "assistant", "message": {"model": model, "content": [{"type": "tool_use", "name": name, "input": inp}]}})
            out({"type": "result", "result": "done", "user_message_uuids": [ev["uuid"]]})
''')


class Runner(unittest.TestCase):
    def run_with(self, tools):
        """steer_runner.py with a stand-in Claude that makes these tool calls: (the control requests it was sent,
        the board.model lines the runner wrote)."""
        d = pathlib.Path(tempfile.mkdtemp(prefix="board-routing-runner-"))
        fake, log, calls = d / "fake_claude.py", d / "stdin.jsonl", d / "tools.json"
        fake.write_text(FAKE_CLAUDE, encoding="utf-8")
        calls.write_text(json.dumps(tools), encoding="utf-8")
        cfg = {"engine": "claude", "argv": [sys.executable, str(fake), "--model", OPUS, "--log", str(log), "--tools", str(calls)],
               "cwd": str(d), "text": "go", "steer_dir": str(d / "steer"), "stop_file": str(d / "stop"),
               "switch_model": {"to": SONNET, "at": list(agents.CLAUDE_EDIT_TOOLS),
                                "shell": list(agents.CLAUDE_SHELL_TOOLS), "writes": agents.SHELL_WRITES,
                                "writes_raw": agents.SHELL_WRITES_RAW}}
        (d / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        out = subprocess.run([sys.executable, "-I", str(HERE / "board" / "runners" / "steer_runner.py"), str(d / "run.json")],
                             capture_output=True, text=True, timeout=60).stdout
        evs = [json.loads(x) for x in out.splitlines() if x.strip()]
        self.assertTrue(any(e.get("type") == "board.finished" for e in evs))
        sent = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
        return [e for e in sent if e.get("type") == "control_request"], [e for e in evs if e.get("type") == "board.model"]

    def test_the_runner_switches_the_model_once_at_the_first_edit(self):
        asks, switched = self.run_with([["Read", {}], ["Bash", {"command": "grep -n x a.py 2>/dev/null"}],
                                        ["Edit", {}], ["Write", {}]])
        self.assertEqual(len(asks), 1, asks)                         # once, though Edit and Write both came
        self.assertEqual(asks[0]["request"], {"subtype": "set_model", "model": SONNET})
        self.assertEqual(switched, [{"type": "board.model", "from": OPUS, "model": SONNET}])

    def test_a_shell_command_that_writes_files_switches_too(self):
        asks, switched = self.run_with([["Bash", {"command": "ls"}], ["Bash", {"command": "sed -i 's/a/b/' x.py"}]])
        self.assertEqual(len(asks), 1, asks)
        self.assertEqual(switched, [{"type": "board.model", "from": OPUS, "model": SONNET}])
        asks, _ = self.run_with([["Bash", {"command": "git status 2>&1 | head"}], ["PowerShell", {"command": "Get-Content a"}],
                                 ["Bash", {"command": 'rg "->" src/'}], ["Bash", {"command": 'python -c "print(a>b)"'}]])
        self.assertEqual(asks, [])

    def test_which_shell_commands_count_as_writes(self):
        from board.runners import steer_runner

        def writes(c):
            return steer_runner.shell_writes(c, agents.SHELL_WRITES, agents.SHELL_WRITES_RAW)
        yes = [r"sed -i 's/a/b/' f.py", "sed --in-place 's/a/b/' f", "sed -E -i 's/x/y/' f", "cat > f.py <<'EOF'",
               "cat <<EOF > f", "echo x >> log.txt", "python gen.py > out.json", "echo 'a > b' > f.txt", "cmd 2>err.log",
               "Set-Content -Path a.txt -Value x", "git commit -m x", "git -C repo commit -m 'x > y'", "git apply p.diff",
               "echo x | tee f", "perl -pi -e 's/a/b/' f", "cp a b", "mv a b", "curl -sL -o f.zip https://x",
               "wget https://x/f", "Copy-Item a b", """python -c "open('f.txt', 'w').write('x')" """,
               """python -c "import pathlib; pathlib.Path('f').write_text('x')" """]
        no = ["grep -rn x . 2>/dev/null", "ls > /dev/null", "git log --oneline 2>&1 | head", "cat a.py",
              "Get-Content a.txt 2>$null", "git diff", "python -m pytest -q",
              # a ">" inside quotes or used as an operator is no redirect
              'rg "->" src/', 'grep -n "a > b" file', 'python -c "print(a>b)"', "rg '=>' src", "grep -c '>>' f",
              "cat <<< 'x'", 'echo "x" 2>&1', "jq '.a > 1' f.json", "git log --format='%H > %s'", "scp-less a",
              """python -c "print(open('f').read())" """]
        for c in yes:
            self.assertTrue(writes(c), c)
        for c in no:
            self.assertFalse(writes(c), c)


if __name__ == "__main__":
    unittest.main()
