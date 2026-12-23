"""Pi as an agent of the board: how the board finds and starts it, and the gate every Pi tool call passes (pi_gate.ts
runs pi_gate.py): the board's command policy and permission cards, secret files, the board's own files.
No model is called. Run:  python -I tests\\test_pi_engine.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-pi-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import agents, config, runs, store
from board.engines import pi
assert config.DATA == TMP, "tests must never touch the real data folder"


def gate_env(tid="T1", run="r1"):
    return json.loads(agents.pi_gate(tid, run)["BOARD_PI_GATE"])


def run_gate(call, env=None):
    """pi_gate.py exactly as pi_gate.ts starts it: the argv the board gives, the call on stdin."""
    g = env or gate_env()
    out = subprocess.run(g["argv"], input=json.dumps(call), capture_output=True, text=True, timeout=60,
                         env=dict(os.environ, BOARD_PI_GATE=json.dumps(g)))
    return json.loads(out.stdout)


class FindingPi(unittest.TestCase):
    def test_a_cmd_shim_is_never_run_its_node_script_is(self):
        d = TMP / "shim"
        (d / "node_modules" / "pi" / "dist").mkdir(parents=True, exist_ok=True)
        (d / "node_modules" / "pi" / "dist" / "cli.js").write_text("", encoding="utf-8")
        (d / "pi.CMD").write_text('@ECHO off\r\n"%_prog%" "%~dp0\\node_modules\\pi\\dist\\cli.js" %*\r\n', encoding="utf-8")
        with mock.patch.dict(os.environ, {"BOARD_PI": str(d / "pi.CMD")}):
            cmd = config.pi_command()
        self.assertEqual(len(cmd), 2)
        self.assertEqual(pathlib.Path(cmd[1]), (d / "node_modules" / "pi" / "dist" / "cli.js").resolve())
        self.assertFalse(cmd[0].lower().endswith((".cmd", ".bat")))

    def test_a_shim_it_cant_read_stays_a_cmd_and_is_refused(self):
        d = TMP / "shim2"
        d.mkdir(exist_ok=True)
        (d / "pi.cmd").write_text("@echo off\r\nsomething else %*\r\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"BOARD_PI": str(d / "pi.cmd")}):
            cmd = config.pi_command()
        self.assertEqual(cmd, [str(d / "pi.cmd")])
        self.assertTrue(config.refused_exe(cmd[0]))

    def test_a_js_entry_runs_with_node(self):
        with mock.patch.dict(os.environ, {"BOARD_PI": str(TMP / "cli.js")}):
            cmd = config.pi_command()
        self.assertEqual(cmd[1], str(TMP / "cli.js"))
        self.assertIn("node", pathlib.Path(cmd[0]).name.lower())


class StartingPi(unittest.TestCase):
    def thread(self, **kw):
        t = {"id": "T1", "title": "x", "cwd": str(TMP), "pi_sid": "11111111-2222-3333-4444-555555555555",
             "effort": "high", "mode": "default"}
        t.update(kw)
        return t

    def args(self, t):
        with mock.patch.object(config, "pi_command", return_value=["node", "cli.js"]):
            return pi.args("T1", t, "r1")

    def test_its_session_rules_and_gate(self):
        a = self.args(self.thread())
        self.assertEqual(a[:4], ["node", "cli.js", "--mode", "rpc"])
        self.assertEqual(a[a.index("--session-id") + 1], "11111111-2222-3333-4444-555555555555")
        self.assertIn("--no-approve", a)              # a folder's own Pi extensions never load
        self.assertTrue(pathlib.Path(a[a.index("--append-system-prompt") + 1]).is_file())
        gate = pathlib.Path(a[a.index("-e") + 1])
        self.assertEqual(gate.name, "pi_gate.ts")
        self.assertTrue(gate.is_relative_to(config.DATA / "runtime"))    # the copy, never the working folder
        self.assertNotIn("--tools", a)

    def test_plan_mode_only_reads(self):
        a = self.args(self.thread(mode="plan"))
        self.assertEqual(a[a.index("--tools") + 1], "read,grep,find,ls")

    def test_model_from_the_setting(self):
        with mock.patch.object(config, "setting", side_effect=lambda k, d=None: "openai/gpt-x" if k == "pi_model" else d):
            a = self.args(self.thread())
        self.assertEqual(a[a.index("--model") + 1], "openai/gpt-x")

    def test_deepseek_flash_by_default(self):
        with mock.patch.object(config, "setting", side_effect=lambda k, d=None: d):
            a = self.args(self.thread())
        self.assertEqual(a[a.index("--model") + 1], "openrouter/deepseek/deepseek-v4.1-flash")

    def test_no_pi_no_start(self):
        with mock.patch.object(config, "pi_command", return_value=[]):
            with self.assertRaises(RuntimeError):
                pi.args("T1", self.thread(), "r1")

    def test_the_setting_picks_new_threads_not_the_boards_own_runs(self):
        for v, threads, own in (("pi", "pi", "claude"), ("claude", "claude", "claude"), ("codex", "codex", "codex"),
                                (None, "codex", "codex")):
            with mock.patch.object(config, "settings_text", return_value=json.dumps({"agents": v})):
                self.assertEqual((agents.threads_engine(), agents.agents_engine()), (threads, own), v)

    def test_a_run_starts_through_the_runner_with_the_gate(self):
        store.state.setdefault("threads", {})["T7"] = t = self.thread(id="T7", engine="pi", driver="board", run="idle")
        t.pop("pi_sid")
        msg = {"id": "m1", "thread": "T7", "text": "hello", "state": "queued", "at": store.now()}
        store.state.setdefault("messages", []).append(msg)
        seen = {}

        def fake_spawn(args, cwd, log, env, prompt=None):
            seen.update(args=args, env=env)
            raise OSError("not started in a test")
        with mock.patch.object(config, "pi_command", return_value=[sys.executable, "cli.js"]), \
                mock.patch.object(runs, "spawn", fake_spawn):
            runs.start_run("T7", msg)
        self.assertTrue(seen["args"][-2].endswith("steer_runner.py"))
        cfg = json.loads(pathlib.Path(seen["args"][-1]).read_text(encoding="utf-8"))
        self.assertEqual(cfg["engine"], "pi")
        self.assertEqual(cfg["argv"][cfg["argv"].index("--session-id") + 1], t["pi_sid"])
        self.assertIn("hello", cfg["text"])
        self.assertIn("BOARD_PI_GATE", seen["env"])
        self.assertEqual(t["runnerEngine"], "pi")


class TheGate(unittest.TestCase):
    """Every Pi tool call: what passes, what becomes a question on the board, what never runs."""

    def test_an_ordinary_command_or_file_passes(self):
        self.assertEqual(run_gate({"tool": "bash", "input": {"command": "git status"}, "cwd": str(TMP)}), {"block": False})
        self.assertEqual(run_gate({"tool": "read", "input": {"path": "src/app.py"}, "cwd": str(TMP)}), {"block": False})
        self.assertEqual(run_gate({"tool": "write", "input": {"path": "notes.md"}, "cwd": str(HERE)}), {"block": False})

    def test_the_boards_live_data_is_never_edited(self):
        for p in (config.STATE_FILE, config.DATA / "runtime" / "x" / "board" / "gates" / "policy_hook.py", config.DATA / "mcp-T1.json",
                  config.PENDING / "a.json"):
            out = run_gate({"tool": "edit", "input": {"path": str(p)}, "cwd": str(TMP)})
            self.assertTrue(out["block"], p)
            self.assertIn("live data", out["reason"])
        # the same file under another name: its Windows short name, a path with .. in it
        config.STATE_FILE.touch()
        others = [str(config.DATA / "logs" / ".." / "state.json")]
        if os.name == "nt":
            import ctypes
            buf = ctypes.create_unicode_buffer(1024)
            if ctypes.windll.kernel32.GetShortPathNameW(str(config.STATE_FILE), buf, 1024):  # type: ignore[attr-defined]
                others.append(buf.value)
        for p in others:
            self.assertTrue(run_gate({"tool": "write", "input": {"path": p}, "cwd": str(TMP)})["block"], p)
        # reading it is fine, but the entire data folder is protected from writes
        self.assertFalse(run_gate({"tool": "read", "input": {"path": str(config.STATE_FILE)}, "cwd": str(TMP)})["block"])
        self.assertTrue(run_gate({"tool": "write", "input": {"path": str(config.DATA / "notes.md")}, "cwd": str(TMP)})["block"])

    def test_a_changed_gate_blocks(self):
        g = gate_env()
        g["argv"][-1] = "0" * 64                     # the sha256 the board read at its start no longer matches
        out = run_gate({"tool": "bash", "input": {"command": "git status"}, "cwd": str(TMP)}, g)
        self.assertTrue(out["block"])
        g = gate_env()
        g["rules"]["sha"]["board/gates/policy_hook.py"] = "0" * 64
        out = run_gate({"tool": "bash", "input": {"command": "git status"}, "cwd": str(TMP)}, g)
        self.assertTrue(out["block"])
        self.assertIn("NEEDS YOU", out["reason"])

    def test_a_broken_gate_blocks(self):
        g = gate_env()
        del g["rules"]["sha"]
        out = run_gate({"tool": "bash", "input": {"command": "git status"}, "cwd": str(TMP)}, g)
        self.assertTrue(out["block"])
        self.assertIn("failed", out["reason"])

    def asked(self, call, answer):
        """pi_gate.gate in this process, with a bridge that records the question and gives answer."""
        folder = agents.runtime()[0]
        sys.path.insert(0, str(folder))
        try:
            from board.gates import pi_gate
        finally:
            sys.path.remove(str(folder))
        rules = gate_env()["rules"]
        questions = []
        real_load = pi_gate.load

        def load(name, sha):
            if name == "board/gates/perm_mcp.py":
                return mock.Mock(ask=lambda q: questions.append(q) or answer)
            return real_load(name, sha)
        with mock.patch.object(pi_gate, "load", load), mock.patch.dict(os.environ):
            return pi_gate.gate(call, rules), questions

    def test_a_command_the_policy_leaves_to_someone_else_is_a_card(self):
        call = {"tool": "bash", "input": {"command": "npm publish"}, "cwd": str(TMP)}
        out, qs = self.asked(call, {"behavior": "deny", "message": "no, not today"})
        self.assertEqual(out, {"block": True, "reason": "no, not today"})
        self.assertEqual(qs[0]["tool_name"], "Bash")
        self.assertEqual(qs[0]["input"]["command"], "npm publish")
        out, _ = self.asked(call, {"behavior": "allow", "updatedInput": {}})
        self.assertEqual(out, {"block": False})
        out, qs = self.asked({"tool": "bash", "input": {"command": "git status"}, "cwd": str(TMP)}, {"behavior": "deny"})
        self.assertEqual((out, qs), ({"block": False}, []))

    def test_secret_files_are_a_card(self):
        for path in (".env", "deploy/key.pem", str(pathlib.Path.home() / ".ssh" / "id_ed25519"),
                     str(pathlib.Path.home() / ".codex" / "auth.json")):
            out, qs = self.asked({"tool": "read", "input": {"path": path}, "cwd": str(TMP)}, {"behavior": "deny"})
            self.assertTrue(out["block"], path)
            self.assertEqual(qs[0]["tool_name"], "Read", path)
        for path in ("src/environment.py", "keys.md", "docs/.envrc.md"):
            out, qs = self.asked({"tool": "read", "input": {"path": path}, "cwd": str(TMP)}, {"behavior": "deny"})
            self.assertEqual((out, qs), ({"block": False}, []), path)

    def test_the_boards_rights_files_are_a_card(self):
        out, qs = self.asked({"tool": "edit", "input": {"path": str(config.HERE / "policy.json")}, "cwd": str(TMP)},
                             {"behavior": "allow"})
        self.assertEqual(out, {"block": False})
        self.assertEqual(qs[0]["tool_name"], "Edit")


FAKE_PI = """
import json, sys
def out(o):
    print(json.dumps(o), flush=True)
for line in sys.stdin:
    m = json.loads(line)
    if m["type"] == "compact":
        out({"id": m["id"], "type": "response", "command": "compact", "success": m["customInstructions"] == "SQUEEZE"})
    elif m["type"] == "prompt":
        out({"id": m["id"], "type": "response", "command": "prompt", "success": True})
        out({"type": "agent_start"})
        if "COMPACT" in m.get("message", ""):
            out({"type": "auto_compaction_start", "reason": "threshold"})
            out({"type": "auto_compaction_end", "result": {"summary": "s"}, "aborted": m["message"] == "COMPACT-ABORT",
                 "willRetry": False})
        cost = {"cost": {"total": 0.25}}
        out({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "step"}],
                                                 "usage": cost, "stopReason": "toolUse"}})
        out({"type": "message_end", "message": {"role": "assistant", "content": [], "usage": cost, "stopReason": "error",
                                                 "errorMessage": "model not supported"}})
        out({"type": "agent_end"})
        out({"type": "agent_settled", "aborted": False})
"""


class TheRunner(unittest.TestCase):
    """steer_runner.py with Pi: the run's cost, a model error as the answer, and the "compact" button."""

    def run_pi(self, **cfg):
        rdir = TMP / ("runner-" + str(len(cfg)) + str(sorted(cfg)))
        (rdir / "steer").mkdir(parents=True, exist_ok=True)
        (rdir / "fake_pi.py").write_text(FAKE_PI, encoding="utf-8")
        cfg = {"engine": "pi", "argv": [sys.executable, "-I", str(rdir / "fake_pi.py")], "cwd": str(rdir), "text": "GO",
               "steer_dir": str(rdir / "steer"), "stop_file": str(rdir / "stop"), **cfg}
        (rdir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        out = subprocess.run([sys.executable, "-I", str(HERE / "board" / "runners" / "steer_runner.py"), str(rdir / "run.json")],
                             capture_output=True, text=True, encoding="utf-8", timeout=60).stdout
        return [json.loads(x) for x in out.splitlines() if x.strip().startswith("{")]

    def test_cost_and_a_model_error_reach_the_board(self):
        evs = self.run_pi()
        answers = [e["item"]["text"] for e in evs if e.get("type") == "item.completed"]
        self.assertEqual(answers, ["step", "the run ended with an error: model not supported"])
        self.assertEqual(evs[-1], {"type": "turn.completed", "status": "completed", "total_cost_usd": 0.5})

    def test_a_compaction_pi_makes_on_its_own_reaches_the_board(self):
        """Pi squeezes the conversation by itself: the board hears it as an event its run reader knows, so ORCH's
        next message carries the whole board view again. An aborted compaction changed nothing and stays quiet."""
        known = lambda evs: [e for e in evs if e.get("type") in runs.COMPACTED_EVENTS]
        self.assertEqual(len(known(self.run_pi(text="COMPACT"))), 1)
        self.assertFalse(known(self.run_pi(text="COMPACT-ABORT")))
        self.assertFalse(known(self.run_pi()))

    def test_compact(self):
        evs = self.run_pi(compact=True, compact_prompt="SQUEEZE")
        self.assertIn({"type": "board.compacted", "ok": True}, evs)
        self.assertFalse([e for e in evs if e.get("type") == "item.completed"])
        evs = self.run_pi(compact=True, compact_prompt="other")
        self.assertIn({"type": "board.compacted", "ok": False}, evs)


if __name__ == "__main__":
    unittest.main()
