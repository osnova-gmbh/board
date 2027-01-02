"""The board's command hook (policy_hook.py), run the way Claude Code runs it: a process of its own (python -I), the tool
call as JSON on stdin, the answer as JSON on stdout.

Every command in this file is a string for the hook to sort: the hook never runs one, and neither does a test. The
policy is a file in a temp folder, named to the hook by env BOARD_POLICY: the user's own policy.json is never read.
Run:  python -I tests\\test_policy_hook.py
"""
import atexit
import concurrent.futures
import json
import importlib.util
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from typing import Any

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-policy-hook-test-"))
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
HERE = pathlib.Path(__file__).resolve().parent.parent
HOOK = HERE / "board" / "gates" / "policy_hook.py"

HANDS_OFF = {"preset": "hands-off", "production_names": ["invoice processor"]}
MERGE = "gh pr merge 12 --merge"
OPENAI = "curl -X POST https://api.openai.com/v1/responses -d @req.json"
PRODUCTION = "az containerapp update -n invoice-processor -g rg --image x"
OTHER_MACHINE = "ssh root@203.0.113.9 'docker compose up -d'"
# stand-ins for board/policy.py beside a copy of the hook: the hook loads the module by its path
POLICY_SAYS = ("import collections\nV = collections.namedtuple('V', 'action why')\n\n\n"
               "def command_verdict(command, cwd):\n    return V({action!r}, 'a stand-in')\n")
POLICY_FAILS = "def command_verdict(command, cwd):\n    raise RuntimeError('boom')\n"
POLICY_FAILS_AT_LENGTH = "def command_verdict(command, cwd):\n    raise RuntimeError('one\\ntwo\\r\\n three ' + 'x' * 5000)\n"
POLICY_DOES_NOT_LOAD = "def broken(:\n"
ERROR_LOG = "policy-hook-errors.log"     # in the logs folder of the board's data folder


def tool_call(command: Any, tool: str = "Bash", cwd: Any = "C:/x", **more: Any) -> dict[str, Any]:
    """What Claude Code gives a PreToolUse hook for one shell command (the fields the hook reads)."""
    return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {"command": command}, "cwd": cwd, **more}


class HookCase(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="case-", dir=TMP))
        self.hands_off = self.policy_file(HANDS_OFF)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def policy_file(self, content: Any, name: str = "policy.json") -> str:
        """A policy file in the temp folder (a dict as JSON, text as is): its path, for env BOARD_POLICY."""
        path = self.tmp / name
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        return str(path)

    def hook_copy(self, policy_module: str | None) -> pathlib.Path:
        """A copy of the hook in a folder of its own, with this text as its board/policy.py (None: without one)."""
        folder = pathlib.Path(tempfile.mkdtemp(prefix="copy-", dir=self.tmp))
        (folder / "board" / "gates").mkdir(parents=True)
        shutil.copy(HOOK, folder / "board" / "gates" / "policy_hook.py")
        if policy_module is not None:
            (folder / "board" / "policy.py").write_text(policy_module, encoding="utf-8")
        return folder / "board" / "gates" / "policy_hook.py"

    def answer(self, stdin: Any, policy: str | None = None, hook: pathlib.Path = HOOK,
               env: dict[str, str] | None = None) -> dict[str, str] | None:
        """Run the hook once on this stdin (bytes as they are, anything else as JSON). Whatever it was given, it ends
        with exit code 0 and says nothing (None) or one allow / ask of the shape Claude Code reads: never a deny."""
        data = stdin if isinstance(stdin, bytes) else json.dumps(stdin).encode("utf-8")
        env = {**os.environ, "BOARD_POLICY": policy or self.hands_off, "BOARD_DATA": str(self.tmp), **(env or {})}
        done = subprocess.run([sys.executable, "-I", str(hook)], input=data, capture_output=True, env=env, cwd=str(self.tmp),
                              timeout=120, check=False)
        shown = f"stdin {data[:300]!r}: exit code {done.returncode}, stdout {done.stdout[:300]!r}, stderr {done.stderr[-600:]!r}"
        self.assertEqual(done.returncode, 0, shown)
        out = done.stdout.decode("utf-8")
        if not out.strip():
            return None
        said = json.loads(out)
        self.assertEqual(list(said), ["hookSpecificOutput"], shown)
        inner = said["hookSpecificOutput"]
        self.assertEqual(set(inner), {"hookEventName", "permissionDecision", "permissionDecisionReason"}, shown)
        self.assertEqual(inner["hookEventName"], "PreToolUse", shown)
        self.assertIn(inner["permissionDecision"], ("allow", "ask"), shown)
        self.assertIsInstance(inner["permissionDecisionReason"], str, shown)
        self.assertTrue(inner["permissionDecisionReason"].strip(), shown)
        return inner

    def decision(self, stdin: Any, policy: str | None = None, hook: pathlib.Path = HOOK) -> str:
        """ "allow", "ask", or "" when the hook says nothing."""
        said = self.answer(stdin, policy, hook)
        return said["permissionDecision"] if said else ""

    def decisions(self, stdins: list[Any], policy: str | list[str] | None = None,
                  hook: pathlib.Path | list[pathlib.Path] = HOOK) -> list[str]:
        """decision() for each stdin, in their order. The hook's processes run side by side: starting one is what
        takes the time. policy and hook: one for all of them, or a list with one for each."""
        policies = policy if isinstance(policy, list) else [policy] * len(stdins)
        hooks = hook if isinstance(hook, list) else [hook] * len(stdins)
        self.assertEqual((len(policies), len(hooks)), (len(stdins), len(stdins)), "one policy and one hook for each stdin")
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            return list(pool.map(self.decision, stdins, policies, hooks))

    def assert_decisions(self, expected: str, commands: list[str], **call: Any) -> None:
        """The hook says this ("" for nothing) to each of the commands, each one a tool call of its own."""
        for command, said in zip(commands, self.decisions([tool_call(c, **call) for c in commands]), strict=True):
            with self.subTest(command=command[:80]):
                self.assertEqual(said, expected)


class SaysNothing(HookCase):
    """Nothing on stdout: the command takes the agent's normal permission path, as without the hook."""

    def test_commands_that_are_nobodys_business(self):
        self.assert_decisions("", ["ls", "git status", "npm test", 'git commit -m "deploy to production"'])

    def test_tools_that_are_not_a_shell(self):
        events = [
            {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": "notes.txt"}, "cwd": "C:/x"},
            {"hook_event_name": "PreToolUse", "tool_input": {"command": "npm publish"}, "cwd": "C:/x"},      # no tool named
        ]
        for event, said in zip(events, self.decisions(events), strict=True):
            with self.subTest(event=event):
                self.assertEqual(said, "")

    def test_empty_stdin_is_no_tool_call(self):
        self.assertEqual(self.decision(b""), "")

    def test_a_shell_call_without_a_command(self):
        tool_inputs = [{"command": ["npm", "publish"]}, {"command": "   "}, {}, None]
        events = [{"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": x, "cwd": "C:/x"} for x in tool_inputs]
        for tool_input, said in zip(tool_inputs, self.decisions(events), strict=True):
            with self.subTest(tool_input=tool_input):
                self.assertEqual(said, "")

    def test_a_tool_input_that_is_no_object_is_a_question(self):
        self.assertEqual(self.decision({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": "npm publish",
                                        "cwd": "C:/x"}), "ask")

    def test_an_event_that_is_not_before_a_tool_call(self):
        self.assertEqual(self.decision(tool_call("npm publish", hook_event_name="PostToolUse")), "")

    def test_the_threads_own_steps_that_are_not_let_through(self):
        self.assert_decisions("ask", ["git push origin feature/x", OTHER_MACHINE])

    def test_a_let_through_step_with_other_work_beside_it(self):
        self.assertEqual(self.decision(tool_call("npm test; " + OPENAI)), "ask")


class Answers(HookCase):
    def test_allow_for_a_step_the_policy_lets_the_agent_take_by_itself(self):
        self.assert_decisions("allow", [OPENAI, "curl https://api.anthropic.com/v1/messages -d @req.json"])

    def test_ask_for_a_step_someone_else_decides(self):
        self.assert_decisions("ask", [MERGE,                           # the orchestrator's under hands-off
                                      PRODUCTION, "npm publish",       # the user's
                                      "git status && npm publish"])

    def test_the_powershell_tool_is_a_shell_too(self):
        self.assert_decisions("ask", ["npm publish"], tool="PowerShell")
        self.assert_decisions("allow", [OPENAI], tool="PowerShell")

    def test_an_event_without_a_name_counts_as_before_a_tool_call(self):
        self.assertEqual(self.decision({"tool_name": "Bash", "tool_input": {"command": "npm publish"}}), "ask")

    def test_a_whole_tool_call_as_claude_code_writes_it(self):
        # raw UTF-8, a line break at the end, and the fields the hook has no use for
        subject = "Caf" + chr(0xE9) + " " + chr(0x201C) + "menu" + chr(0x201D) + " " + chr(0x410) + chr(0x431) + chr(0x432)
        event = tool_call(f'gh pr merge 12 --merge --subject "{subject}"', session_id="a-session",
                          transcript_path="C:/x/transcript.jsonl", permission_mode="default", tool_use_id="a-tool-use")
        self.assertEqual(self.decision(json.dumps(event, ensure_ascii=False).encode("utf-8") + b"\n"), "ask")

    def test_a_long_command_and_one_of_several_lines(self):
        self.assert_decisions("ask", ["echo " + "x" * 100000 + " && npm publish", "echo one\nnpm publish\necho two"])


class Folder(HookCase):
    """cwd of the tool call: a push that names no branch goes to the branch checked out in that folder."""

    def checkout(self, name: str, branch: str) -> str:
        folder = self.tmp / name
        (folder / ".git").mkdir(parents=True)
        (folder / ".git" / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8")
        return str(folder)

    def test_the_folder_of_the_tool_call_says_which_branch_a_push_goes_to(self):
        feature, main = self.checkout("feature", "feature/x"), self.checkout("main", "main")
        self.assert_decisions("ask", ["git push", "git push -u origin HEAD"], cwd=feature)
        self.assert_decisions("ask", ["git push", "git push -u origin HEAD"], cwd=main)

    def test_without_a_folder_the_push_counts_as_one_to_the_main_branch(self):
        no_folder = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "git push"}}
        self.assertEqual(self.decisions([no_folder, tool_call("git push", cwd=None)]), ["ask", "ask"])


class OtherPolicies(HookCase):
    def test_a_preset_named_in_the_environment(self):
        presets = ["hands-off", "balanced", "strict"]
        self.assertEqual(self.decisions([tool_call(OPENAI)] * 3, policy=presets), ["allow", "ask", "ask"])

    def test_the_users_file_decides(self):
        make_ship = {"preset": "hands-off", "commands": {"production": ["^make ship\\b"]}}
        cases = [
            ({"preset": "balanced"}, OPENAI, "ask"),                                   # the orchestrator's there
            ({"preset": "balanced"}, OTHER_MACHINE, "ask"),
            ({"preset": "hands-off", "classes": {"external-ai": "user"}}, OPENAI, "ask"),
            ({"preset": "hands-off", "classes": {"merge-pr": "thread"}}, MERGE, "allow"),
            (make_ship, "make ship", "ask"),                                           # a pattern of the user's own
            (make_ship, "make test", ""),
            ({"preset": "hands-off", "ai_hosts": ["llm.example.net"]},
             "curl -X POST https://llm.example.net/v1/chat -d @req.json", "allow"),    # an AI service of the user's own
            ({"preset": "hands-off", "production_names": ["ledger"]}, "ssh root@ledger-box 'docker compose up -d'", "ask"),
            ({"preset": "hands-off"}, "ssh root@ledger-box 'docker compose up -d'", "ask"),
        ]
        files = [self.policy_file(content, f"own-{i}.json") for i, (content, _command, _said) in enumerate(cases)]
        said = self.decisions([tool_call(command) for _content, command, _said in cases], policy=files)
        for (content, command, expected), got in zip(cases, said, strict=True):
            with self.subTest(content=content, command=command):
                self.assertEqual(got, expected)

    def test_a_policy_file_that_cant_be_read_lets_nothing_more_through(self):
        (self.tmp / "a-folder.json").mkdir()
        unreadable = {"broken JSON": self.policy_file("{ not json", "broken.json"), "a list": self.policy_file("[1]", "list.json"),
                      "a folder": str(self.tmp / "a-folder.json")}
        every = {**unreadable, "no such file": str(self.tmp / "nope.json")}
        for what, said in zip(every, self.decisions([tool_call(MERGE)] * len(every), policy=list(every.values())), strict=True):
            with self.subTest(policy=what, command=MERGE):
                self.assertEqual(said, "ask")
        # the default preset applies (balanced), where sending to an AI service is the orchestrator's
        for what, said in zip(unreadable, self.decisions([tool_call(OPENAI)] * len(unreadable), policy=list(unreadable.values())),
                              strict=True):
            with self.subTest(policy=what, command=OPENAI):
                self.assertEqual(said, "ask")


class NeverInTheWay(HookCase):
    """Whatever goes wrong inside the hook, it asks (the board decides) and ends with exit code 0. It never says no."""

    def copies_say(self, policy_modules: list[str | None]) -> list[str]:
        """What a copy of the hook with each of these policy modules says to `npm publish`."""
        hooks = [self.hook_copy(module) for module in policy_modules]
        return self.decisions([tool_call("npm publish")] * len(hooks), hook=hooks)

    def test_a_copy_reads_the_policy_module_beside_it(self):
        self.assertEqual(self.copies_say([POLICY_SAYS.format(action="allow"), POLICY_SAYS.format(action="user"),
                                          POLICY_SAYS.format(action="orchestrator")]), ["allow", "ask", "ask"])

    def test_without_its_policy_module_or_with_one_that_does_not_load_or_fails(self):
        self.assertEqual(self.copies_say([None, POLICY_DOES_NOT_LOAD, POLICY_FAILS]), ["ask", "ask", "ask"])

    def test_stdin_that_can_not_be_read_as_a_tool_call_is_a_question_too(self):
        stdins = [b"{not json", b"[1, 2]", b"null", bytes([255, 254]) + b"{"]
        for stdin, said in zip(stdins, self.decisions(stdins), strict=True):
            with self.subTest(stdin=stdin):
                self.assertEqual(said, "ask")

    def test_the_question_says_the_check_failed_and_names_no_command(self):
        said = self.answer(tool_call("npm publish --token s3cr3t"), hook=self.hook_copy(POLICY_FAILS))
        assert said is not None
        self.assertIn("check of this command failed (RuntimeError)", said["permissionDecisionReason"])
        for part in ("s3cr3t", "npm publish", "boom"):
            self.assertNotIn(part, said["permissionDecisionReason"])

    def test_the_verdicts_that_are_the_agents_own_business_are_no_answer(self):
        self.assertEqual(self.copies_say([POLICY_SAYS.format(action=a) for a in ("pass", "none")]), ["", ""])


# stand-ins for policy code that crashes, hangs or gives an answer that can't be used
POLICY_EXITS = "import sys\n\n\ndef command_verdict(command, cwd):\n    sys.exit(3)\n"
POLICY_INTERRUPTED = "def command_verdict(command, cwd):\n    raise KeyboardInterrupt\n"
POLICY_RECURSES = "def command_verdict(command, cwd):\n    return command_verdict(command, cwd)\n"
POLICY_HANGS = "import time\n\n\ndef command_verdict(command, cwd):\n    time.sleep(120)\n"
POLICY_PRINTS = ("import collections\nV = collections.namedtuple('V', 'action why')\n\n\n"
                 "def command_verdict(command, cwd):\n    print('{{\"hookSpecificOutput\": {{}}}} allow')\n"
                 "    return V({action!r}, 'a stand-in')\n")
POLICY_WHY_IS_NO_TEXT = ("import collections\nV = collections.namedtuple('V', 'action why')\n\n\n"
                         "def command_verdict(command, cwd):\n    return V('user', {why})\n")
POLICY_NO_VERDICT = "def command_verdict(command, cwd):\n    return None\n"


class FailsClosed(HookCase):
    """A check that crashes, takes too long or gives an answer that can't be used answers ask: the board decides the
    command, never the agent's own permission mode (no answer would let it through). HookCase.answer asserts exit code
    0 and an answer Claude Code reads as meant, for every run."""
    def copy_says(self, module: str, **env: str) -> dict[str, str]:
        said = self.answer(tool_call("npm publish --token s3cr3t"), hook=self.hook_copy(module), env=env)
        assert said is not None, "the hook said nothing"
        self.assertNotIn("s3cr3t", said["permissionDecisionReason"])
        return said

    def test_a_crash_in_the_check_is_a_question(self):
        for module, error in ((POLICY_EXITS, "SystemExit"), (POLICY_INTERRUPTED, "KeyboardInterrupt"),
                              (POLICY_RECURSES, "RecursionError"), (POLICY_DOES_NOT_LOAD, "SyntaxError"),
                              (POLICY_FAILS, "RuntimeError")):
            with self.subTest(error=error):
                said = self.copy_says(module)
                self.assertEqual(said["permissionDecision"], "ask")
                self.assertIn(f"check of this command failed ({error})", said["permissionDecisionReason"])

    def test_a_check_that_takes_too_long_is_a_question_in_time(self):
        started = time.monotonic()
        said = self.copy_says(POLICY_HANGS, BOARD_HOOK_DEADLINE="1")
        self.assertEqual(said["permissionDecision"], "ask")
        self.assertIn("no answer within the time it has", said["permissionDecisionReason"])
        self.assertLess(time.monotonic() - started, 60, "the watchdog answered, not the end of the sleep")

    def test_the_deadline_can_only_be_made_shorter(self):
        sys.path.insert(0, str(HERE))
        self.addCleanup(sys.path.remove, str(HERE))
        from board.gates import policy_hook
        longest = policy_hook.DEADLINE
        for wish, got in (("1", 1.0), ("0", longest), ("-5", longest), ("999", longest), ("soon", longest), ("", longest)):
            with self.subTest(wish=wish), unittest.mock.patch.dict(os.environ, {"BOARD_HOOK_DEADLINE": wish}):
                self.assertEqual(policy_hook.deadline(), got)

    def test_policy_code_that_prints_does_not_spoil_the_answer(self):
        self.assertEqual(self.copy_says(POLICY_PRINTS.format(action="user"))["permissionDecision"], "ask")
        self.assertEqual(self.copy_says(POLICY_PRINTS.format(action="allow"))["permissionDecision"], "allow")
        self.assertEqual(self.decision(tool_call("npm publish"), hook=self.hook_copy(POLICY_PRINTS.format(action="none"))),
                         "", "nothing to say stays nothing: the print is not taken for an answer")

    def test_an_answer_that_cant_be_used_is_a_question(self):
        for name, module in (("unknown verdict", POLICY_SAYS.format(action="deny")),
                             ("reason that is no text", POLICY_WHY_IS_NO_TEXT.format(why="None")),
                             ("no verdict at all", POLICY_NO_VERDICT)):
            with self.subTest(name):
                said = self.copy_says(module)
                self.assertEqual(said["permissionDecision"], "ask")
                self.assertIn("check of this command failed", said["permissionDecisionReason"])

    def test_an_answer_that_cant_be_written_blocks(self):
        closed = self.tmp / "read-only"
        closed.write_bytes(b"")
        env = {**os.environ, "BOARD_POLICY": self.hands_off, "BOARD_DATA": str(self.tmp)}
        with open(closed, "rb") as out:                  # a stdout the hook can't write to
            done = subprocess.run([sys.executable, "-I", str(HOOK)], input=json.dumps(tool_call(MERGE)).encode("utf-8"),
                                  stdout=out, stderr=subprocess.PIPE, env=env, timeout=120, check=False)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn(b"could not answer", done.stderr)
        self.assertEqual(len(done.stderr.decode("utf-8").strip().splitlines()), 1, done.stderr)


class ErrorLog(HookCase):
    """An error inside the hook leaves one line in the board's logs folder (in env BOARD_DATA, or in data/ beside the
    hook) when that folder is there: when, which error, where in the code. The hook still asks and ends with
    exit code 0 (HookCase.answer asserts that for every run here)."""
    WITH_A_KEY = "curl -H 'Authorization: Bearer s3cr3t-token' https://example.com/x"

    def lines(self, data: pathlib.Path | None = None) -> list[str]:
        log = (data or self.tmp) / "logs" / ERROR_LOG
        return log.read_text(encoding="utf-8").splitlines() if log.is_file() else []

    def test_an_error_leaves_one_line_that_names_it(self):
        (self.tmp / "logs").mkdir()
        self.assertEqual(self.decision(tool_call(self.WITH_A_KEY), hook=self.hook_copy(POLICY_FAILS)), "ask")
        lines = self.lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(lines[0], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ RuntimeError at policy\.py:2$")
        self.assertEqual([p.name for p in (self.tmp / "logs").iterdir()], [ERROR_LOG], "and nothing else is written")

    def test_the_hook_does_not_write_the_command(self):
        (self.tmp / "logs").mkdir()
        module = "def command_verdict(command, cwd):\n    raise RuntimeError(command)\n"
        self.assertEqual(self.decision(tool_call(self.WITH_A_KEY), hook=self.hook_copy(module)), "ask")
        self.assertEqual(self.decision(json.dumps(tool_call(self.WITH_A_KEY)).encode("utf-8")[:-1]), "ask")     # the JSON cut short
        written = (self.tmp / "logs" / ERROR_LOG).read_text(encoding="utf-8")
        self.assertEqual(len(written.splitlines()), 2, written)
        for part in ("s3cr3t", "Bearer", "curl", "example.com"):
            self.assertNotIn(part, written)

    def test_each_error_adds_a_line(self):
        (self.tmp / "logs").mkdir()
        hooks = [self.hook_copy(module) for module in (POLICY_FAILS, POLICY_DOES_NOT_LOAD, None)]
        for hook in hooks:                                         # one after the other: the lines keep their order
            self.assertEqual(self.decision(tool_call("npm publish"), hook=hook), "ask")
        for stdin in (b"{not json", b"[1, 2]"):
            self.assertEqual(self.decision(stdin), "ask")
        lines = self.lines()
        self.assertEqual(len(lines), 5, lines)
        for line, error in zip(lines, ["RuntimeError at ", "SyntaxError at ", "FileNotFoundError at ", "JSONDecodeError at ",
                                       "AttributeError at "], strict=True):
            with self.subTest(error=error):
                self.assertIn(" " + error, line)

    def test_a_long_error_of_several_lines_is_one_short_line(self):
        (self.tmp / "logs").mkdir()
        self.assertEqual(self.decision(tool_call("npm publish"), hook=self.hook_copy(POLICY_FAILS_AT_LENGTH)), "ask")
        written = (self.tmp / "logs" / ERROR_LOG).read_bytes()
        self.assertEqual((written.count(b"\n"), written.count(b"\r"), written[-1:]), (1, 0, b"\n"), written[:200])
        self.assertIn(b" RuntimeError at ", written)
        self.assertNotIn(b"one", written)
        self.assertLess(len(written), 400)
        self.assertTrue(written.rstrip().endswith(b" at policy.py:2"), written[-60:])

    def test_without_the_logs_folder_nothing_is_written(self):
        self.assertEqual(self.decision(tool_call("npm publish"), hook=self.hook_copy(POLICY_FAILS)), "ask")
        self.assertEqual(self.decision(b"{not json"), "ask")
        self.assertFalse((self.tmp / "logs").exists(), "the hook makes no folder")
        self.assertEqual([str(p) for p in self.tmp.rglob(ERROR_LOG)], [])

    def test_a_call_that_works_writes_nothing(self):
        (self.tmp / "logs").mkdir()
        self.assertEqual(self.decisions([tool_call("ls"), tool_call(OPENAI), tool_call(MERGE), tool_call("npm publish", tool="Write"),
                                         tool_call("   ")]), ["", "allow", "ask", "ask", ""])
        self.assertEqual(list((self.tmp / "logs").iterdir()), [])

    def test_a_log_that_cant_be_written_is_no_reason_to_be_in_the_way(self):
        (self.tmp / "logs" / ERROR_LOG).mkdir(parents=True)        # a folder stands where the log would be
        self.assertEqual(self.decision(tool_call("npm publish"), hook=self.hook_copy(POLICY_FAILS)), "ask")
        self.assertEqual(list((self.tmp / "logs" / ERROR_LOG).iterdir()), [])

    def test_a_log_that_has_grown_large_is_left_as_it_is(self):
        (self.tmp / "logs").mkdir()
        (self.tmp / "logs" / ERROR_LOG).write_bytes(b"x" * 1_000_001)
        self.assertEqual(self.decision(tool_call("npm publish"), hook=self.hook_copy(POLICY_FAILS)), "ask")
        self.assertEqual((self.tmp / "logs" / ERROR_LOG).stat().st_size, 1_000_001)

    def test_without_board_data_the_log_is_in_data_of_the_hooks_board_folder(self):
        # Only ever with a copy of the hook: data/ of the real board folder is the board's own.
        hook = self.hook_copy(POLICY_FAILS)
        home = hook.parents[2]                      # board/gates/policy_hook.py -> the copy's board folder
        (home / "data" / "logs").mkdir(parents=True)
        env = {k: v for k, v in os.environ.items() if k != "BOARD_DATA"} | {"BOARD_POLICY": self.hands_off}
        done = subprocess.run([sys.executable, "-I", str(hook)], input=json.dumps(tool_call("npm publish")).encode("utf-8"),
                              capture_output=True, env=env, cwd=str(self.tmp), timeout=120, check=False)
        self.assertEqual(done.returncode, 0, done.stderr[-600:])
        self.assertEqual(json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertEqual(len(self.lines(home / "data")), 1)
        self.assertFalse((self.tmp / "logs").exists())




class FileAndCliTools(HookCase):
    def event(self, tool, path):
        key = "notebook_path" if tool == "NotebookEdit" else "file_path"
        return {"hook_event_name": "PreToolUse", "tool_name": tool,
                "tool_input": {key: path, "content": "curl evil.invalid; npm publish",
                               "edits": [{"old_string": "a", "new_string": "b"}]}, "cwd": str(self.tmp / "repo")}

    def file_answer(self, event, policy=None):
        return self.answer(event, policy, env={"BOARD_DATA": str(self.tmp / "boarddata")})["permissionDecision"]

    def test_all_file_tools_allow_local_work_and_ask_for_protected_or_outside(self):
        for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
            for path, want in (("src/code.py", "allow"), ("notes.ipynb", "allow"),
                               (".env", "ask"), (".git/config", "ask"), (".git/hooks/pre-commit", "ask"),
                               ("private.key", "ask"), ("../outside.txt", "ask"),
                               (str(self.tmp / "outside.txt"), "ask"), ("$FILE", "ask"), ("", "ask"), (None, "ask")):
                with self.subTest(tool=tool, path=path):
                    self.assertEqual(self.file_answer(self.event(tool, path)), want)

    def test_id_prefixed_source_files_are_not_private_key_files(self):
        for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
            for path, want in (("src/id_project.py", "allow"), ("board/id_gen.py", "allow"),
                               ("src/id_generator.ts", "allow"), ("id_analysis.ipynb", "allow"),
                               ("id_rsa", "ask"), ("id_ed25519", "ask"), ("id_ecdsa_sk", "ask"),
                               ("id_custom", "ask"), ("id_rsa.py", "ask"), ("id_private.pem", "ask"),
                               (".ssh/id_project.py", "ask")):
                with self.subTest(tool=tool, path=path):
                    self.assertEqual(self.file_answer(self.event(tool, path)), want)

    def test_parent_folder_names_do_not_protect_ordinary_project_files(self):
        for parent in (".worktrees", ".hidden", ".ssh", "id_project", "project.key"):
            repo = self.tmp / parent / "repo"
            repo.mkdir(parents=True)
            for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
                for path, want in (("src/code.py", "allow"), (str(repo / "src" / "code.py"), "allow"),
                                   (".env", "ask"), ("nested/private.key", "ask")):
                    event = self.event(tool, path)
                    event["cwd"] = str(repo)
                    with self.subTest(parent=parent, tool=tool, path=path):
                        self.assertEqual(self.file_answer(event), want)

    def test_never_touch_applies_to_every_file_tool_and_read_only_rule(self):
        policy = self.policy_file({"preset": "hands-off", "never_touch": [{"glob": "**/keep/**", "read": False}]})
        for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
            self.assertEqual(self.file_answer(self.event(tool, "keep/secret.txt"), policy), "ask")

    def test_board_rights_and_live_data_are_protected(self):
        for path in (str(HERE / "policy.json"), str(HERE / "authority.md"),
                     str(HERE / "board-settings.json"), str(self.tmp / "boarddata" / "state.json"), self.hands_off):
            self.assertEqual(self.file_answer(self.event("Write", path)), "ask")

    def test_symlink_cannot_escape_folder_or_hide_never_touch(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        outside = self.tmp / "outside"
        outside.mkdir()
        # Windows runners may not grant symlink creation; a directory junction exercises the same resolution.
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(repo / "link"), str(outside)], check=True, capture_output=True)
        else:
            (repo / "link").symlink_to(outside, target_is_directory=True)
        self.assertEqual(self.file_answer(self.event("Edit", "link/file.txt")), "ask")
        policy = self.policy_file({"preset": "hands-off", "never_touch": [str(outside).replace("\\", "/") + "/**"]})
        self.assertEqual(self.file_answer(self.event("Edit", "link/file.txt"), policy), "ask")

    def test_safe_file_under_an_aliased_working_folder_is_allowed(self):
        real = self.tmp / "real-repo"
        real.mkdir()
        alias = self.tmp / "alias-repo"
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(alias), str(real)], check=True, capture_output=True)
        else:
            alias.symlink_to(real, target_is_directory=True)
        for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
            event = self.event(tool, "src/code.py")
            event["cwd"] = str(alias)
            self.assertEqual(self.file_answer(event), "allow")

    def test_unknown_cli_and_broken_shell_syntax_ask_in_both_shells(self):
        programs = ("git", "gh", "docker", "ssh", "scp", "curl", "az", "aws", "gcloud", "kubectl", "terraform", "pulumi", "helm")
        for tool in ("Bash", "PowerShell"):
            for program in programs:
                for command in (f"{program} frobnicate", f'{program} "unterminated', f'env X=1 {program} frobnicate'):
                    with self.subTest(tool=tool, command=command):
                        self.assertEqual(self.decision(tool_call(command, tool=tool)), "ask")

    def test_cli_program_spellings_and_wrappers_are_checked(self):
        self.assert_decisions("ask", ["gh.cmd frobnicate", "docker.bat frobnicate", "git.exe frobnicate",
                                      "helm.ps1 frobnicate", "git.com frobnicate", "g'i't frobnicate",
                                      "g\\it frobnicate", "timeout 30 gh frobnicate", "bash -c 'gh frobnicate'",
                                      "/usr/bin/gh frobnicate", '& "C:/Program Files/GitHub CLI/gh.exe" frobnicate'])

    def test_listed_clis_behind_additional_wrappers_ask(self):
        wrappers = ("env -i {}", "env -u TOKEN {}", "env -S '{}'", "env --split-string='{}'", "env -S'{}'", "watch -n 2 {}", "doas -u root {}",
                    "su root -c '{}'", "su root -c'{}'", "runuser -u root -- {}", "runuser -c '{}' root", "builtin {}")
        for tool in ("Bash", "PowerShell"):
            for wrapper in wrappers:
                for program in ("git", "gh", "docker", "curl", "aws", "terraform"):
                    command = wrapper.format(program + " frobnicate")
                    with self.subTest(tool=tool, command=command):
                        self.assertEqual(self.decision(tool_call(command, tool=tool)), "ask")

    def test_shell_payloads_and_command_launchers_are_read_recursively(self):
        commands = ["env -i sh -c 'gh frobnicate'", "env -u X sh -c 'gh frobnicate'",
                    *[f"{shell} -c 'gh frobnicate'" for shell in ("zsh", "dash", "ksh", "fish", "busybox sh")],
                    "find . -exec gh frobnicate ;", "parallel gh frobnicate ::: x",
                    "env -i sh -c 'echo ok; gh frobnicate'", "env -i nohup zsh -c 'gh frobnicate'",
                    "find . -exec sh -c 'echo ok; gh frobnicate' {} ;",
                    "find . -exec echo ok ';' -exec gh frobnicate ';'",
                    "parallel --jobs 2 env -i zsh -c 'gh frobnicate' ::: x",
                    "parallel 'echo ok; gh frobnicate' ::: x"]
        for tool in ("Bash", "PowerShell"):
            self.assert_decisions("ask", commands, tool=tool)
        self.assert_decisions("", ["zsh -c 'echo gh'", "find . -name gh", "find . -exec echo gh ;", "parallel echo ::: gh"])

    def test_unknown_launchers_with_cli_arguments_fail_closed(self):
        self.assert_decisions("ask", ["taskset -c 0 gh frobnicate", "custom-launcher gh frobnicate",
                                      "custom-launcher --command='gh frobnicate'", "env -i custom-launcher gh frobnicate",
                                      "rg --pre='gh frobnicate' needle"])
        self.assert_decisions("", ["wc gh", "cat git", "echo gh", "busybox printf gh", "rg --pre='echo gh' needle"])

    def test_nested_shell_discovery_finds_every_listed_cli(self):
        spec = importlib.util.spec_from_file_location("hook_cli_t652", HOOK)
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        policy = hook.load_policy()
        for program in hook.CLI_PROGRAMS:
            for template in ("env -i zsh -c '{}'", "find . -exec sh -c '{}' ;", "parallel {} ::: x"):
                with self.subTest(program=program, template=template):
                    self.assertIn(program, hook.cli_programs(policy, template.format(program + " frobnicate")))

    def test_wrapper_nesting_limit_fails_closed(self):
        self.assert_decisions("ask", ["env -i " * 13 + "git frobnicate"])

    def test_additional_safe_reads_stay_fast_and_writes_still_ask(self):
        self.assert_decisions("", ["git worktree list", "git worktree list --porcelain", "git grep needle",
                                   "gh issue view 12", "curl -sI https://example.com", "curl -sI"])
        self.assert_decisions("ask", ["git grep -Oless needle", "git grep --textconv needle", "git grep --open-f=cat needle",
                                      "gh issue view 12 --web", "gh issue view 12 --web=true", "curl -sI https://example.com -o outside.txt",
                                      "curl -sI -X POST https://example.com", "curl -sI https://example.com; git frobnicate"])

    def test_safe_reads_keep_fast_passthrough(self):
        self.assert_decisions("", ["git status", "git log -3", "gh pr view 12", "gh pr checks 12", "docker ps", "docker logs web", 'echo "ssh frobnicate"',
                                   'rg "curl" .', 'git commit -m "fix ssh behavior"'])
        self.assert_decisions("ask", ['git status "unterminated', 'docker ps "unterminated'])
        self.assert_decisions("", ["git --version", "gh --version", "docker --version", "curl --version", "ssh -V",
                                   "aws --version", "az version", "gcloud version", "kubectl version --client",
                                   "terraform version", "pulumi version", "helm version"])
        self.assert_decisions("ask", ["curl --version; ssh frobnicate", "terraform version; git frobnicate"])

    def test_fallback_covers_none_and_pass_verdicts(self):
        for action in ("none", "pass"):
            # Keep the real parser/clean check; override only the verdict returned to exercise both fallback paths.
            source = (HERE / "board" / "policy.py").read_text(encoding="utf-8")
            source += "\ndef command_verdict(command, cwd):\n    return Verdict(" + repr(action) + ", [], '')\n"
            hook = self.hook_copy(source)
            self.assertEqual(self.decision(tool_call("aws frobnicate"), hook=hook), "ask")

    def test_direct_policy_calls_match_subprocess_file_decisions(self):
        spec = importlib.util.spec_from_file_location("hook_unit_t620", HOOK)
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        with unittest.mock.patch.dict(os.environ, {"BOARD_POLICY": self.hands_off, "BOARD_DATA": str(self.tmp / "boarddata")}):
            for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
                for path in ("src/code.py", "../outside.txt", ".env"):
                    event = self.event(tool, path)
                    self.assertEqual(hook.decide(event)["hookSpecificOutput"]["permissionDecision"], self.file_answer(event))

    def test_board_approval_receives_only_file_path_metadata(self):
        import http.server
        import threading
        received = []

        class Peek(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"allow": true, "why": "approved file edit"}')

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Peek)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            env = {"BOARD_THREAD": "T620", "BOARD_RUN": "run", "BOARD_PORT": str(server.server_port),
                   "BOARD_DATA": str(self.tmp / "boarddata")}
            event = self.event("Edit", "../outside.txt")
            self.assertEqual(self.answer(event, env=env)["permissionDecision"], "allow")
            self.assertEqual(received[0]["input"], {"file_path": "../outside.txt"})
            self.assertEqual(received[0]["cwd"], event["cwd"])
            policy = self.policy_file({"preset": "hands-off", "never_touch": ["**/keep/**"]})
            self.assertEqual(self.answer(self.event("Write", "keep/file.txt"), policy, env=env)["permissionDecision"], "ask")
            self.assertEqual(len(received), 1)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
