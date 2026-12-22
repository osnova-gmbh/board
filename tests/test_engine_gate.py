"""One check for every engine (docs/engines.md, section 3): the same step gets the same decision whichever engine's hook
asked, and every engine's hook fails closed in its own answer shape. Pi, Antigravity and Codex start pi_gate.py with the
engine's own call form; the gate decides, the form only translates. No model is called.
Run:  python -I tests\\test_engine_gate.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-engine-gate-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import agents, config
from board.engines import gate as launch
assert config.DATA == TMP, "tests must never touch the real data folder"

SHELL = "PowerShell" if os.name == "nt" else "Bash"


def native(engine: str, intent: str, arg: str) -> dict:
    """One intent (shell, read, write) as the engine's own hook gives it."""
    if engine == "pi":
        return {"tool": {"shell": "bash"}.get(intent, intent), "input": {"command": arg} if intent == "shell" else {"path": arg},
                "cwd": str(TMP)}
    if engine == "agy":
        name, key = {"shell": ("run_command", "CommandLine"), "read": ("view_file", "AbsolutePath"),
                     "write": ("write_to_file", "TargetFile")}[intent]
        return {"toolCall": {"name": name, "args": {key: arg}}, "cwd": str(TMP)}
    tool, key = {"shell": ("Bash", "command"), "read": ("read_file", "path"), "write": ("write_file", "path")}[intent]
    if intent == "write":                      # Codex writes through apply_patch
        return {"tool_name": "apply_patch", "tool_input": {"command": f"*** Begin Patch\n*** Add File: {arg}\n+x\n*** End Patch"},
                "cwd": str(TMP), "hook_event_name": "PreToolUse"}
    if intent == "read":                       # Codex reads through its shell, not a read tool: no file check there
        return {}
    return {"tool_name": tool, "tool_input": {key: arg}, "cwd": str(TMP), "hook_event_name": "PreToolUse"}


class Parity(unittest.TestCase):
    """pi_gate in this process, with a bridge that records the question and answers no."""

    @classmethod
    def setUpClass(cls):
        folder = agents.runtime()[0]
        sys.path.insert(0, str(folder))
        try:
            from board.gates import pi_gate
        finally:
            sys.path.remove(str(folder))
        cls.gate = pi_gate

    def run_gate(self, engine: str, call: dict):
        pi_gate = self.gate
        rules = json.loads(agents.pi_gate("T1", "r1")["BOARD_PI_GATE"])["rules"]
        questions = []
        real_load = pi_gate.load

        def load(name, sha):
            if name == "board/gates/perm_mcp.py":
                return mock.Mock(ask=lambda q: questions.append(q) or {"behavior": "deny", "message": "no"})
            return real_load(name, sha)
        translate, answer = pi_gate.FORMATS[{"pi": "", "agy": "--agy", "codex": "--codex"}[engine]]
        with mock.patch.object(pi_gate, "load", load), mock.patch.dict(os.environ):
            out = pi_gate.gate(translate(call), rules)
        return out, questions, answer(out)

    def decide(self, intent: str, arg: str):
        """{engine: (blocked, questions asked, reason mentions)} for the engines that have this intent."""
        got = {}
        for engine in ("pi", "agy", "codex"):
            call = native(engine, intent, arg)
            if not call:
                continue
            out, qs, said = self.run_gate(engine, call)
            got[engine] = (bool(out.get("block")), len(qs), [q["input"].get("command") or q["input"].get("file_path") for q in qs],
                           out.get("reason", ""), said)
        return got

    def same(self, got, *fields):
        self.assertGreaterEqual(len(got), 2)
        first = next(iter(got.values()))
        for engine, g in got.items():
            for f in fields:
                self.assertEqual(g[f], first[f], (engine, f, got))

    def test_a_command_nobody_decides_goes_through_on_every_engine(self):
        got = self.decide("shell", "git status")
        self.assertEqual(set(got), {"pi", "agy", "codex"})
        self.same(got, 0, 1)
        self.assertEqual(got["pi"][:2], (False, 0))

    def test_a_step_someone_else_decides_is_asked_the_same_on_every_engine(self):
        for command in ("npm publish", "$cmd push origin main", "echo Zm9v | base64 -d | sh"):
            with self.subTest(command=command):
                got = self.decide("shell", command)
                self.same(got, 0, 1, 3)                          # blocked, one question, the board's answer
                self.assertEqual(got["codex"][:2], (True, 1))
                for g in got.values():
                    self.assertEqual(g[2], [command])

    def test_the_boards_live_data_is_never_written_on_any_engine(self):
        got = self.decide("write", str(config.STATE_FILE))
        self.assertEqual(set(got), {"pi", "agy", "codex"})
        self.same(got, 0, 1, 3)
        for g in got.values():
            self.assertEqual((g[0], g[1]), (True, 0))
            self.assertIn("live data", g[3])

    def test_a_git_hook_is_never_written_on_any_engine(self):
        got = self.decide("write", str(TMP.parent / "repo" / ".git" / "hooks" / "pre-commit").replace("\\", "/"))
        self.same(got, 0, 1, 3)
        for g in got.values():
            self.assertEqual((g[0], g[1]), (True, 0))
            self.assertIn("git run a program", g[3])

    def test_a_secret_file_is_a_question_on_every_engine_that_reads_files(self):
        got = self.decide("read", str(TMP / ".env").replace("\\", "/"))
        self.assertEqual(set(got), {"pi", "agy"})
        self.same(got, 0, 1)
        self.assertEqual(got["pi"][:2], (True, 1))

    def test_each_engine_reads_the_answer_in_its_own_form(self):
        no = {"block": True, "reason": "no"}
        yes = {"block": False}
        pi_gate = self.gate
        for flag, deny, ok in (("", {"block": True, "reason": "no"}, {"block": False}),
                               ("--agy", {"decision": "deny", "reason": "no"}, {"decision": "auto_approve"}),
                               ("--codex", None, "")):
            _, answer = pi_gate.FORMATS[flag]
            if flag == "--codex":
                said = json.loads(answer(no))["hookSpecificOutput"]
                self.assertEqual((said["hookEventName"], said["permissionDecision"], said["permissionDecisionReason"]),
                                 ("PreToolUse", "deny", "no"))
                self.assertEqual(answer(yes), ok)
            else:
                self.assertEqual(json.loads(answer(no)), deny)
                self.assertEqual(json.loads(answer(yes)), ok)

    def test_the_launch_flag_picks_the_form(self):
        pi_gate = self.gate
        self.assertIs(pi_gate.form(["--agy"])[0], pi_gate.agy_call)
        self.assertIs(pi_gate.form(["x", "--codex"])[0], pi_gate.codex_call)
        self.assertIs(pi_gate.form([])[0], pi_gate.pi_call)


class FailsClosed(unittest.TestCase):
    """The hook programs as the engines start them, with the rules broken or the copy changed: never a silent yes."""

    def start(self, flag, stdin, env_extra, code=None):
        rules = {**os.environ, **agents.pi_gate("T1", "r1"), **env_extra}
        path = agents.runtime()[0] / "board/gates/pi_gate.py"
        argv = [sys.executable, "-I", "-S", "-c", code or launch.launcher({"": "pi", "--agy": "agy", "--codex": "codex"}[flag]),
                str(path), agents.runtime_sha("board/gates/pi_gate.py"), *([flag] if flag else [])]
        return subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=120, env=rules)

    def test_broken_rules_or_input_are_a_no_in_the_engines_own_form(self):
        for flag, deny in (("", lambda o: o["block"] is True),
                           ("--agy", lambda o: o["decision"] == "deny"),
                           ("--codex", lambda o: o["hookSpecificOutput"]["permissionDecision"] == "deny")):
            for stdin, env in (("{}", {"BOARD_PI_GATE": "{not json"}), ("{not json", {}), ("{}", {"BOARD_PI_GATE": ""})):
                with self.subTest(flag=flag or "pi", stdin=stdin[:8], env=bool(env)):
                    out = self.start(flag, stdin, env)
                    self.assertTrue(deny(json.loads(out.stdout)), (out.stdout, out.stderr[-300:]))

    def test_a_changed_copy_is_a_no_or_a_question_in_the_engines_own_form(self):
        for kind, flag, check in (("claude", None, lambda o: o["hookSpecificOutput"]["permissionDecision"] == "ask"),
                                  ("pi", "", lambda o: o["block"] is True),
                                  ("agy", "--agy", lambda o: o["decision"] == "deny"),
                                  ("codex", "--codex", lambda o: o["hookSpecificOutput"]["permissionDecision"] == "deny")):
            with self.subTest(kind=kind):
                program = "policy_hook.py" if flag is None else "pi_gate.py"
                path = agents.runtime()[0] / program
                argv = [sys.executable, "-I", "-S", "-c", launch.launcher(kind), str(path), "0" * 64, *([flag] if flag else [])]
                out = subprocess.run(argv, input="{}", capture_output=True, text=True, timeout=60)
                self.assertEqual(out.returncode, 0)
                said = json.loads(out.stdout)
                self.assertTrue(check(said), said)
                self.assertIn("changed on disk", json.dumps(said))

    def test_the_launchers_agy_and_codex_read_as_one_command_line_have_no_double_quote(self):
        for kind in ("agy", "codex"):
            self.assertNotIn('"', launch.launcher(kind), kind)
        for kind in launch.DENY:
            self.assertNotIn("\n", launch.launcher(kind), kind)

    def test_the_launchers_the_board_uses_come_from_this_table(self):
        self.assertEqual(agents.LAUNCH, launch.launcher("claude"))
        self.assertEqual(agents.LAUNCH_GATE, launch.launcher("pi"))
        self.assertEqual(agents.LAUNCH_CODEX_GATE, launch.launcher("codex"))
        from board.engines import antigravity
        self.assertEqual(antigravity.LAUNCH_GATE, launch.launcher("agy"))


if __name__ == "__main__":
    unittest.main()
