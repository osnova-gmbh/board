"""The board's command hook (policy_hook.py), run the way Claude Code runs it: a process of its own (python -I), the tool
call as JSON on stdin, the answer as JSON on stdout.

Every command in this file is a string for the hook to sort: the hook never runs one, and neither does a test. The
policy is a file in a temp folder, named to the hook by env BOARD_POLICY: the user's own policy.json is never read.
Run:  python -I tests\\test_policy_hook.py
"""
import atexit
import concurrent.futures
import json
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
HOOK = HERE / "policy_hook.py"

HANDS_OFF = {"preset": "hands-off", "production_names": ["invoice processor"]}
MERGE = "gh pr merge 12 --merge"
OPENAI = "curl -X POST https://api.openai.com/v1/responses -d @req.json"
PRODUCTION = "az containerapp update -n invoice-processor -g rg --image x"
OTHER_MACHINE = "ssh root@203.0.113.9 'docker compose up -d'"
# stand-ins for board/policy.py beside a copy of the hook: the hook loads the module by its path
POLICY_SAYS = ("import collections\nV = collections.namedtuple('V', 'action why')\n\n\n"
               "def command_verdict(command, cwd):\n    return V({action!r}, 'a stand-in')\n"
               "\n\ndef reaching_out(command):\n    return []\n")
POLICY_FAILS = "def command_verdict(command, cwd):\n    raise RuntimeError('boom')\n"
POLICY_FAILS_AT_LENGTH = "def command_verdict(command, cwd):\n    raise RuntimeError('one\\ntwo\\r\\n three ' + 'x' * 5000)\n"
POLICY_DOES_NOT_LOAD = "def broken(:\n"
ERROR_LOG = "policy-hook-errors.log"     # in the logs folder of the board's data folder
UNREAD_LOG = "policy-hook-unread.log"    # likewise: the steps the rules gave no class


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
        shutil.copy(HERE / "gates" / "policy_hook.py", folder / "policy_hook.py")
        if policy_module is not None:
            (folder / "board").mkdir()
            (folder / "board" / "policy.py").write_text(policy_module, encoding="utf-8")
        return folder / "policy_hook.py"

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
            tool_call("npm publish", tool="Write"),                    # a command field does not make it a shell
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
        self.assert_decisions("", ["git push origin feature/x", OTHER_MACHINE])

    def test_a_let_through_step_with_other_work_beside_it(self):
        self.assertEqual(self.decision(tool_call("npm test; " + OPENAI)), "")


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
        self.assert_decisions("", ["git push", "git push -u origin HEAD"], cwd=feature)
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
            ({"preset": "hands-off"}, "ssh root@ledger-box 'docker compose up -d'", ""),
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
                 "    return V({action!r}, 'a stand-in')\n\n\ndef reaching_out(command):\n    return []\n")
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
        import policy_hook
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


class UnreadLog(HookCase):
    """A git, gh, docker, ssh, curl, cloud CLI or infrastructure-tool step of a command the rules gave no class is one
    line in the board's logs folder, so the board can see what it is not reading: the program and its subcommand, never
    the arguments. A step that reaches another machine or an account is asked about (its line ends with " ask")."""
    LOCAL = ("git status", "git commit -m 'the deploy key is s3cr3t'", "docker ps", "terraform plan", "curl -s http://127.0.0.1:8123/x")
    REACHES = ("gh pr create --title x", "curl -s https://example.com/docs.html", "git fetch origin", "helm upgrade x y",
               "kubectl rollout restart deploy/x", "aws s3 sync . s3://b")

    def lines(self) -> list[str]:
        log = self.tmp / "logs" / UNREAD_LOG
        return log.read_text(encoding="utf-8").splitlines() if log.is_file() else []

    def test_each_step_it_does_not_read_is_a_line(self):
        (self.tmp / "logs").mkdir()
        # one after the other: five hook processes appending to one log at once may lose a line to a sharing error on
        # Windows (the hook says nothing of it, a log is best effort), and this test is about what each step writes
        self.assertEqual([self.decision(tool_call(c)) for c in self.LOCAL], [""] * len(self.LOCAL))
        got = sorted(line.split(" ", 1)[1] for line in self.lines())
        self.assertEqual(got, sorted(["git status", "git commit", "docker ps", "terraform plan", "curl"]))
        for line in self.lines():
            self.assertRegex(line, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ")

    def test_a_step_that_reaches_out_is_asked_and_logged_as_asked(self):
        (self.tmp / "logs").mkdir()
        said = [self.decision(tool_call(c)) for c in self.REACHES]
        self.assertEqual(said, ["ask"] * len(self.REACHES))
        self.assertEqual(sorted(line.split(" ", 1)[1] for line in self.lines()),
                         ["curl ask", "gh pr ask", "git fetch ask"])      # the others have a class: the rules ask for them

    def test_never_the_arguments(self):
        (self.tmp / "logs").mkdir()
        self.decision(tool_call("curl -H 'Authorization: Bearer s3cr3t' https://example.com/x && git commit -m s3cr3t"))
        written = (self.tmp / "logs" / UNREAD_LOG).read_text(encoding="utf-8")
        self.assertEqual(sorted(line.split(" ", 1)[1] for line in written.splitlines()), ["curl ask", "git commit"])
        for part in ("s3cr3t", "Bearer", "example.com"):
            self.assertNotIn(part, written)

    def test_what_the_rules_read_and_other_programs_leave_no_line(self):
        (self.tmp / "logs").mkdir()
        said = self.decisions([tool_call(c) for c in ["ls", "npm test", MERGE, OPENAI, "git push origin main"]])
        self.assertEqual(said, ["", "", "ask", "allow", "ask"])
        self.assertEqual(self.lines(), [])

    def test_the_reading_ones_stay_silent(self):
        self.assert_decisions("", ["gh pr view 12", "gh run list", "docker logs web", "az webapp show -n x -g y",
                                   "git log --oneline", "git diff", "curl http://localhost:8080/health"])

    def test_without_the_logs_folder_nothing_is_written(self):
        self.assertEqual(self.decision(tool_call("git status")), "")
        self.assertEqual(self.decision(tool_call("git fetch origin")), "ask")
        self.assertEqual([str(p) for p in self.tmp.rglob(UNREAD_LOG)], [])

    def test_a_log_that_cant_be_written_is_no_reason_to_be_in_the_way(self):
        (self.tmp / "logs" / UNREAD_LOG).mkdir(parents=True)        # a folder stands where the log would be
        self.assertEqual(self.decision(tool_call("git status")), "")
        self.assertEqual(self.decision(tool_call("git fetch origin")), "ask")


class FileTools(HookCase):
    """Write, Edit, MultiEdit and NotebookEdit go through the hook too: a path on the never-touch list and the board's
    rights files are a question for the board; any other file is the agent's own business."""
    def file_call(self, tool: str, path: str, key: str = "file_path") -> dict[str, Any]:
        return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {key: path}, "cwd": str(self.tmp)}

    def never(self) -> str:
        return self.policy_file({**HANDS_OFF, "never_touch": ["/secret-area/**"]})

    def test_a_never_touch_path_is_asked_for_every_file_tool(self):
        pol = self.never()
        for tool, key in (("Write", "file_path"), ("Edit", "file_path"), ("MultiEdit", "file_path"), ("NotebookEdit", "notebook_path")):
            with self.subTest(tool=tool):
                out = self.answer(self.file_call(tool, "/secret-area/a.txt", key), policy=pol)
                self.assertEqual(out["permissionDecision"], "ask")
                self.assertIn("never-touch", out["permissionDecisionReason"])

    def test_a_rights_file_is_asked(self):
        for name in ("policy.json", "authority.md", "board-settings.json"):
            with self.subTest(name=name):
                self.assertEqual(self.decision(self.file_call("Write", str(self.tmp / name))), "ask")

    def test_other_files_and_tools_are_nobodys_business(self):
        pol = self.never()
        for event in (self.file_call("Write", str(self.tmp / "notes.txt")), self.file_call("Edit", "/elsewhere/policy.example.json"),
                      self.file_call("Read", "/secret-area/a.txt"), self.file_call("Write", "")):
            with self.subTest(event=event):
                self.assertEqual(self.decision(event, policy=pol), "")

    def test_a_check_that_fails_asks(self):
        out = self.answer(self.file_call("Write", str(self.tmp / "a.txt")), hook=self.hook_copy(POLICY_FAILS))
        self.assertEqual(out["permissionDecision"], "ask")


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
        self.assertRegex(lines[0], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ RuntimeError: boom at policy\.py:2$")
        self.assertEqual([p.name for p in (self.tmp / "logs").iterdir()], [ERROR_LOG], "and nothing else is written")

    def test_the_hook_does_not_write_the_command(self):
        (self.tmp / "logs").mkdir()
        self.assertEqual(self.decision(tool_call(self.WITH_A_KEY), hook=self.hook_copy(POLICY_FAILS)), "ask")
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
        for line, error in zip(lines, ["RuntimeError: boom", "SyntaxError: ", "FileNotFoundError: ", "JSONDecodeError: ",
                                       "AttributeError: "], strict=True):
            with self.subTest(error=error):
                self.assertIn(" " + error, line)

    def test_a_long_error_of_several_lines_is_one_short_line(self):
        (self.tmp / "logs").mkdir()
        self.assertEqual(self.decision(tool_call("npm publish"), hook=self.hook_copy(POLICY_FAILS_AT_LENGTH)), "ask")
        written = (self.tmp / "logs" / ERROR_LOG).read_bytes()
        self.assertEqual((written.count(b"\n"), written.count(b"\r"), written[-1:]), (1, 0, b"\n"), written[:200])
        self.assertIn(b" RuntimeError: one two three xxx", written)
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
                                         tool_call("   ")]), ["", "allow", "ask", "", ""])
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

    def test_without_board_data_the_log_is_in_data_beside_the_hook(self):
        # Only ever with a copy of the hook: data/ beside the real one is the board's own.
        hook = self.hook_copy(POLICY_FAILS)
        (hook.parent / "data" / "logs").mkdir(parents=True)
        env = {k: v for k, v in os.environ.items() if k != "BOARD_DATA"} | {"BOARD_POLICY": self.hands_off}
        done = subprocess.run([sys.executable, "-I", str(hook)], input=json.dumps(tool_call("npm publish")).encode("utf-8"),
                              capture_output=True, env=env, cwd=str(self.tmp), timeout=120, check=False)
        self.assertEqual(done.returncode, 0, done.stderr[-600:])
        self.assertEqual(json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertEqual(len(self.lines(hook.parent / "data")), 1)
        self.assertFalse((self.tmp / "logs").exists())


if __name__ == "__main__":
    unittest.main()
