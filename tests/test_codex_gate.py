"""Codex as an agent of the board: every Codex run has the board's command check. Codex's own hook
(hooks.PreToolUse, given with -c for the run) starts pi_gate.py with --codex before every shell command and patch; the
board's runner stops a run in which the check does not run. No model is called.
Run:  python -I tests\\test_codex_gate.py
"""
import json
import importlib.util
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from types import SimpleNamespace
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-codex-gate-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
TEST_SHELL = str(TMP / "trusted" / "Microsoft" / "WindowsApps" / "pwsh.exe")
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import agents, config, runs, scratch, store
assert config.DATA == TMP, "tests must never touch the real data folder"


def event(tool, tool_input, cwd=None):
    """What Codex gives a PreToolUse hook (the fields the check reads)."""
    return {"session_id": "s1", "turn_id": "u1", "cwd": cwd or str(TMP), "hook_event_name": "PreToolUse",
            "tool_name": tool, "tool_use_id": "c1", "tool_input": tool_input}


def hook_command(gate):
    """The command Codex starts for every tool call, read back out of the -c option the board gave."""
    option = next(a for a in gate["args"] if a.startswith("hooks.PreToolUse="))
    parsed = tomllib.loads(option)
    entry = parsed["hooks"]["PreToolUse"][0]["hooks"][0]
    assert entry["type"] == "command"
    return entry["command"], entry["timeout"]


def start_hook(cmd, call, env):
    """The hook the way Codex starts it: its command, in PowerShell on Windows, the event on stdin."""
    argv = ["powershell", "-NoProfile", "-Command", cmd] if os.name == "nt" else ["sh", "-c", cmd]
    return subprocess.run(argv, input=json.dumps(call), capture_output=True, text=True, timeout=120, env=env)


class TheGateOfARun(unittest.TestCase):
    def setUp(self):
        self.gate = agents.codex_gate("T1", "r1")

    def test_the_options_turn_the_hook_on_for_this_run_only(self) -> None:
        args = self.gate["args"]
        self.assertIn("features.hooks=true", args)                  # the user's own config may switch hooks off
        self.assertIn("--dangerously-bypass-hook-trust", args)
        cmd, timeout = hook_command(self.gate)
        self.assertIn(str(agents.runtime()[0] / "board/gates/pi_gate.py"), cmd)
        self.assertIn(agents.runtime_sha("board/gates/pi_gate.py"), cmd)
        self.assertTrue(cmd.rstrip().endswith("--codex"))
        self.assertGreater(timeout, 3600)                             # a card may wait: the hook is not the limit
        self.assertEqual(sorted(json.loads(self.gate["env"]["BOARD_PI_GATE"])["rules"]["sha"]),
                         ["board/gates/perm_mcp.py", "board/gates/policy_hook.py", "board/ghcalls.py"])

    def test_the_run_is_marked_as_one_that_has_the_check(self):
        folder = pathlib.Path(self.gate["alive"]).parent
        self.assertEqual(folder, TMP / "runs" / "T1-r1")
        self.assertTrue((folder / agents.CODEX_EXPECTED).is_file())      # the board watches such a run (runs.gate_file_of)
        self.assertEqual(pathlib.Path(self.gate["alive"]).name, agents.CODEX_ALIVE)

    def test_every_codex_exec_has_it_read_only_ones_too(self):
        for kw in ({}, {"mode": "plan"}, {"codex_sid": "abc"}, {"kind": "probe"}):
            t = {"id": "T1", "cwd": str(TMP), "engine": "codex", "effort": "high", **kw}
            with self.subTest(kw=kw):
                args = agents.codex_exec_args(t, "m", "do it", self.gate["args"])
                self.assertEqual(args[-1], "do it")
                self.assertEqual([a for a in args if a.startswith("hooks.PreToolUse=")], [a for a in self.gate["args"] if a.startswith("hooks.PreToolUse=")])
                self.assertLess(args.index("--dangerously-bypass-hook-trust"), args.index("--skip-git-repo-check") + 10)
        self.assertNotIn("--dangerously-bypass-hook-trust", agents.codex_exec_args({"cwd": str(TMP)}, "m", "x"))   # no gate given: none

    def test_the_hook_says_nothing_to_a_command_nobody_decides_and_marks_the_run_alive(self):
        folder = TMP / "runs" / "T1-r1"
        folder.mkdir(parents=True, exist_ok=True)
        cmd, _ = hook_command(self.gate)
        out = start_hook(cmd, event("Bash", {"command": "git status"}), dict(os.environ, **self.gate["env"]))
        self.assertEqual((out.returncode, out.stdout.strip()), (0, ""), out.stderr[-400:])
        self.assertTrue(pathlib.Path(self.gate["alive"]).is_file())

    def test_subagent_tools_pass_the_hook_without_approving_worker_actions(self):
        cmd, _ = hook_command(self.gate)
        env = dict(os.environ, **self.gate["env"])
        args_by_tool = {
            "spawn_agent": {"message": "Inspect local files.\nReturn a summary.", "agent_type": "explorer",
                            "fork_context": False},
            "send_input": {"id": "worker", "message": "Include line numbers."},
            "wait_agent": {"ids": ["worker"]},
            "close_agent": {"id": "worker"},
        }
        for prefix in ("", "collaboration.", "collaboration"):
            for name, args in args_by_tool.items():
                tool = prefix + name
                with self.subTest(tool=tool):
                    result = start_hook(cmd, event(tool, args), env)
                    self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)

        patch = f"*** Begin Patch\n*** Delete File: {config.STATE_FILE}\n*** End Patch"
        result = start_hook(cmd, {**event("apply_patch", {"command": patch}), "agent_id": "worker"}, env)
        self.assertEqual(result.returncode, 0, result.stderr)
        decision = json.loads(result.stdout)["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertIn("live data", decision["permissionDecisionReason"])

    def test_a_changed_copy_of_the_check_is_a_deny(self):
        cmd, _ = hook_command(self.gate)
        out = start_hook(cmd.replace(agents.runtime_sha("board/gates/pi_gate.py"), "0" * 64), event("Bash", {"command": "git status"}),
                         dict(os.environ, **self.gate["env"]))
        said = json.loads(out.stdout)["hookSpecificOutput"]
        self.assertEqual((said["hookEventName"], said["permissionDecision"]), ("PreToolUse", "deny"))
        self.assertIn("NEEDS YOU", said["permissionDecisionReason"])

    def test_a_check_that_fails_is_a_deny_not_silence(self):
        cmd, _ = hook_command(self.gate)
        for env, what in (({"BOARD_PI_GATE": "{not json"}, "broken rules"), ({"BOARD_PI_GATE": ""}, "no rules")):
            with self.subTest(what=what):
                out = start_hook(cmd, event("Bash", {"command": "git status"}), dict(os.environ, **env))
                said = json.loads(out.stdout)["hookSpecificOutput"]
                self.assertEqual(said["permissionDecision"], "deny")
                self.assertIn("check of this step failed", said["permissionDecisionReason"])
        out = start_hook(cmd, b"{not json".decode(), dict(os.environ, **self.gate["env"]))
        self.assertEqual(json.loads(out.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")


class ManagedWorkspaceWrites(unittest.TestCase):
    def setUp(self):
        self.clone = TMP / "clones" / "123456abcdef" / "app"
        self.sibling_clone = TMP / "clones" / "abcdef123456" / "app"
        self.clone.mkdir(parents=True, exist_ok=True)
        self.sibling_clone.mkdir(parents=True, exist_ok=True)
        self.scratch = pathlib.Path(scratch.make("T92"))
        self.sibling_scratch = pathlib.Path(scratch.make("T93"))
        threads = {"T94": {"cwd": str(self.clone)}}
        for tid, cwd, kind in (("T90", self.clone, "clone"), ("T91", self.sibling_clone, "clone"),
                               ("T92", self.scratch, "scratch"), ("T93", self.sibling_scratch, "scratch")):
            record = {"kind": kind, "path": str(cwd.parent if kind == "clone" else cwd)}
            threads[tid] = {"cwd": str(cwd), "scratch": record}
        store.board_store().write_state({"threads": threads, "messages": [], "permissions": []})

    def patch(self, tid, cwd, *targets):
        env = agents.pi_gate(tid, "workspace")
        argv = json.loads(env["BOARD_PI_GATE"])["argv"]
        changes = "".join(f"*** Add File: {target}\n+work\n" for target in targets)
        patch = "*** Begin Patch\n" + changes + "*** End Patch"
        call = event("apply_patch", {"command": patch}, str(cwd))
        result = subprocess.run([*argv, "--codex"], input=json.dumps(call), capture_output=True, text=True, timeout=30,
                                env=dict(os.environ, **env))
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def assert_blocked(self, tid, cwd, *targets):
        decision = json.loads(self.patch(tid, cwd, *targets))["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertRegex(decision["permissionDecisionReason"], "live data|git hook")

    def test_thread_can_write_inside_its_registered_clone_or_scratch(self):
        for tid, root in (("T90", self.clone), ("T92", self.scratch)):
            with self.subTest(kind=root.parent.name):
                nested = root / "nested"
                nested.mkdir()
                self.assertEqual(self.patch(tid, nested, "notes.txt", root / "readme.txt"), "")

    def test_unowned_paths_traversal_and_protected_board_files_are_denied(self):
        for tid, root, sibling in (("T90", self.clone, self.sibling_clone), ("T92", self.scratch, self.sibling_scratch)):
            for path in ("notes/../readme.txt", "../../../outside.txt", sibling / "notes.txt", TMP / "board.db",
                         TMP / "runtime" / "hook.py", TMP / "runs" / "run.json", ".git", ".git/config", ".git/hooks/pre-push"):
                with self.subTest(tid=tid, path=path):
                    self.assert_blocked(tid, root, "valid.txt", path)
            self.assert_blocked(tid, sibling, "notes.txt")
        self.assert_blocked("T94", self.clone, "notes.txt")

    def test_links_cannot_leave_the_workspace_even_if_the_final_path_returns(self):
        outside = self.enterContext(tempfile.TemporaryDirectory(dir=TMP.parent))
        for tid, root, sibling in (("T90", self.clone, self.sibling_clone), ("T92", self.scratch, self.sibling_scratch)):
            inside = root / "local"
            inside.mkdir()
            cwd_alias = pathlib.Path(outside) / tid
            try:
                (root / "inside-link").symlink_to(inside, target_is_directory=True)
                (root / "outside-link").symlink_to(sibling, target_is_directory=True)
                (root / "external-link").symlink_to(outside, target_is_directory=True)
                (sibling / "return-link").symlink_to(root, target_is_directory=True)
                cwd_alias.symlink_to(root, target_is_directory=True)
            except OSError as exc:
                if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                    self.skipTest("creating symlinks requires Windows Developer Mode or privileges")
                raise
            with self.subTest(tid=tid):
                self.assertEqual(self.patch(tid, root, "inside-link/notes.txt"), "")
                self.assert_blocked(tid, root, "outside-link/notes.txt")
                self.assert_blocked(tid, root, "external-link/notes.txt")
                self.assert_blocked(tid, root, "outside-link/return-link/notes.txt")
                self.assert_blocked(tid, cwd_alias, "../../../../../outside.txt")


class WhatTheCheckDecides(unittest.TestCase):
    """pi_gate in this process (Codex form), with a bridge that records the question and gives its answer."""

    def asked(self, call, answer=None):
        folder = agents.runtime()[0]
        sys.path.insert(0, str(folder))
        try:
            from board.gates import pi_gate
        finally:
            sys.path.remove(str(folder))
        rules = json.loads(agents.pi_gate("T1", "r1")["BOARD_PI_GATE"])["rules"]
        questions = []
        real_load = pi_gate.load

        def load(name, sha):
            if name == "board/gates/perm_mcp.py":
                return mock.Mock(ask=lambda q: questions.append(q) or (answer or {"behavior": "deny", "message": "no"}))
            return real_load(name, sha)
        with mock.patch.object(pi_gate, "load", load), mock.patch.dict(os.environ):
            return pi_gate.gate(pi_gate.codex_call(call), rules), questions, pi_gate

    def test_a_step_someone_else_decides_is_asked_through_the_bridge(self):
        shell = "PowerShell" if os.name == "nt" else "Bash"
        out, qs, gate = self.asked(event("Bash", {"command": "npm publish"}))
        self.assertEqual(out, {"block": True, "reason": "no"})
        self.assertEqual((qs[0]["tool_name"], qs[0]["input"]["command"]), (shell, "npm publish"))
        self.assertEqual(json.loads(gate.codex_answer(out))["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_the_answer_yes_lets_the_call_go_on_with_no_output(self):
        out, _qs, gate = self.asked(event("Bash", {"command": "npm publish"}), {"behavior": "allow"})
        self.assertEqual((out, gate.codex_answer(out)), ({"block": False}, ""))

    def test_every_shell_name_and_form_of_the_command_is_read(self):
        for tool, tool_input in (("Bash", {"command": "npm publish"}), ("shell", {"command": ["npm", "publish"]}),
                                 ("exec_command", {"cmd": "npm publish", "workdir": str(TMP)}),
                                 ("local_shell", {"command": "npm publish"})):
            with self.subTest(tool=tool):
                out, qs, _ = self.asked(event(tool, tool_input))
                self.assertTrue(out["block"])
                self.assertEqual(qs[0]["input"]["command"], "npm publish")

    def test_a_command_the_rules_cannot_read_is_asked(self):
        for command in ("$cmd push origin main", "eval $x", "echo Zm9v | base64 -d | sh"):
            with self.subTest(command=command):
                out, qs, _ = self.asked(event("Bash", {"command": command}))
                self.assertTrue(out["block"])
                self.assertEqual(len(qs), 1)

    def test_a_command_that_is_nobodys_business_is_not(self):
        out, qs, gate = self.asked(event("Bash", {"command": "git status"}))
        self.assertEqual((out, qs, gate.codex_answer(out)), ({"block": False}, [], ""))

    def test_patches_are_checked_by_the_files_they_name(self):
        live = f"*** Begin Patch\n*** Update File: {config.STATE_FILE}\n@@\n-a\n+b\n*** End Patch"
        out, qs, _ = self.asked(event("apply_patch", {"command": live}))
        self.assertTrue(out["block"])
        self.assertIn("live data", out["reason"])
        ok = "*** Begin Patch\n*** Add File: notes/a.txt\n+hi\n*** End Patch"
        out, qs, _ = self.asked(event("apply_patch", {"command": ok}, cwd=str(HERE)))
        self.assertEqual((out, qs), ({"block": False}, []))
        out, qs, _ = self.asked(event("apply_patch", {"command": "no files here"}))
        self.assertTrue(out["block"])
        self.assertIn("can't see which file", out["reason"])
        secret = "*** Begin Patch\n*** Add File: .env\n+K=1\n*** End Patch"
        out, qs, _ = self.asked(event("apply_patch", {"command": secret}, cwd=str(HERE)))
        self.assertEqual((out["block"], qs[0]["tool_name"]), (True, "Write"))

    def test_harmless_tools_pass_and_any_other_tool_is_a_question(self):
        for tool in ("update_plan", "view_image"):
            with self.subTest(tool=tool):
                out, qs, _ = self.asked(event(tool, {"x": 1}))
                self.assertEqual((out, qs), ({"block": False}, []))
        out, qs, _ = self.asked(event("mcp__fs__read", {"x": 1}))
        self.assertEqual((out["block"], qs[0]["tool_name"]), (True, "Codex tool mcp__fs__read"))
        out, qs, _ = self.asked(event("a_new_tool", {"x": 1}))
        self.assertEqual((out["block"], qs[0]["tool_name"]), (True, "Codex tool a_new_tool"))
        out, qs, _ = self.asked(event("Bash", {"command": 5}))                  # no command to read: denied, not passed
        self.assertTrue(out["block"])

    def test_unknown_collaboration_tools_still_require_a_decision(self):
        args = {"message": "Inspect a file", "nested": {"scope": ["read-only"]}}
        for tool in ("collaboration.new_tool", "mcp__other__spawn_agent"):
            with self.subTest(tool=tool):
                out, qs, _ = self.asked(event(tool, args))
                self.assertEqual(out, {"block": True, "reason": "no"})
                self.assertEqual(qs, [{"tool_name": f"Codex tool {tool}", "input": args, "cwd": str(TMP)}])


FAKE_SERVER = r'''
import json, os, pathlib, sys, time
out = pathlib.Path(os.environ["FAKE_OUT"])
out.write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
def send(o):
    sys.stdout.write(json.dumps(o) + "\n"); sys.stdout.flush()
for line in sys.stdin:
    m = json.loads(line)
    meth, rid = m.get("method"), m.get("id")
    if meth == "initialize":
        send({"id": rid, "result": {}})
    elif meth == "account/rateLimits/read":
        send({"id": rid, "result": {"rateLimits": {"primary": {"usedPercent": 81, "resetsAt": 2000000000}}}})
        send({"method": "account/rateLimits/updated", "params": {"rateLimits": {"primary": {"usedPercent": 92}}}})
    elif meth == "hooks/list":
        send({"id": rid, "result": {"data": [{"cwd": "x", "hooks": [
            {"key": "C:" + chr(92) + "<session-flags>" + chr(92) + "config.toml:pre_tool_use:0:0", "eventName": "preToolUse", "source": "sessionFlags",
             "currentHash": "sha256:abc", "trustStatus": "untrusted"},
            {"key": "C:/u/hooks.json:pre_tool_use:0:0", "eventName": "preToolUse", "source": "user",
             "currentHash": "sha256:other", "trustStatus": "untrusted"}]}]}})
    elif meth == "thread/start":
        send({"id": rid, "result": {"thread": {"id": "t1"}}})
    elif meth == "turn/start":
        send({"id": rid, "result": {"turn": {"id": "u1"}}})
        send({"method": "turn/started", "params": {"turn": {"id": "u1"}}})
        send({"method": "item/started", "params": {"item": {"type": "commandExecution", "id": "i1", "command": "ls"}}})
        if os.environ.get("FAKE_COMPACT"):
            send({"method": "thread/compacted", "params": {"threadId": "t1", "turnId": "u1"}})
        if os.environ.get("FAKE_TOUCH"):
            time.sleep(0.5)
            pathlib.Path(os.environ["FAKE_TOUCH"]).write_text("1")
            time.sleep(0.5)
            send({"method": "item/completed", "params": {"item": {"type": "commandExecution", "id": "i1", "command": "ls"}}})
            send({"method": "turn/completed", "params": {"turn": {"id": "u1", "status": "completed"}}})
    elif meth == "turn/interrupt":
        send({"id": rid, "result": {}})
        send({"method": "turn/completed", "params": {"turn": {"id": "u1", "status": "interrupted"}}})
'''


class TheRunnerWatchesTheCheck(unittest.TestCase):
    """codex_runner.py against a stand-in app-server: a program named app-server in the run's folder, started by
    python in place of codex (the runner starts `<codex> app-server ...`)."""

    def run_runner(self, touch: bool, gate=None, server=FAKE_SERVER, extra_env=None):
        folder = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        (folder / "app-server").write_text(server, encoding="utf-8")
        alive = folder / "alive"
        cfg = {"codex": sys.executable, "cwd": str(folder), "sid": "", "model": "", "effort": "high", "tier": "ultrafast",
               "dirs": [], "text": "go", "steer_dir": str(folder / "steer"), "stop_file": str(folder / "stop"),
               "gate": gate or ["-c", "features.hooks=true"], "alive": str(alive), "alive_wait": 2}
        (folder / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        env = dict(os.environ, FAKE_OUT=str(folder / "argv.json"), **({"FAKE_TOUCH": str(alive)} if touch else {}),
                   **(extra_env or {}))
        done = subprocess.run([sys.executable, "-I", str(HERE / "board" / "runners" / "codex_runner.py"), str(folder / "run.json")], env=env,
                              capture_output=True, text=True, timeout=60, cwd=str(folder))
        lines = [json.loads(x) for x in done.stdout.splitlines() if x.startswith("{")]
        return lines, json.loads((folder / "argv.json").read_text(encoding="utf-8")), done

    @unittest.skipUnless(os.name == "posix", "uses POSIX file locks")
    def test_child_lock_is_released_on_completion_and_stop(self):
        import fcntl
        for touch in (True, False):
            with self.subTest(normal_exit=touch), tempfile.TemporaryDirectory() as d:
                lock = pathlib.Path(d) / "helper"
                helper = ("import fcntl,time; f=open(" + repr(str(lock)) + ", 'w'); "
                          "fcntl.flock(f, fcntl.LOCK_EX); print('ready',flush=True); time.sleep(30)")
                server = ("import subprocess,sys\n"
                          f"child=subprocess.Popen([sys.executable,'-c',{helper!r}],stdout=subprocess.PIPE)\n"
                          "assert child.stdout.readline().strip()==b'ready'\n" + FAKE_SERVER)
                lines, _, result = self.run_runner(touch, server=server)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(lines[-1]["type"], "board.finished")
                with lock.open() as f:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_quota_snapshot_and_update_reach_the_board(self):
        lines, _, done = self.run_runner(touch=True)
        self.assertEqual(done.returncode, 0)
        self.assertIn({"type": "board.quota", "result": {"rateLimits": {"primary": {"usedPercent": 81, "resetsAt": 2000000000}}}}, lines)
        self.assertIn({"type": "board.quota", "method": "account/rateLimits/updated", "params": {"rateLimits": {"primary": {"usedPercent": 92}}}}, lines)

    def test_the_gate_options_reach_the_app_server(self):
        _, argv, _ = self.run_runner(touch=True)
        self.assertEqual(argv[:2], ["-c", "features.hooks=true"])

    def test_the_hook_of_the_run_is_marked_trusted_for_this_run_only(self):
        """app-server ignores --dangerously-bypass-hook-trust: it lists the board's hook as untrusted and never runs it.
        The runner reads the hash from a first app-server and starts the real one with hooks.state for that hook alone."""
        gate = ["-c", "features.hooks=true", "-c", 'hooks.PreToolUse=[{hooks=[{type="command",command="x"}]}]']
        _, argv, _ = self.run_runner(touch=True, gate=gate)
        state = [argv[i + 1] for i, a in enumerate(argv) if a == "-c" and argv[i + 1].startswith("hooks.state=")]
        self.assertEqual(len(state), 1, argv)
        self.assertIn('trusted_hash="sha256:abc"', state[0])
        self.assertNotIn("sha256:other", state[0])           # a hook of the user's own stays as it is
        import tomllib
        key = next(iter(tomllib.loads(state[0])["hooks"]["state"]))
        self.assertEqual(key, "C:" + chr(92) + "<session-flags>" + chr(92) + "config.toml:pre_tool_use:0:0")

    def test_the_trust_option_stands_before_the_subcommand_codex_itself_takes_it(self):
        folder = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        gate = agents.codex_gate("T1", "r1")["args"]
        cfg = {"codex": "codex", "cwd": str(folder), "effort": "high", "tier": "ultrafast", "text": "go", "gate": gate,
               "steer_dir": str(folder / "steer"), "stop_file": str(folder / "stop"), "args_file": str(folder / "args.json")}
        (folder / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        subprocess.run([sys.executable, "-I", str(HERE / "board" / "runners" / "codex_runner.py"), str(folder / "run.json")], check=True, timeout=60)
        args = json.loads((folder / "args.json").read_text(encoding="utf-8"))
        self.assertEqual(args[:3], ["codex", "--dangerously-bypass-hook-trust", "app-server"])
        self.assertEqual(args.count("--dangerously-bypass-hook-trust"), 1)
        self.assertIn("features.hooks=true", args)
        self.assertTrue(any(a.startswith("hooks.PreToolUse=") for a in args))

    def test_a_compaction_codex_makes_on_its_own_reaches_the_board(self):
        """Codex squeezes a long conversation by itself mid-turn: the board hears it as an event its run reader knows,
        so ORCH's next message carries the whole board view again, not only what changed since a view it lost."""
        lines, _, done = self.run_runner(touch=True, extra_env={"FAKE_COMPACT": "1"})
        compacted = [x for x in lines if x["type"] in runs.COMPACTED_EVENTS]
        self.assertEqual(len(compacted), 1, done.stdout[-800:])
        self.assertEqual(lines[-2]["status"], "completed")
        plain, _, _ = self.run_runner(touch=True)
        self.assertFalse([x for x in plain if x["type"] in runs.COMPACTED_EVENTS])

    def test_a_run_whose_check_shows_signs_of_life_goes_on(self):
        lines, _, done = self.run_runner(touch=True)
        self.assertEqual(lines[-2]["type"], "turn.completed", done.stdout[-500:])
        self.assertEqual(lines[-2]["status"], "completed")

    def test_a_command_with_no_check_stops_the_run(self):
        t0 = time.time()
        lines, _, done = self.run_runner(touch=False)
        types = [x["type"] for x in lines]
        self.assertIn("turn.failed", types, done.stdout[-500:])
        self.assertNotIn("turn.completed", types)
        failed = next(x for x in lines if x["type"] == "turn.failed")
        self.assertIn("command check did not run", failed["error"])
        self.assertLess(time.time() - t0, 40)


APPROVAL_SERVER = r'''
import json, os, pathlib, sys, time
folder = pathlib.Path(os.environ["FAKE_FOLDER"])
def send(o):
    sys.stdout.write(json.dumps(o) + "\n"); sys.stdout.flush()
for line in sys.stdin:
    m = json.loads(line)
    meth, rid = m.get("method"), m.get("id")
    if meth == "initialize":
        send({"id": rid, "result": {}})
    elif meth == "hooks/list":
        send({"id": rid, "result": {"data": []}})
    elif meth == "thread/start":
        (folder / "thread-start.json").write_text(json.dumps(m["params"]), encoding="utf-8")
        send({"id": rid, "result": {"thread": {"id": "t1"}}})
    elif meth == "turn/start":
        send({"id": rid, "result": {"turn": {"id": "u1"}}})
        send({"method": "turn/started", "params": {"turn": {"id": "u1"}}})
        for n, command in enumerate(json.loads(os.environ["FAKE_COMMANDS"])):
            params = command if isinstance(command, dict) else {"command": command, "cwd": "x"}
            send({"id": 900 + n, "method": "item/commandExecution/requestApproval", "params": params})
        send({"id": 950, "method": "item/fileChange/requestApproval", "params": {}})
    elif "result" in m or "error" in m:
        (folder / f"answer-{rid}.json").write_text(json.dumps(m), encoding="utf-8")
        if rid == 950:
            send({"method": "turn/completed", "params": {"turn": {"id": "u1", "status": "completed"}}})
'''


class TheBoardAnswersTheSandbox(unittest.TestCase):
    """What Codex asks its client when the sandbox is not enough (a write outside the folder, the network): the board's
    command check answers. Yes for a command it let through (pi_gate.py records it), no for any other, never a reviewer
    model's or the sandbox's own say."""

    def run_runner(self, commands, approved=()):
        folder = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        (folder / "app-server").write_text(APPROVAL_SERVER, encoding="utf-8")
        alive = folder / "alive"
        alive.write_text("1")
        if approved:
            (folder / "codex-gate-approved.jsonl").write_text(
                "\n".join(json.dumps({"at": time.time() - entry[1], "command": entry[0],
                                      **({"cwd": entry[2] if len(entry) > 2 else "x"} if len(entry) < 3 or entry[2] is not None else {})}) for entry in approved) + "\n", encoding="utf-8")
        cfg = {"codex": sys.executable, "cwd": str(folder), "sid": "", "model": "", "effort": "high", "tier": "ultrafast",
               "dirs": [], "text": "go", "steer_dir": str(folder / "steer"), "stop_file": str(folder / "stop"),
               "gate": ["-c", "features.hooks=true"], "alive": str(alive), "alive_wait": 2}
        (folder / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        env = dict(os.environ, FAKE_FOLDER=str(folder), FAKE_COMMANDS=json.dumps(list(commands)), LOCALAPPDATA=str(TMP / "trusted"))
        done = subprocess.run([sys.executable, "-I", str(HERE / "board" / "runners" / "codex_runner.py"), str(folder / "run.json")], env=env,
                              capture_output=True, text=True, timeout=60, cwd=str(folder))
        answers = {n: json.loads((folder / f"answer-{900 + n}.json").read_text(encoding="utf-8"))["result"]["decision"]
                   for n in range(len(commands))}
        return answers, folder, done

    def test_no_reviewer_model_decides_and_the_sandbox_is_the_boards_pick(self):
        _, folder, _ = self.run_runner(["git push origin main"])
        params = json.loads((folder / "thread-start.json").read_text(encoding="utf-8"))
        self.assertEqual(params["approvalsReviewer"], "user")
        self.assertEqual(params["sandbox"], "workspace-write")

    def test_a_command_the_check_let_through_is_accepted_once(self):
        answers, _, _ = self.run_runner(["git push origin main", "git push origin main"], approved=[("git push origin main", 5)])
        self.assertEqual(answers, {0: "accept", 1: "decline"})       # one approval answers one request

    def test_a_command_the_check_did_not_approve_is_declined(self):
        answers, _, done = self.run_runner(["rm -rf /", "git push origin main"], approved=[("git status", 5)])
        self.assertEqual(answers, {0: "decline", 1: "decline"})
        self.assertIn("had not approved the command", done.stdout)

    def test_the_command_may_come_wrapped_in_a_shell(self):
        wrapped = f'"{TEST_SHELL}" -Command "git push origin main"'
        answers, _, _ = self.run_runner([wrapped], approved=[("git push origin main", 5)])
        self.assertEqual(answers, {0: "accept"})

    def test_an_old_approval_does_not_stand_for_a_later_request(self):
        answers, _, _ = self.run_runner(["git push origin main"], approved=[("git push origin main", 3600)])
        self.assertEqual(answers, {0: "decline"})

    def test_nested_quotes_in_the_app_servers_display_match_the_complete_script(self):
        # T413: the gate approved these script forms, but the client compared raw display text and declined.
        scripts = ['gh run list --jq \'.[] | select(.conclusion=="failure")\'',
                   'docker exec fixture psql -Atc "SELECT id FROM items WHERE state <> \'held\'"']
        def display(script):
            return '"' + TEST_SHELL.replace('\\', '\\\\') + '" -Command "' + script.replace('\\', '\\\\').replace('"', '\\"') + '"'
        answers, _, _ = self.run_runner([display(c) for c in scripts], approved=[(c, 5) for c in scripts])
        self.assertEqual(answers, {0: "accept", 1: "accept"})

    def test_t609_worktree_receipt_matches_windows_display_and_cwd_once(self):
        script = ('git worktree add -b feat/sync-cogit-skills-from-foundation-skillplane '
                  '"$env:TEMP\\cogit-foundation-sync-wt" origin/main')
        display = json.dumps(TEST_SHELL) + ' -NoProfile -Command ' + json.dumps(script)
        cwd = "C:/COGIT/cogit-core/cogit-foundation/"
        approved_cwd = "C:\\cogit\\cogit-core\\cogit-foundation"
        commands = [{"command": display, "cwd": "C:/other"},
                    {"command": display + ' extra', "cwd": cwd},
                    {"command": display.replace('origin/main', 'origin/evil'), "cwd": cwd},
                    {"command": display, "cwd": cwd},
                    {"command": display, "cwd": cwd}]
        answers, _, _ = self.run_runner(commands, approved=[(script, 0, approved_cwd)])
        self.assertEqual(answers, {0: "decline", 1: "decline", 2: "decline", 3: "accept", 4: "decline"})

    def test_a_script_substring_or_an_added_operation_is_never_an_approval(self):
        commands = ['echo "git status"', 'git status; git push', 'pwsh.exe -Command "git status; git push"',
                    'pwsh.exe -Command "git status" extra', 'python -c "git status"', 'git sta']
        answers, _, _ = self.run_runner(commands, approved=[("git status", 5)])
        self.assertEqual(set(answers.values()), {"decline"})
        answers, _, _ = self.run_runner(["git status"], approved=[("git status; git push", 5)])
        self.assertEqual(answers, {0: "decline"})

    def test_a_new_approval_is_bound_to_its_execution_directory(self):
        commands = [{"command": "git status", "cwd": "other-worktree"}, {"command": "git status", "cwd": "own-worktree"}]
        answers, _, _ = self.run_runner(commands, approved=[("git status", 5, "own-worktree")])
        self.assertEqual(answers, {0: "decline", 1: "accept"})

    def test_missing_cwd_or_a_lookalike_shell_is_not_an_approval(self):
        answers, _, _ = self.run_runner(["git status"], approved=[("git status", 5, None)])
        self.assertEqual(answers, {0: "decline"})
        answers, _, _ = self.run_runner(['"C:/untrusted/pwsh.exe" -Command "git status"'], approved=[("git status", 5)])
        self.assertEqual(answers, {0: "decline"})

    def test_invalid_execution_folder_never_consumes_an_approval(self):
        for cwd in ["//host/share", "bad\x00folder"]:
            answers, _, _ = self.run_runner([{"command": "git status", "cwd": cwd}], approved=[("git status", 5, cwd)])
            self.assertEqual(answers, {0: "decline"})

    def test_a_file_change_without_targets_is_declined(self):
        _, folder, _ = self.run_runner(["x"])
        self.assertEqual(json.loads((folder / "answer-950.json").read_text(encoding="utf-8"))["result"]["decision"], "decline")


class TheCheckRecordsWhatItLetsThrough(unittest.TestCase):
    """pi_gate.py --codex writes a line for every shell command it lets through, in the run's folder; nothing for one it
    blocked. The runner reads those lines (TheBoardAnswersTheSandbox)."""

    def setUp(self):
        self.gate = agents.codex_gate("T9", "r9")
        self.folder = TMP / "runs" / "T9-r9"
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / "codex-gate-approved.jsonl").unlink(missing_ok=True)

    def lines(self):
        f = self.folder / "codex-gate-approved.jsonl"
        return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []

    def test_a_command_the_check_lets_through_is_written(self):
        cmd, _ = hook_command(self.gate)
        out = start_hook(cmd, event("Bash", {"command": "git status"}), dict(os.environ, **self.gate["env"]))
        self.assertEqual(out.stdout.strip(), "", out.stderr[-300:])
        self.assertEqual([x["command"] for x in self.lines()], ["git status"])
        self.assertEqual([x["cwd"] for x in self.lines()], [str(TMP)])

    def test_a_command_the_check_blocks_is_not(self):
        cmd, _ = hook_command(self.gate)
        out = start_hook(cmd, event("Bash", {"command": "git status"}), dict(os.environ, BOARD_PI_GATE="{not json"))
        self.assertIn("deny", out.stdout)
        self.assertEqual(self.lines(), [])

    def test_a_fresh_disk_receipt_authorizes_the_exact_worktree_script(self):
        def module(name, filename):
            spec = importlib.util.spec_from_file_location(name, HERE / filename)
            result = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(result)
            return result
        gate = module("receipt_writer", "board/gates/pi_gate.py")
        runner = module("receipt_reader", "board/runners/codex_runner.py")
        runner.cfg = {"alive": str(self.folder / "alive")}
        script = ('git worktree add -b feat/sync-cogit-skills-from-foundation-skillplane '
                  '"$env:TEMP\\cogit-foundation-sync-wt" origin/main')
        cwd = "C:\\cogit\\cogit-core\\cogit-foundation"
        rules = json.loads(self.gate["env"]["BOARD_PI_GATE"])["rules"]
        gate.codex_approved(rules, script, cwd)
        display = json.dumps(TEST_SHELL) + ' -Command ' + json.dumps(script)
        with mock.patch.dict(os.environ, LOCALAPPDATA=str(TMP / "trusted")):
            self.assertFalse(runner.board_approved(display + ' extra', cwd))
            self.assertTrue(runner.board_approved(display, "c:/COGIT/cogit-core/cogit-foundation"))
            self.assertFalse(runner.board_approved(display, cwd))

    def test_actual_tool_workdir_reaches_the_permission_bridge(self):
        spec = importlib.util.spec_from_file_location("pi_gate_context", HERE / "board" / "gates" / "pi_gate.py")
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        questions = []
        hook = SimpleNamespace(read_args=lambda args: None,
                               decide=lambda *args: {"hookSpecificOutput": {"permissionDecision": "ask"}})
        bridge = SimpleNamespace(ask=lambda question: questions.append(question) or {"behavior": "allow"})
        cwd = str(TMP / "isolated-worktree")
        call = gate.codex_call(event("exec_command", {"cmd": "git status", "workdir": cwd}, cwd=str(TMP)))
        rules = {"home": str(HERE), "port": 1, "data": str(TMP), "thread": "T9", "run": "r9", "expect": "",
                 "sha": {"board/gates/policy_hook.py": "fixture", "board/gates/perm_mcp.py": "fixture"}}
        with mock.patch.object(gate, "load", side_effect=lambda name, sha: hook if name == "board/gates/policy_hook.py" else bridge):
            self.assertEqual(gate.gate(call, rules), {"block": False})
        self.assertEqual(questions[0]["cwd"], cwd)
        self.assertEqual(questions[0]["input"]["command"], "git status")


if __name__ == "__main__":
    unittest.main()
