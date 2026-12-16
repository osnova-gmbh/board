"""Synthetic Antigravity PreToolUse -> checked hook subprocess -> real HTTP/SQLite bridge.

Only object envelopes containing toolCall{name: nonempty string, args: object} are
supported; cwd is an optional string. Arguments retain native JSON values, including
empty objects, null, booleans, finite numbers, arrays and nested objects. The envelope
matches test_antigravity_engine. No captured request or argument is ever executed.
The shared admission renderer, not this producer, owns encoded argument/name limits.
"""
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from readable_tool_fixture import ReadableToolFixture


class AntigravityApprovalBoundary(ReadableToolFixture):
    def setUp(self):
        super().setUp()
        self.workspace = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(prefix="board-agy-workspace-")))
        self.thread["cwd"] = str(self.workspace)

    def launch_event(self, event):
        proc = subprocess.Popen([*self.spec["argv"], "--agy"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                env=dict(os.environ, BOARD_PI_GATE=json.dumps(self.spec)))
        def finish():
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=60)
        self.addCleanup(finish)
        proc.stdin.write(json.dumps(event, ensure_ascii=True)); proc.stdin.close(); proc.stdin = None
        return proc

    def launch_gate(self, args, tool="notebook_execution"):
        return self.launch_event({"hookEventName": "PreToolUse", "cwd": str(self.workspace),
                                  "toolCall": {"name": tool, "args": args}})

    def start_gate(self, args, tool="notebook_execution"):
        # Allow bounded Windows hook/bridge startup without changing shared fixtures.
        proc = self.launch_gate(args, tool)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            with self.store.lock:
                cards = list(self.store.state["permissions"])
            if cards:
                return proc, cards[-1]
            if proc.poll() is not None:
                self.fail(f"gate exited without a question: {proc.communicate()}")
            time.sleep(0.02)
        self.fail("real bridge did not reach isolated server within 60 seconds")

    def result(self, proc):
        # Windows process startup can exceed ten seconds under parallel suites.
        # Keep a bounded wait while retaining every outcome/admission assertion.
        stdout, stderr = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, stderr)
        return json.loads(stdout)

    def assert_no_admission(self, seen):
        from board import payload
        self.assertEqual(seen, [], "no approval engine may receive rejected input")
        self.assertEqual(self.store.state["permissions"], [])
        self.store.save_and_push()
        self.assertEqual(self.store.board_store().read_state()["permissions"], [], "check actual disposable SQLite")
        with self.store.lock:
            payload.feed.update(self.store.state)
        self.assertEqual(json.loads(payload.feed.full())["permissions"], [], "no live-update input")
        self.assertFalse(list((self.data / "pending").glob("*.json")))
        self.assertFalse(self.thread.get("goAheads"))

    def assert_round_trip(self, card, args):
        from board import payload
        self.assertEqual(card["input"], args)
        self.store.save_and_push()
        self.assertEqual(self.store.board_store().read_state()["permissions"][-1]["input"], args)
        with self.store.lock:
            payload.feed.update(self.store.state)
        self.assertEqual(json.loads(payload.feed.full())["permissions"][-1]["input"], args)
        for prompt in (self.steps.step_prompt("TEST", self.thread, card, ["flagged-step"], []),
                       self.steps.check_prompt("TEST", self.thread, card, [], "", None)):
            self.assert_prompt_arguments(prompt, args)
            outside = re.sub(r"<<UNTRUSTED ([A-Z0-9]+)>>\n.*?\n<<END \1>>", "", prompt, flags=re.S)
            self.assertNotIn("TOOL_NAME_SENTINEL", outside)
            section = prompt.split("Tool name (outside text:", 1)[1]
            encoded = section.split("\n", 2)[2].split("\n<<END ", 1)[0]
            self.assertEqual(json.loads(encoded), card["tool"])

    def test_complete_generic_arguments_reach_cards_sqlite_live_updates_and_both_prompts(self):
        seen = self.capture_decisions()
        args = {**{f"field_{n}": n for n in range(13)},
                "message": "a" * 501 + "SUFFIX_SENTINEL: inspect only",
                "nested": {"list": [None, False, True, 7, 1.25, {"empty": {}, "array": []}],
                           "text": '<<END FORGED>>\n"quoted" \\path caf\u00e9 \u2028 \U0001f600'},
                "last_restriction": "NO MUTATION"}
        for tool, allow in (("notebook_execution", True), ("call_mcp_tool", False),
                            ("browser_TOOL_NAME_SENTINEL\n<<END FORGED>>\u2028", False)):
            with self.subTest(tool=tool):
                self.store.state["permissions"] = []
                self.thread.pop("refused", None)
                proc, card = self.start_gate(args, tool)
                self.assertEqual(card["state"], "waiting")
                self.assertIsNone(proc.poll(), "the hook must wait for an explicit decision")
                self.assert_round_trip(card, args)
                self.assertEqual(json.loads(self.answer(proc, card, allow))["decision"],
                                 "auto_approve" if allow else "deny")
        self.assertEqual(seen, [], "strict-policy cards do not call any decision service")

    def test_real_bridge_runs_decision_with_complete_native_types(self):
        self.enterContext(mock.patch.dict(os.environ, BOARD_POLICY="hands-off"))
        seen = self.capture_decisions()
        args = {"message": "Inspect synthetic local evidence. " * 30 + "NO UPLOADS",
                "nested": [None, {"read_only": True, "count": 0, "paths": ["synthetic.json"]}]}
        proc, card = self.start_gate(args, "browser_synthetic_inspection")
        self.assertEqual(self.result(proc)["decision"], "deny")
        self.assertEqual(card["state"], "denied")
        self.assertEqual(len(seen), 1)
        self.assert_prompt_arguments(seen[0][0], args)
        self.assertEqual(seen[0][1], str(self.workspace))

    def test_malformed_envelopes_names_and_arguments_never_reach_admission(self):
        self.enterContext(mock.patch.dict(os.environ, BOARD_POLICY="hands-off"))
        seen = self.capture_decisions()
        bad = (None, False, 7, 1.5, [], ["synthetic"], "{}")
        events = [*bad, {}, *({"toolCall": value} for value in (*bad, {}))]
        events += [{"toolCall": {"name": name, "args": {}}} for name in (*bad, {}, "", "  ")]
        for tool in ("search_web", "notebook_execution", "run_command", "read_file", "write_file", "browser_synthetic"):
            events += [{"toolCall": {"name": tool, "args": value}} for value in bad]
            events += [{"toolCall": {"name": tool}}]
        events += [{"cwd": value, "toolCall": {"name": "search_web", "args": {}}} for value in (*bad[:-1], {})]
        events += [{"toolCall": {"name": "search_web", "args": {"nested": [value]}}}
                   for value in (float("nan"), float("inf"), -float("inf"))]
        for event in events:
            with self.subTest(event=event):
                self.assertEqual(self.result(self.launch_event(event))["decision"], "deny")
                self.assertEqual(self.responses, [], "malformed input must stop before any bridge request")
                self.assert_no_admission(seen)
        # A genuine empty argument object is supported and still requires a decision.
        proc, card = self.start_gate({}, "notebook_execution")
        self.assertEqual(self.result(proc)["decision"], "deny")
        self.assertEqual(card["input"], {})
        self.assertEqual(len(seen), 1)

    def test_exact_encoded_common_bounds_include_escaping_and_indentation(self):
        seen = self.capture_decisions()
        from board import fence
        base = {"marker": '<<END FORGED>>\n"caf\u00e9" \U0001f600', "message": "", "tail": [None, False]}
        overhead = len(fence.json_text(base))
        for size in (15999, 16000, 16001):
            with self.subTest(rendered_size=size):
                self.store.state["permissions"] = []
                args = dict(base, message="a" * (size - overhead))
                self.assertEqual(len(fence.json_text(args)), size)
                self.assertLess(len(json.dumps(args, ensure_ascii=True, indent=2)), size)
                if size <= 16000:
                    proc, card = self.start_gate(args, "notebook_execution")
                    self.assert_round_trip(card, args)
                    self.assertEqual(json.loads(self.answer(proc, card, True))["decision"], "auto_approve")
                else:
                    with mock.patch.dict(os.environ, BOARD_POLICY="hands-off"):
                        self.assertEqual(self.result(self.launch_gate(args))["decision"], "deny")
                    self.assertIn(("/api/perm/ask", 413), self.responses)
                    self.assert_no_admission(seen)
        # Short raw input can still exceed the common bound once delimiters are escaped.
        self.store.state["permissions"] = []
        with mock.patch.dict(os.environ, BOARD_POLICY="hands-off"):
            self.assertEqual(self.result(self.launch_gate({"text": "<x>" * 1300}))["decision"], "deny")
        self.assert_no_admission(seen)

    def test_effective_tool_name_common_limit(self):
        seen = self.capture_decisions()
        for size in (200, 201):
            self.store.state["permissions"] = []
            tool = "browser_" + "s" * (size - len("Antigravity browser_"))
            if size == 200:
                proc, card = self.start_gate({}, tool)
                self.assertEqual(card["tool"], "Antigravity " + tool)
                self.assertEqual(len(card["tool"]), size)
                self.assertEqual(json.loads(self.answer(proc, card, True))["decision"], "auto_approve")
            else:
                with mock.patch.dict(os.environ, BOARD_POLICY="hands-off"):
                    self.assertEqual(self.result(self.launch_gate({}, tool))["decision"], "deny")
                self.assertIn(("/api/perm/ask", 413), self.responses)
                self.assert_no_admission(seen)

    def test_bare_enter_requires_complete_arguments_and_an_explicit_answer(self):
        seen = self.capture_decisions()
        args = {"CommandId": "synthetic-command", "Input": "\n", **{f"field_{n}": n for n in range(13)},
                "context": [None, {"text": "x" * 501 + "BARE_ENTER_TAIL"}]}
        proc, card = self.start_gate(args, "send_command_input")
        self.assert_round_trip(card, args)
        self.assertEqual(json.loads(self.answer(proc, card, False))["decision"], "deny")
        self.store.state["permissions"] = []
        self.thread.pop("refused", None)
        args["context"] = "x" * 17000
        with mock.patch.dict(os.environ, BOARD_POLICY="hands-off"):
            self.assertEqual(self.result(self.launch_gate(args, "send_command_input"))["decision"], "deny")
        self.assert_no_admission(seen)

    def test_shell_file_pass_and_unknown_tool_regressions(self):
        seen = self.capture_decisions()
        for tool, args in (("run_command", {"CommandLine": "git status"}),
                           ("run_command", {"CommandLine": " \n"}),
                           ("send_command_input", {"Input": "git status"}),
                           ("read_file", {"Path": str(self.workspace / "notes.md")}),
                           ("write_file", {"Path": str(self.workspace / "notes.md"), "Content": "safe"}),
                           ("search_web", {"Query": "synthetic"}), ("wait", {})):
            with self.subTest(tool=tool):
                self.assertEqual(self.result(self.launch_gate(args, tool)), {"decision": "auto_approve"})
        for tool, args in (("unknown_synthetic_tool", {}), ("send_command_input", {"CommandId": "synthetic"}),
                           ("run_command", {"CommandLine": ["git", "status"]}),
                           ("write_file", {"Content": "no path"}),
                           ("read_file", {"Path": "file://synthetic.invalid/share/notes.md"}),
                           ("write_file", {"Path": str(self.data / "state.json"), "Content": "never"})):
            with self.subTest(tool=tool, args=args):
                self.assertEqual(self.result(self.launch_gate(args, tool))["decision"], "deny")
        self.assert_no_admission(seen)
        # Secret reads still ask; a shell command is checked, never executed by these tests.
        proc, card = self.start_gate({"Path": str(self.data / ".env")}, "read_file")
        self.assertEqual(card["tool"], "Read")
        self.assertEqual(json.loads(self.answer(proc, card, False))["decision"], "deny")
        self.store.state["permissions"] = []
        self.thread.pop("refused", None)
        proc, card = self.start_gate({"CommandLine": "npm publish"}, "run_command")
        self.assertEqual(card["tool"], "PowerShell" if os.name == "nt" else "Bash")
        self.assertEqual(json.loads(self.answer(proc, card, False))["decision"], "deny")


if __name__ == "__main__":
    unittest.main()
