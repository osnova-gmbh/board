"""board/engines/ imports the pure modules from agent_engines (osnova-gmbh/agent-engines) instead of carrying copies.

The board's names are the very same objects as the shared package's: a type check, a table lookup or an isinstance in one
holds for the other. What the board keeps of its own is checked too: BoardHost as the default host of a run, and the
context size TokenCount keeps for compaction. Run:  python -I tests/test_agent_engines_shared.py
"""
import importlib
import pathlib
import re
import sys
import tomllib
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

import agent_engines

from board.engines import base, caps, cloudreceipts, events, handover, host, usage, wording

PURE = ("caps", "cloudreceipts", "codex_paths", "events", "gate", "git", "handover", "host", "limits", "oneshot",
        "pricing", "quota", "text", "usage", "wording")


class BoardEnginesAreAgentEngines(unittest.TestCase):
    def test_named_objects_are_the_shared_packages_own(self):
        self.assertIs(caps.Capabilities, agent_engines.caps.Capabilities)
        self.assertIs(caps.CAPS, agent_engines.caps.CAPS)
        self.assertIs(host.SessionSpec, agent_engines.host.SessionSpec)
        self.assertIs(base.SessionSpec, agent_engines.host.SessionSpec)
        self.assertIs(base.RunPlan, agent_engines.base.RunPlan)
        self.assertIs(base.RunHost, agent_engines.base.RunHost)
        self.assertIs(events.read, agent_engines.events.read)
        self.assertIs(handover.pick_next, agent_engines.handover.pick_next)
        self.assertIs(wording.SIGNATURES, agent_engines.wording.SIGNATURES)
        self.assertIs(cloudreceipts.guard_path, agent_engines.cloudreceipts.guard_path)

    def test_every_public_function_and_class_of_a_pure_module_comes_from_agent_engines(self):
        for name in PURE:
            with self.subTest(module=name):
                mod = importlib.import_module(f"board.engines.{name}")
                shared = importlib.import_module(f"agent_engines.{name}")
                own = [k for k, v in vars(mod).items() if callable(v) and getattr(v, "__module__", "") == mod.__name__]
                # usage.TokenCount is the one board subclass (context_tokens); every other callable is shared
                self.assertEqual(own, ["TokenCount"] if name == "usage" else [], f"board/engines/{name}.py defines {own}")
                for k, v in vars(mod).items():
                    if not k.startswith("__") and k in vars(shared) and not (name == "usage" and k == "TokenCount"):
                        self.assertIs(v, vars(shared)[k], f"board.engines.{name}.{k}")

    def test_the_dependency_is_the_pinned_release(self):
        deps = tomllib.loads((HERE / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
        pins = [d for d in deps if d.startswith("agent-engines")]
        self.assertEqual(pins, ["agent-engines @ git+https://github.com/osnova-gmbh/agent-engines.git@v0.1.0"])
        self.assertEqual(agent_engines.__version__, "0.1.0")
        # the isolated Pydantic job in CI installs the same release (it has no project environment)
        workflow = (HERE / ".github" / "workflows" / "checks.yml").read_text(encoding="utf-8")
        self.assertEqual(set(re.findall(r'"(agent-engines @ [^"]+)"', workflow)), set(pins))


class BoardKeepsItsOwnHost(unittest.TestCase):
    def test_a_run_without_a_host_is_planned_on_the_board(self):
        ctx = base.RunContext("T1", {}, {}, "r1", "hi")
        self.assertIsInstance(ctx, agent_engines.base.RunContext)
        self.assertIsInstance(ctx.on(), base.BoardHost)
        self.assertIsInstance(ctx._run_host(), base.BoardHost)
        self.assertIsInstance(base.board_host(), agent_engines.host.LocalHost)
        self.assertIsInstance(base.board_host(), base.RunHost)

    def test_a_host_without_run_folders_is_still_refused(self):
        ctx = base.RunContext("T1", {}, {}, "r1", "hi", host=host.LocalHost())
        with self.assertRaises(TypeError):
            ctx.run_dir()


class TokenCountKeepsTheContextSize(unittest.TestCase):
    def test_claude_assistant_lines_give_the_latest_context(self):
        tc = usage.TokenCount(fresh=True)
        tc.see({"type": "assistant", "message": {"usage": {"input_tokens": 10, "cache_creation_input_tokens": 5,
                                                             "cache_read_input_tokens": 100}}})
        tc.see({"type": "assistant", "message": {"usage": {"input_tokens": 3, "cache_read_input_tokens": 200}}})
        self.assertEqual(tc.context_tokens(), 203)

    def test_a_runner_line_counts_once(self):
        tc = usage.TokenCount(engine="pi")
        line = {"type": "board.usage", "usageEventId": "e1", "engine": "pi", "model": "m", "in": 7, "cw": 1, "cr": 2,
                "out": 4}
        tc.see(line)
        self.assertEqual(tc.context_tokens(), 10)
        tc.see({**line, "in": 70})   # the same event again: the parent skips it, and so does the context
        self.assertEqual(tc.context_tokens(), 10)
        self.assertEqual(tc.fields()["tokens"], 12)

    def test_codex_token_count_reads_the_last_call(self):
        tc = usage.TokenCount(engine="codex", at=1.7e9)
        tc.see({"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"input_tokens": 900, "cached_input_tokens": 400, "output_tokens": 50},
            "last_token_usage": {"input_tokens": 300}}}})
        self.assertEqual(tc.context_tokens(), 300)


if __name__ == "__main__":
    unittest.main()
