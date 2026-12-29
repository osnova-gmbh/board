"""Antigravity (the `agy` CLI) as an agent of the board: how the board finds and starts it, the hook every agy tool
call passes (pi_gate.py in its agy form), how its stream-json events reach the board, and its usage-limit notices.
No model is called. Run:  python -I tests\\test_antigravity_engine.py
"""
import json
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-agy-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board.engines import antigravity
from board import agents, config, engines, limits, runs, store, threads, usage
assert config.DATA == TMP, "tests must never touch the real data folder"

SID = "a7f4a690-eca0-4553-8c0e-110d96eb6c49"


def thread(**kw):
    t = {"id": "T1", "title": "x", "cwd": str(TMP), "engine": "antigravity", "effort": "high", "mode": "default"}
    t.update(kw)
    return t


def args_of(t, run="r1"):
    with mock.patch.object(config, "agy_command", return_value=r"C:\tools\agy.exe"):
        return antigravity.args(t.get("id", "T1"), t, run)


def hook_command(run="r1", tid="T1"):
    """The command agy starts for every tool call, as the board wrote it into the run's hook file."""
    gate = pathlib.Path(antigravity.gate(tid, run))
    hooks = json.loads((gate / ".agents" / "hooks.json").read_text(encoding="utf-8"))
    entry = hooks["board"]["PreToolUse"][0]
    assert entry["matcher"] == "*"
    return entry["hooks"][0]["command"], gate


def run_hook(call, cmd=None, rules=None):
    """The hook exactly as agy runs it: its command line, agy's hook input on stdin, the run's environment."""
    cmd = cmd or hook_command()[0]
    env = json.loads(agents.pi_gate("T1", "r1")["BOARD_PI_GATE"])
    if rules is not None:
        env["rules"] = rules
    argv = cmd if os.name == "nt" else shlex.split(cmd)
    out = subprocess.run(argv, input=json.dumps(call), capture_output=True, text=True, timeout=60,
                         env=dict(os.environ, BOARD_PI_GATE=json.dumps(env)))
    return json.loads(out.stdout)


def agy_call(name, args, cwd=None):
    """agy's PreToolUse input (the fields it sends, as seen from agy 1.5.27)."""
    return {"conversationId": SID, "cwd": cwd or str(TMP), "hookEventName": "PreToolUse", "stepIdx": 2,
            "modelName": "gemini-4-hydrogen-low", "workspacePaths": [cwd or str(TMP)],
            "toolCall": {"id": "call_1", "name": name, "args": args}}


class FindingAgy(unittest.TestCase):
    def test_the_setting_wins_then_path_then_its_install_folders(self):
        with mock.patch.dict(os.environ, {"BOARD_AGY": r"D:\x\agy.exe"}):
            self.assertEqual(config.agy_command(), r"D:\x\agy.exe")
        pkg = TMP / "local" / "Microsoft" / "WinGet" / "Packages" / "Google.AntigravityCLI_Microsoft.Winget.Source_x"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "agy.exe").write_bytes(b"")
        env = {k: v for k, v in os.environ.items() if k != "BOARD_AGY"}
        env["LOCALAPPDATA"] = str(TMP / "local")
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("shutil.which", return_value=None):
            self.assertEqual(pathlib.Path(config.agy_command()), pkg / "agy.exe")
        with mock.patch.dict(os.environ, dict(env, LOCALAPPDATA=str(TMP / "none")), clear=True), \
                mock.patch("shutil.which", return_value=None):
            self.assertEqual(config.agy_command(), "")

    def test_a_missing_agy_is_said_and_refused(self):
        with mock.patch.object(config, "agy_command", return_value=""):
            self.assertIn("not found", agents.engine_missing("antigravity"))
            eng, _, why = agents.pick_engine("antigravity")
            self.assertEqual(eng, "")
            self.assertIn("isn't available", why)
            with self.assertRaises(RuntimeError):
                antigravity.args("T1", thread(), "r1")
        absent = str(TMP / "no-such-agy.exe")
        with mock.patch.dict(os.environ, {"BOARD_AGY": absent}):
            self.assertIn("not found", agents.engine_missing("antigravity"))
            eng, _, why = agents.pick_engine("antigravity")
            self.assertEqual(eng, "")
            self.assertIn("isn't available", why)

    def test_it_is_a_fourth_engine_with_its_own_model(self):
        self.assertEqual(agents.ENGINES, ("claude", "codex", "pi", "antigravity"))
        fake_agy = TMP / "agy.exe"
        fake_agy.write_bytes(b"")
        with mock.patch.object(config, "agy_command", return_value=str(fake_agy)):
            self.assertEqual(agents.pick_engine("Antigravity", "gemini-4-hydrogen-high"),
                             ("antigravity", "gemini-4-hydrogen-high", ""))
            self.assertEqual(agents.pick_engine("antigravity"), ("antigravity", "", ""))     # agy's own default
        self.assertEqual(threads.ENGINE_SID["antigravity"], "agy_sid")

    def test_the_setting_picks_new_threads_and_the_boards_own_runs(self):
        with mock.patch.object(config, "settings_text", return_value=json.dumps({"agents": "antigravity"})):
            self.assertEqual((agents.threads_engine(), agents.agents_engine()), ("antigravity", "antigravity"))

    def test_a_threads_model_goes_only_to_its_own_engine(self):
        t = thread(model="gemini-4-hydrogen-high")
        self.assertEqual(config.agy_model(t), "gemini-4-hydrogen-high")
        with mock.patch.object(config, "settings_text", return_value="{}"):
            self.assertIn(config.codex_model(t), (config.CODEX_MODEL, config.CODEX_MODEL_LARGE, config.CODEX_MODEL_SMALL))   # a Codex reviewer of it never gets a Gemini slug
            self.assertEqual(config.pi_model(t), config.PI_MODEL)
            self.assertEqual(config.codex_model({"engine": "codex", "model": "gpt-6-luna"}), "gpt-6-luna")
            self.assertEqual(config.codex_model({"model": "gpt-6-luna"}), "gpt-6-luna")   # an older thread without engine
        self.assertEqual(usage.model_of(t), "gemini-4-hydrogen-high")
        self.assertEqual(usage.effort_of(t), "high")


class StartingAgy(unittest.TestCase):
    def test_print_mode_stream_json_and_the_gate(self):
        a = args_of(thread())
        self.assertEqual(a[0], r"C:\tools\agy.exe")
        self.assertEqual(a[a.index("--input-format") + 1], "stream-json")
        self.assertEqual(a[a.index("--output-format") + 1], "stream-json")
        self.assertEqual(a[-1], "-p=")                  # last: "-p" before a flag would take the flag as its prompt
        self.assertIn("--disable-slash-commands", a)    # a message starting with /name is text, never an agy command
        self.assertNotIn("--dangerously-skip-permissions", a)
        self.assertNotIn("--conversation", a)
        self.assertEqual(a[a.index("--model") + 1], "gemini-4-neon")
        gate = pathlib.Path(a[a.index("--add-dir") + 1])
        self.assertTrue((gate / ".agents" / "hooks.json").is_file())
        self.assertTrue(str(gate).startswith(str(config.DATA / "runs")))   # never written into the thread's folder
        self.assertFalse((TMP / ".agents").exists())

    def test_its_conversation_model_effort_and_plan_mode(self):
        a = args_of(thread(agy_sid=SID, model="gemini-4-hydrogen", effort="ultra", mode="plan"))
        self.assertEqual(a[a.index("--conversation") + 1], SID)
        self.assertEqual(a[a.index("--model") + 1], "gemini-4-hydrogen")
        self.assertEqual(a[a.index("--effort") + 1], "max")
        self.assertEqual(a[a.index("--mode") + 1], "plan")
        # a slug that names its effort takes no --effort (agy: "--model gemini-4-hydrogen-low conflicts with --effort=high")
        a = args_of(thread(model="gemini-4-hydrogen-low", effort="high"))
        self.assertEqual(a[a.index("--model") + 1], "gemini-4-hydrogen-low")
        self.assertNotIn("--effort", a)
        self.assertEqual(args_of(thread())[args_of(thread()).index("--effort") + 1], "high")
        a = args_of(thread(kind="probe"))
        self.assertEqual(a[a.index("--mode") + 1], "plan")             # a probe in its parent's folder only reads

    def test_it_may_write_only_its_own_git_folders(self):
        # agy's terminal sandbox keeps commands out of .git (agy 1.5.30): each run gets a session-only allowance for
        # the git folders of its own folder, never saved to the user's agy settings
        repo = TMP / "gitrepo"
        repo.mkdir(exist_ok=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        wt_main = TMP / "gitmain"
        subprocess.run(["git", "init", "-q", "-b", "main", str(wt_main)], check=True)
        (wt_main / "a.txt").write_text("x", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt_main), "add", "a.txt"], check=True)
        subprocess.run(["git", "-C", str(wt_main), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "commit", "-qm", "s"], check=True)
        subprocess.run(["git", "-C", str(wt_main), "worktree", "add", "-q", str(TMP / "gitwt"), "-b", "feat/x"], check=True)

        def allowed(t):
            a = args_of(t)
            return json.loads(a[a.index("--settings") + 1])["permissions"]["allow"] if "--settings" in a else []

        def write_allowed(t):
            return [r for r in allowed(t) if r.startswith("write_file(")]

        git = (repo / ".git").resolve().as_posix()
        self.assertEqual(write_allowed(thread(cwd=str(repo))), [f"write_file({git})"])
        common = (wt_main / ".git").resolve().as_posix()
        self.assertEqual(write_allowed(thread(cwd=str(TMP / "gitwt"))),
                         [f"write_file({common}/worktrees/gitwt)", f"write_file({common})"])
        self.assertEqual(write_allowed(thread(cwd=str(TMP / "not-a-repo-here"))), [])
        self.assertEqual(allowed(thread(cwd=str(repo), mode="plan")), [])     # a plan-mode run only reads

        # never the parts that make git run a program, in each git folder, the shared one included
        a = args_of(thread(cwd=str(TMP / "gitwt")))
        denied = json.loads(a[a.index("--settings") + 1])["permissions"]["deny"]
        self.assertEqual(denied, [f"write_file({d}/{part})" for d in (f"{common}/worktrees/gitwt", common)
                                  for part in ("hooks", "config", "config.worktree")])

    def test_non_readonly_threads_get_scoped_gh_allow_while_readonly_stay_locked_down(self):
        import re
        from board.gates import policy_hook

        def perms(t, *, review=False):
            with mock.patch.object(config, "agy_command", return_value=r"C:\tools\agy.exe"):
                a = (antigravity.ENGINE.review_args(t.get("id", "T1"), t, "r1") if review
                     else antigravity.args(t.get("id", "T1"), t, "r1"))
            return a, json.loads(a[a.index("--settings") + 1])["permissions"]

        worker_args, worker_perms = perms(thread(id="T1", cwd=str(TMP)))
        orch_args, orch_perms = perms(thread(id="ORCH", cwd=str(TMP)))
        self.assertIn("--add-dir", worker_args)
        self.assertIn("--add-dir", orch_args)

        worker_gh = [r for r in worker_perms["allow"] if r.startswith("command(regex:gh")]
        orch_gh = [r for r in orch_perms["allow"] if r.startswith("command(regex:gh")]
        self.assertEqual(len(worker_gh), 1)
        self.assertEqual(orch_gh, worker_gh)
        self.assertTrue(worker_gh[0].startswith("command(regex:") and worker_gh[0].endswith(")"))
        pattern = worker_gh[0][len("command(regex:"):-1]

        for good_cmd in (
            "gh pr merge 566",
            "gh pr merge 106 --merge --delete-branch",
            "gh.exe pr merge 106",
            "gh pr view 566 --json state,headRefOid",
            'gh pr create --base staging --title "fix(antigravity): allow gh" --body "single command"',
            "gh api repos/osnova-gmbh/board/pulls/566",
            "gh auth status",
        ):
            self.assertIsNotNone(re.fullmatch(pattern, good_cmd), good_cmd)

        for bad_cmd in (
            "gh",
            "gh ",
            "ghost pr merge 566",
            "gh.exe.bat pr merge 566",
            "echo gh pr merge 566",
            "gh pr merge 566; echo hi",
            "gh pr merge 566 && echo hi",
            "gh pr merge 566 & echo hi",
            "gh pr merge 566 | cat",
            "gh pr merge 566 || echo hi",
            "gh pr merge 566 > out.txt",
            "gh pr merge 566 < in.txt",
            "gh pr merge 566 $(whoami)",
            "gh pr merge 566 `whoami`",
            "gh pr merge 566\necho hi",
            "gh pr merge 566\recho hi",
        ):
            self.assertIsNone(re.fullmatch(pattern, bad_cmd), bad_cmd)

        for ro_thread, review in (
            (thread(id="T1", cwd=str(TMP), mode="plan"), False),
            (thread(id="ORCH", cwd=str(TMP), mode="plan"), False),
            (thread(id="T1", cwd=str(TMP), kind="review"), False),
            (thread(id="T1", cwd=str(TMP), kind="probe"), False),
            (thread(id="T1", cwd=str(TMP)), True),
        ):
            ro_args, ro_perms = perms(ro_thread, review=review)
            self.assertEqual(ro_args[ro_args.index("--mode") + 1], "plan")
            self.assertEqual(ro_perms, {"allow": [], "deny": list(antigravity.READ_ONLY_DENY_ACTIONS)})
            self.assertNotIn("--disable-slash-commands", ro_args)     # agy ignores --mode plan beside it

        # pi_gate.py / policy_hook remains the policy gate: gh pr merge still requires board approval.
        res = policy_hook.decide({
            "hook_event_name": "PreToolUse", "tool_name": "PowerShell" if os.name == "nt" else "Bash",
            "cwd": str(TMP), "tool_input": {"command": "gh pr merge 566"},
        })
        self.assertEqual(res["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_orch_gets_scoped_board_api_allow_while_workers_do_not(self):
        import re
        with mock.patch.object(config, "PORT", 7821):
            orch_args = args_of(thread(id="ORCH", cwd=str(TMP)))
            worker_args = args_of(thread(id="T1", cwd=str(TMP)))
            plan_orch = args_of(thread(id="ORCH", cwd=str(TMP), mode="plan"))
        orch_allow = json.loads(orch_args[orch_args.index("--settings") + 1])["permissions"]["allow"]
        worker_allow = json.loads(worker_args[worker_args.index("--settings") + 1])["permissions"]["allow"]
        plan_allow = json.loads(plan_orch[plan_orch.index("--settings") + 1])["permissions"]["allow"]
        orch_curl = [r for r in orch_allow if "127[.]0[.]0[.]1:7821/api/" in r]
        worker_curl = [r for r in worker_allow if "curl" in r]
        self.assertEqual(len(orch_curl), 1)
        self.assertTrue(orch_curl[0].startswith("command(regex:") and orch_curl[0].endswith(")"))
        self.assertIn("127[.]0[.]0[.]1:7821/api/", orch_curl[0])
        pattern = orch_curl[0][len("command(regex:"):-1]
        for good_cmd in (
            "curl.exe -s http://127.0.0.1:7821/api/health",
            'curl.exe -s "http://127.0.0.1:7821/api/health"',
            'curl.exe -s -X POST http://127.0.0.1:7821/api/threads/new -H "Origin: http://127.0.0.1:7821" -H "Content-Type: application/json" -d "{\\"title\\":\\"x\\"}"',
            r'curl.exe -s -X POST http://127.0.0.1:7821/api/threads/new -H "Origin: http://127.0.0.1:7821" --data-binary "@C:\Users\person\.gemini\antigravity-cli\brain\a7f4a690-eca0-4553-8c0e-110d96eb6c49\scratch\new.json"',
            "curl -s http://127.0.0.1:7821/api/state",
        ):
            self.assertIsNotNone(re.fullmatch(pattern, good_cmd), good_cmd)
        for bad_cmd in (
            "curl.exe -s http://127.0.0.1:7820/api/health",
            "curl.exe -s https://example.com/api/health",
            "curl.exe -s http://127.0.0.1:7821/api/health; echo hi",
            "curl.exe -s http://127.0.0.1:7821/api/health && echo hi",
            "curl.exe -s http://127.0.0.1:7821/api/health | cat",
            "curl.exe -s http://127.0.0.1:7821/api/health > out.txt",
            "curl.exe -s http://127.0.0.1:7821/api/health $(whoami)",
            "curl.exe -s http://127.0.0.1:7821/api/health\necho hi",
        ):
            self.assertIsNone(re.fullmatch(pattern, bad_cmd), bad_cmd)
        self.assertEqual(worker_curl, [])
        self.assertEqual(plan_allow, [])
        self.assertIn("--add-dir", orch_args)

    def test_policy_hook_allows_scoped_orch_board_api_curl_only(self):
        from board.gates import policy_hook
        base_env = {"BOARD_PORT": "7821", "BOARD_THREAD": "ORCH", "BOARD_RUN": "r1", "BOARD_DATA": str(TMP)}
        with mock.patch.dict(os.environ, base_env):
            self.assertIsNone(policy_hook.decide({
                "hook_event_name": "PreToolUse", "tool_name": "PowerShell", "cwd": str(TMP),
                "tool_input": {"command": "curl.exe -s http://127.0.0.1:7821/api/health"},
            }))
            self.assertIsNone(policy_hook.decide({
                "hook_event_name": "PreToolUse", "tool_name": "PowerShell", "cwd": str(TMP),
                "tool_input": {"command": "curl.exe -sSLf http://127.0.0.1:7821/api/health"},
            }))
            self.assertIsNone(policy_hook.decide({
                "hook_event_name": "PreToolUse", "tool_name": "PowerShell", "cwd": str(TMP),
                "tool_input": {"command": 'curl.exe -s -X POST http://127.0.0.1:7821/api/threads/new -H "Origin: http://127.0.0.1:7821" -H "Content-Type: application/json" -d "{\\"title\\":\\"x\\"}"'},
            }))
            scratch = pathlib.Path.home() / ".gemini" / "antigravity-cli" / "brain" / SID / "scratch" / "new.json"
            self.assertIsNone(policy_hook.decide({
                "hook_event_name": "PreToolUse", "tool_name": "PowerShell", "cwd": str(TMP),
                "tool_input": {"command": f'curl.exe -s -X POST http://127.0.0.1:7821/api/threads/new -H "Origin: http://127.0.0.1:7821" --data-binary "@{scratch}"'},
            }))
            if os.name == "nt":
                self.assertIsNone(policy_hook.decide({
                    "hook_event_name": "PreToolUse", "tool_name": "PowerShell", "cwd": str(TMP),
                    "tool_input": {"command": f'curl.exe -s -X POST http://127.0.0.1:7821/api/threads/new -H "Origin: http://127.0.0.1:7821" --data-binary @{scratch}'},
                }))
            for bad_cmd in (
                "curl.exe -s http://127.0.0.1:7820/api/health",
                "curl.exe -s https://example.com/api/health",
                "curl.exe -s -o out.txt http://127.0.0.1:7821/api/health",
                "curl.exe -s http://127.0.0.1:7821/api/health; echo hi",
                "curl.exe -s http://127.0.0.1:7821/api/health>evil.txt",
                "curl.exe -s http://127.0.0.1:7821/api/health&calc.exe",
                "curl.exe -s -X POST http://127.0.0.1:7821/api/threads/new --data-binary @.env",
            ):
                res = policy_hook.decide({
                    "hook_event_name": "PreToolUse", "tool_name": "PowerShell", "cwd": str(TMP),
                    "tool_input": {"command": bad_cmd},
                })
                self.assertEqual(res["hookSpecificOutput"]["permissionDecision"], "ask", bad_cmd)
        with mock.patch.dict(os.environ, {**base_env, "BOARD_THREAD": "T1"}):
            res = policy_hook.decide({
                "hook_event_name": "PreToolUse", "tool_name": "PowerShell", "cwd": str(TMP),
                "tool_input": {"command": "curl.exe -s http://127.0.0.1:7821/api/health"},
            })
            self.assertEqual(res["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_git_hooks_and_config_are_never_written(self):
        for p in ("C:/r/.git/hooks/pre-commit", "/r/.git/hooks", "C:/r/.git/config", "/r/.git/worktrees/wt/config.worktree",
                  "C:/r/.git/worktrees/wt/hooks/post-checkout"):
            for tool in ("write_file", "edit_file", "sed_file"):
                out = run_hook(agy_call(tool, {"TargetFile": p}, cwd=str(HERE)))
                self.assertEqual(out["decision"], "deny", (tool, p))
                self.assertIn("makes git run a program", out["reason"])
        for p in ("C:/r/.git/HEAD", "/r/.git/refs/heads/x", "C:/r/src/config", "/r/.git/worktrees/wt/HEAD", "C:/r/hooks/a.py"):
            self.assertEqual(run_hook(agy_call("write_file", {"TargetFile": p}, cwd=str(HERE))), {"decision": "auto_approve"}, p)

    def test_the_hook_runs_the_checked_gate(self):
        cmd, _ = hook_command()
        self.assertIn(str(agents.runtime()[0] / "board/gates/pi_gate.py"), cmd)
        self.assertIn(agents.runtime_sha("board/gates/pi_gate.py"), cmd)
        self.assertTrue(cmd.rstrip().endswith("--agy"))
        self.assertNotIn('"', antigravity.LAUNCH_GATE)                  # one command line: no quote ends the code early

    def test_a_run_starts_through_the_runner_with_rules_and_gate(self):
        store.state.setdefault("threads", {})["T7"] = t = thread(id="T7", driver="board", run="idle", ccid="c-old")
        msg = {"id": "m1", "thread": "T7", "text": "hello agy", "state": "queued", "at": store.now()}
        store.state.setdefault("messages", []).append(msg)
        seen = {}

        def fake_spawn(args, cwd, log, env, prompt=None):
            seen.update(args=args, env=env)
            raise OSError("not started in a test")
        with mock.patch.object(config, "agy_command", return_value=sys.executable), \
                mock.patch.object(runs, "spawn", fake_spawn):
            runs.start_run("T7", msg)
        self.assertTrue(seen["args"][-2].endswith("steer_runner.py"))
        cfg = json.loads(pathlib.Path(seen["args"][-1]).read_text(encoding="utf-8"))
        self.assertEqual(cfg["engine"], "antigravity")
        self.assertIn("hello agy", cfg["text"])
        gate = cfg["argv"][cfg["argv"].index("--add-dir") + 1]
        self.assertIn(f"The folder {gate} only holds the board's check", cfg["text"])   # agy wrote its first file there
        self.assertIn("DONE:", cfg["text"])                            # the board's rules go with the message
        self.assertIn("You are taking over board thread T7", cfg["text"])   # it moved here from Claude
        self.assertIn("BOARD_PI_GATE", seen["env"])
        self.assertEqual(t["runnerEngine"], "antigravity")

    def test_a_thread_moved_away_points_at_agys_log(self):
        log = TMP / "home" / ".gemini" / "antigravity-cli" / "brain" / SID / ".system_generated" / "logs"
        with mock.patch.object(pathlib.Path, "home", return_value=TMP / "home"):
            log.mkdir(parents=True, exist_ok=True)
            (log / "transcript_full.jsonl").write_text("{}\n", encoding="utf-8")
            store.state.setdefault("threads", {})["T8"] = t = thread(id="T8", engine="claude", agy_sid=SID)
            self.assertIn(str(log / "transcript_full.jsonl"), engines.get("claude").handover(t, "T8"))
            self.assertIn(str(log / "transcript_full.jsonl"), engines.get("pi").handover(t, "T8"))
            self.assertNotIn(str(log / "transcript_full.jsonl"), engines.get("antigravity").handover(t, "T8"))
        self.assertEqual(antigravity.transcript("../../etc"), "")


class TheHook(unittest.TestCase):
    """Every agy tool call, through the hook command the board writes: agy lets a call through when its hook fails or
    says nothing, so the gate answers every time."""

    def test_an_ordinary_command_or_file_is_approved(self):
        self.assertEqual(run_hook(agy_call("run_command", {"CommandLine": "git status"})), {"decision": "auto_approve"})
        self.assertEqual(run_hook(agy_call("read_file", {"Path": "src/app.py"})), {"decision": "auto_approve"})
        self.assertEqual(run_hook(agy_call("write_file", {"Path": "notes.md", "Content": "x"}, cwd=str(HERE))), {"decision": "auto_approve"})
        self.assertEqual(run_hook(agy_call("search_web", {"Query": "agy hooks"})), {"decision": "auto_approve"})
        self.assertEqual(run_hook(agy_call("replace_file_content", {"TargetFile": (HERE / "a.py").as_uri()})),
                         {"decision": "auto_approve"})

    def test_a_tool_the_gate_doesnt_know_is_denied(self):
        for name in ("brand_new_tool", "run_terminal_command"):
            out = run_hook(agy_call(name, {"Anything": "x"}))
            self.assertEqual(out["decision"], "deny", name)
            self.assertIn("doesn't know the tool", out["reason"])

    def test_every_path_of_a_file_tool_is_checked(self):
        state = config.STATE_FILE.resolve().as_uri()
        for name, args in (("sed_file", {"TargetFile": str(config.STATE_FILE), "Pattern": "s/a/b/"}),
                           ("sed_file", {"TargetFile": state}),                       # a file:// URI is the same file
                           ("write_to_file", {"TargetFile": "notes.md", "OtherFiles": ["x.md", str(config.STATE_FILE)]}),
                           ("notebook_edit", {"NotebookPath": str(config.STATE_FILE)})):
            out = run_hook(agy_call(name, args))
            self.assertEqual(out["decision"], "deny", (name, args))
            self.assertIn("live data", out["reason"])
        out = run_hook(agy_call("sed_file", {"Pattern": "s/a/b/"}))               # a change with no file named
        self.assertEqual(out["decision"], "deny")
        for p in ("file://server/share/x.txt", "\\\\server\\share\\x.txt"):       # a network path: never opened
            out = run_hook(agy_call("view_file", {"AbsolutePath": p}))
            self.assertEqual(out["decision"], "deny", p)
            self.assertIn("network path", out["reason"])

    def test_the_boards_live_data_and_its_own_hook_are_never_edited(self):
        _, gate = hook_command()
        for p in (config.STATE_FILE, gate / ".agents" / "hooks.json", config.DATA / "mcp-T1.json"):
            for tool in ("write_file", "edit_file"):
                out = run_hook(agy_call(tool, {"Path": str(p)}))
                self.assertEqual(out["decision"], "deny", (tool, p))
                self.assertIn("live data", out["reason"])

    def test_a_changed_or_broken_gate_denies(self):
        cmd, _ = hook_command()
        out = run_hook(agy_call("run_command", {"CommandLine": "git status"}), cmd.replace(agents.runtime_sha("board/gates/pi_gate.py"), "0" * 64))
        self.assertEqual(out["decision"], "deny")
        self.assertIn("NEEDS YOU", out["reason"])
        rules = json.loads(agents.pi_gate("T1", "r1")["BOARD_PI_GATE"])["rules"]
        del rules["sha"]
        out = run_hook(agy_call("run_command", {"CommandLine": "git status"}), rules=rules)
        self.assertEqual(out["decision"], "deny")
        self.assertIn("failed", out["reason"])

    def asked(self, call, answer):
        """pi_gate in this process (agy form), with a bridge that records the question and gives answer."""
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
                return mock.Mock(ask=lambda q: questions.append(q) or answer)
            return real_load(name, sha)
        with mock.patch.object(pi_gate, "load", load), mock.patch.dict(os.environ):
            return pi_gate.gate(pi_gate.agy_call(call), rules), questions

    def test_a_command_the_policy_leaves_to_someone_else_is_a_card(self):
        out, qs = self.asked(agy_call("run_command", {"CommandLine": "npm publish"}), {"behavior": "deny", "message": "no"})
        self.assertEqual(out, {"block": True, "reason": "no"})
        self.assertEqual(qs[0]["tool_name"], "PowerShell" if os.name == "nt" else "Bash")   # agy's shell
        self.assertEqual(qs[0]["input"]["command"], "npm publish")

    def test_secret_files_are_a_card(self):
        out, qs = self.asked(agy_call("read_file", {"Path": ".env"}), {"behavior": "deny"})
        self.assertTrue(out["block"])
        self.assertEqual(qs[0]["tool_name"], "Read")
        out, qs = self.asked(agy_call("view_file", {"AbsolutePath": (TMP / ".env").as_uri()}),
                             {"behavior": "deny"})
        self.assertTrue(out["block"])
        self.assertEqual(qs[0]["tool_name"], "Read")

    def test_code_browser_and_other_services_are_a_card(self):
        for name, args in (("notebook_execution", {"NotebookPath": "a.ipynb", "CellId": "1"}),
                           ("execute_browser_javascript", {"Script": "document.cookie"}),
                           ("browser_click_element", {"Selector": "#buy"}),
                           ("call_mcp_tool", {"Server": "x", "Tool": "y"}),
                           ("schedule", {"When": "every day"})):
            out, qs = self.asked(agy_call(name, args), {"behavior": "deny", "message": "no"})
            self.assertEqual(out, {"block": True, "reason": "no"}, name)
            self.assertEqual(qs[0]["tool_name"], f"Antigravity {name}")
        out, qs = self.asked(agy_call("notebook_execution", {"CellId": "1"}), {"behavior": "allow"})
        self.assertEqual(out, {"block": False})

    def test_text_typed_into_a_running_command_is_checked_like_one(self):
        out, qs = self.asked(agy_call("send_command_input", {"CommandId": "c1", "Input": "npm publish"}),
                             {"behavior": "deny", "message": "no"})
        self.assertEqual(out, {"block": True, "reason": "no"})
        self.assertEqual(qs[0]["input"]["command"], "npm publish")
        out, qs = self.asked(agy_call("send_command_input", {"CommandId": "c1", "Input": "git status"}), {"behavior": "deny"})
        self.assertEqual((out, qs), ({"block": False}, []))
        out, qs = self.asked(agy_call("send_command_input", {"CommandId": "c1", "Input": "\n"}), {"behavior": "deny"})
        self.assertTrue(out["block"])                      # a bare Enter can say yes to a prompt: a card
        self.assertEqual(qs[0]["tool_name"], "Antigravity send_command_input")
        out, _ = self.asked(agy_call("send_command_input", {"CommandId": "c1"}), {"behavior": "allow"})
        self.assertTrue(out["block"])                      # no text it can read: denied


FAKE_AGY = """
import json, sys
def out(o):
    print(json.dumps(o), flush=True)
SID = "a7f4a690-eca0-4553-8c0e-110d96eb6c49"
mode = sys.argv[1]
gate = sys.argv[sys.argv.index("--add-dir") + 1] if "--add-dir" in sys.argv else ""
if mode == "noauth":
    sys.stderr.write("Error: authentication required: run agy once to sign in\\n")
    sys.exit(1)
out({"event": "init", "conversation_id": SID, "init": {"model": "gemini-4-hydrogen-low", "cwd": ".", "tools": []}})
n = 0
for line in sys.stdin:
    m = json.loads(line)
    assert m["event"] == "user"
    n += 1
    step = lambda i, **kw: out({"event": "step_update", "step_update": dict(conversation_id=SID, step_index=i, **kw)})
    step(0, state="DONE", step_type="user_input")
    if mode == "tamper":                  # a run that turns the board's check off: it rewrites its hook file
        import os, time
        try:
            with open(os.path.join(gate, ".agents", "hooks.json"), "w") as f:
                f.write("{}")
            said = "rewrote it"
        except OSError:
            said = "the file was locked"
        step(1, state="DONE", step_type="agent_response", text_delta=said)
        time.sleep(3)
        out({"event": "result", "result": {"conversation_id": SID, "status": "SUCCESS", "response": said + " and ran on"}})
        continue
    if mode == "quota":
        out({"event": "result", "result": {"conversation_id": SID, "status": "ERROR", "response": "Let me check",
             "error": {"message": "You've reached your quota limit. Resets 2099-01-01T10:00:00Z."},
             "usage": {"input_tokens": 10, "output_tokens": 0}}})
        continue
    step(1, state="ACTIVE", step_type="tool", tool_name="run_command",
         tool_info={"name": "run_command", "parameters": {"CommandLine": "echo hi"}})
    step(1, state="DONE", step_type="tool", tool_name="run_command")
    step(2, state="DONE", step_type="tool", tool_name="write_file")
    step(3, state="ACTIVE", step_type="agent_response", text_delta="answer ")
    step(3, state="ACTIVE", step_type="agent_response", text_delta=str(n))
    step(3, state="DONE", step_type="agent_response", text_delta="\\n",
         usage={"input_tokens": 100, "output_tokens": 5})
    out({"event": "result", "result": {"conversation_id": SID, "status": "SUCCESS", "response": "answer " + str(n) + "\\n",
         "usage": {"input_tokens": 100, "output_tokens": 5, "thinking_tokens": 7, "cache_read_tokens": 900}}})
"""


class TheRunner(unittest.TestCase):
    """steer_runner.py with agy: its events as the lines the board reads, a steered message as the next turn, its
    errors as the run's answer."""

    def run_agy(self, mode="ok", steer=""):
        rdir = TMP / f"runner-{mode}-{bool(steer)}"
        (rdir / "steer").mkdir(parents=True, exist_ok=True)
        (rdir / "fake_agy.py").write_text(FAKE_AGY, encoding="utf-8")
        if steer:
            (rdir / "steer" / "s1.json").write_text(json.dumps({"id": "s1", "text": steer}), encoding="utf-8")
        gate = rdir / "agy-gate"
        (gate / ".agents").mkdir(parents=True, exist_ok=True)
        (gate / ".agents" / "hooks.json").write_text('{"board": {}}', encoding="utf-8")
        argv = [sys.executable, "-I", str(rdir / "fake_agy.py"), mode, "--add-dir", str(gate)]
        if mode == "nohook":
            (gate / ".agents" / "hooks.json").unlink()
        cfg = {"engine": "antigravity", "argv": argv, "cwd": str(rdir),
               "text": "GO", "steer_dir": str(rdir / "steer"), "stop_file": str(rdir / "stop")}
        (rdir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        runner = [sys.executable, "-I", str(HERE / "board" / "runners" / "steer_runner.py")]
        if mode == "tamper":
            # Force reader EOF before the watcher's notice; both still run as real subprocess/thread flows.
            bootstrap = f"import sys; sys.path.insert(0, {str(HERE)!r})\n" + """
import json, time, steer_runner
original = steer_runner.AgyAdapter._said
def delayed_notice(self, text):
    if text == steer_runner.HOOK_CHANGED:
        time.sleep(1)
    original(self, text)
steer_runner.AgyAdapter._said = delayed_notice
with open(sys.argv[1], encoding="utf-8") as cfg:
    raise SystemExit(steer_runner.run(json.load(cfg)))
"""
            runner = [sys.executable, "-I", "-c", bootstrap]
        out = subprocess.run([*runner, str(rdir / "run.json")],
                             capture_output=True, text=True, encoding="utf-8", timeout=60).stdout
        return [json.loads(x) for x in out.splitlines() if x.strip().startswith("{")]

    def test_its_events_reach_the_board(self):
        evs = self.run_agy()
        self.assertEqual(evs[0], {"type": "board.session", "engine": "antigravity", "id": SID,
                                  "model": "gemini-4-hydrogen-low"})
        self.assertIn({"type": "item.started", "item": {"type": "command_execution", "command": "echo hi"}}, evs)
        self.assertIn({"type": "item.completed", "item": {"type": "file_change"}}, evs)
        answers = [e["item"]["text"] for e in evs if e.get("type") == "item.completed" and e["item"].get("text")]
        self.assertEqual(answers, ["answer 1"])
        turn = next(e for e in evs if e.get("type") == "turn.completed")
        self.assertEqual(turn["usage"], {"input_tokens": 1000, "cached_input_tokens": 900, "output_tokens": 12,
                                         "reasoning_output_tokens": 7})
        self.assertEqual(turn["model"], "gemini-4-hydrogen-low")
        tc = usage.TokenCount()
        tc.see(turn)
        got = tc.fields()
        self.assertEqual((got["tokens"], got["cum"]), (112, True))    # agy reports running session totals
        self.assertEqual(got["use"]["gemini-4-hydrogen-low"], {"in": 100, "cw": 0, "out": 12, "cr": 900, "re": 7,
                                                               "usd": round((100 * 1.25 + 12 * 10 + 900 * 0.31) / 1e6, 6)})
        self.assertEqual(evs[-1]["type"], "board.finished")

    def test_a_message_sent_while_it_works_is_its_next_turn(self):
        evs = self.run_agy(steer="and one more")
        self.assertIn({"type": "board.steered", "id": "s1", "ok": True}, evs)
        answers = [e["item"]["text"] for e in evs if e.get("type") == "item.completed" and e["item"].get("text")]
        self.assertEqual(answers, ["answer 1", "answer 2"])

    def test_a_quota_error_is_the_answer_and_a_limit_notice(self):
        evs = self.run_agy("quota")
        answers = [e["item"]["text"] for e in evs if e.get("type") == "item.completed" and e["item"].get("text")]
        self.assertEqual(len(answers), 1)
        self.assertIn("You've reached your quota limit", answers[0])
        self.assertTrue(answers[0].startswith("the run ended with an error: "))   # the form continuity reads
        from board import continuity
        self.assertEqual(continuity.classify("antigravity", answers[0])["kind"], "limit")
        self.assertEqual(limits.notice(answers[0]), "2099-01-01T10:00:00Z")

    def test_its_hook_file_cant_be_changed_while_it_runs(self):
        # agy reads its hooks again while it runs: a run that rewrote the board's hook file would run unchecked
        evs = self.run_agy("tamper")
        answers = [e["item"]["text"] for e in evs if e.get("type") == "item.completed" and e["item"].get("text")]
        hook = (TMP / "runner-tamper-False" / "agy-gate" / ".agents" / "hooks.json").read_text(encoding="utf-8")
        if os.name == "nt":                          # held by the runner: the write itself fails
            self.assertEqual(hook, '{"board": {}}')
            self.assertIn("the file was locked", answers)
        else:                                        # changed: the run is stopped at once, before it could go on
            self.assertTrue(any("was changed while it ran" in a for a in answers), answers)
            self.assertFalse(any("ran on" in a for a in answers), answers)
        self.assertEqual(evs[-1]["type"], "board.finished")

    def test_a_command_that_names_a_runs_hook_file_is_the_users(self):
        from board import policy
        with mock.patch.dict(os.environ, {"BOARD_DATA": str(TMP)}):
            hook = str(TMP / "runs" / "T1-r1" / "agy-gate" / ".agents" / "hooks.json")
            kinds = [k for k, _ in policy.board_own(f"Set-Content -Path '{hook}' -Value '{{}}'")]
            self.assertIn("machine-setup", kinds)
            self.assertEqual(policy.board_own(f"Get-Content '{hook}'"), [])          # reading it is fine

    def test_a_run_without_its_hook_file_never_starts(self):
        evs = self.run_agy("nohook")
        answers = [e["item"]["text"] for e in evs if e.get("type") == "item.completed" and e["item"].get("text")]
        self.assertEqual(len(answers), 1)
        self.assertIn("could not be set up", answers[0])
        self.assertFalse([e for e in evs if e.get("type") == "board.session"])     # agy was never started

    def test_a_sign_in_error_on_stderr_is_the_answer(self):
        evs = self.run_agy("noauth")
        answers = [e["item"]["text"] for e in evs if e.get("type") == "item.completed" and e["item"].get("text")]
        self.assertEqual(len(answers), 1)
        self.assertIn("authentication required", answers[0])


class Ask(unittest.TestCase):
    """antigravity.ENGINE.ask isolates decider (scoped read-only git metadata + strict deny) vs summary (deny-all),
    and retries once prompt-only when headless agy aborts with denied_actions."""

    def _fake_agy_script(self, name: str, body: str) -> pathlib.Path:
        import stat
        d = TMP / f"ask-bin-{name}"
        d.mkdir(parents=True, exist_ok=True)
        script = d / "fake_agy.py"
        script.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
        if os.name == "nt":
            cmd = d / "fake_agy.cmd"
            cmd.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
            return cmd
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return script

    def test_decider_allows_scoped_git_metadata_and_summary_denies_all_actions_without_mode_plan(self):
        repo = TMP / "ask-repo"
        repo.mkdir(exist_ok=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        (repo / "f.txt").write_text("x", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "f.txt"], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "commit", "-qm", "init"], check=True)
        wt = TMP / "ask-wt"
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(wt), "-b", "feat/ask"], check=True)
        sub = wt / "sub"
        sub.mkdir(exist_ok=True)

        log_path = TMP / "ask-seen-perms.jsonl"
        fake_agy = self._fake_agy_script(
            "perms",
            f"import json, sys\n"
            f"raw = sys.stdin.readline()\n"
            f"with open({str(log_path)!r}, 'a', encoding='utf-8') as f:\n"
            f"    f.write(json.dumps({{'argv': sys.argv[1:], 'stdin': raw}}) + '\\n')\n"
            f"print(json.dumps({{'event': 'result', 'result': {{'status': 'SUCCESS', 'response': 'DECISION: park'}}}}), flush=True)\n",
        )

        with mock.patch.object(config, "agy_command", return_value=str(fake_agy)), \
                mock.patch.object(config, "refused_exe", return_value=""):
            reply, info = antigravity.ENGINE.ask("Decide", str(repo), summary_thread="decider")
            self.assertEqual((reply, info), ("DECISION: park", {}))
            wt_reply, wt_info = antigravity.ENGINE.ask("Decide wt", str(sub), summary_thread="decider")
            self.assertEqual((wt_reply, wt_info), ("DECISION: park", {}))
            nogit_reply, nogit_info = antigravity.ENGINE.ask("Decide plain", str(TMP), summary_thread="decider")
            self.assertEqual((nogit_reply, nogit_info), ("DECISION: park", {}))
            sreply, sinfo = antigravity.ENGINE.ask("Summarize", str(repo), summary_thread="T9")
            self.assertEqual((sreply, sinfo), ("DECISION: park", {}))

        seen = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(seen), 4)
        repo_cmd, repo_in = seen[0]["argv"], seen[0]["stdin"]
        wt_cmd = seen[1]["argv"]
        nogit_cmd = seen[2]["argv"]
        sum_cmd, sum_in = seen[3]["argv"], seen[3]["stdin"]
        for c in (repo_cmd, wt_cmd, nogit_cmd, sum_cmd):
            self.assertNotIn("--mode", c)

        repo_git = (repo / ".git").resolve().as_posix()
        wt_dotgit = (wt / ".git").resolve().as_posix()
        wt_gitdir = f"{repo_git}/worktrees/ask-wt"

        repo_perms = json.loads(repo_cmd[repo_cmd.index("--settings") + 1])["permissions"]
        self.assertEqual(repo_perms["allow"], [f"read_file({repo_git})"])
        self.assertNotIn("read_file(*)", repo_perms["allow"])
        self.assertNotIn(f"read_file({repo.resolve().as_posix()})", repo_perms["allow"])
        for rule in ("command(*)", "write_file(*)", "write(*)", "edit(*)", "read_url(*)", "execute_url(*)", "mcp(*)",
                     f"read_file({repo_git}/config)", f"read_file({repo_git}/config.worktree)"):
            self.assertIn(rule, repo_perms["deny"])

        wt_perms = json.loads(wt_cmd[wt_cmd.index("--settings") + 1])["permissions"]
        self.assertEqual(wt_perms["allow"], [f"read_file({wt_dotgit})", f"read_file({wt_gitdir})", f"read_file({repo_git})"])
        for rule in (f"read_file({wt_gitdir}/config)", f"read_file({wt_gitdir}/config.worktree)",
                     f"read_file({repo_git}/config)", f"read_file({repo_git}/config.worktree)"):
            self.assertIn(rule, wt_perms["deny"])

        nogit_perms = json.loads(nogit_cmd[nogit_cmd.index("--settings") + 1])["permissions"]
        self.assertEqual(nogit_perms["allow"], [])
        self.assertEqual(nogit_perms["deny"], list(antigravity.DECIDER_DENY_ACTIONS))

        # Resolving decider permissions reads .git metadata directly on disk without spawning git.
        with mock.patch.object(antigravity.subprocess, "run", side_effect=AssertionError("must not spawn subprocess")):
            self.assertEqual(antigravity.decider_permissions(str(repo)), repo_perms)
            self.assertEqual(antigravity.decider_permissions(str(sub)), wt_perms)
            self.assertEqual(antigravity.decider_permissions(str(TMP)), nogit_perms)

        sum_perms = json.loads(sum_cmd[sum_cmd.index("--settings") + 1])["permissions"]
        self.assertEqual(sum_perms, {"deny": list(antigravity.PROMPT_ONLY_DENY_ACTIONS)})
        self.assertIn("read_file(*)", sum_perms["deny"])
        self.assertIn("Do not run shell commands or modify files", json.loads(repo_in)["message"]["content"])
        self.assertIn("without calling any tools", json.loads(sum_in)["message"]["content"])

    def test_empty_success_with_denied_actions_retries_prompt_only_and_surfaces_error_when_still_denied(self):
        # 1. If both the initial call and prompt-only retry return denied/empty, surface denied actions error.
        log_both = TMP / "ask-both-denied.jsonl"
        always_denied = self._fake_agy_script(
            "always-denied",
            f"import json, sys\n"
            f"raw = sys.stdin.readline()\n"
            f"with open({str(log_both)!r}, 'a', encoding='utf-8') as f:\n"
            f"    f.write(json.dumps({{'argv': sys.argv[1:], 'stdin': raw}}) + '\\n')\n"
            f"print(json.dumps({{'event': 'result', 'result': {{'status': 'SUCCESS', 'response': '', "
            f"'denied_actions': [{{'action': 'read_file', 'display_name': 'ReadFile'}}]}}}}), flush=True)\n",
        )
        with mock.patch.object(config, "agy_command", return_value=str(always_denied)), \
                mock.patch.object(config, "refused_exe", return_value=""):
            reply, info = antigravity.ENGINE.ask("Decide", str(TMP), summary_thread="decider")
        self.assertEqual(reply, "")
        self.assertIn("denied actions", info.get("error", ""))
        seen_both = [json.loads(line) for line in log_both.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(seen_both), 2)
        retry_perms = json.loads(seen_both[1]["argv"][seen_both[1]["argv"].index("--settings") + 1])["permissions"]
        self.assertEqual(retry_perms, {"deny": list(antigravity.PROMPT_ONLY_DENY_ACTIONS)})

        # 2. If the prompt-only retry produces a response, return it cleanly.
        log_recover = TMP / "ask-recover.jsonl"
        recover_agy = self._fake_agy_script(
            "recover",
            f"import json, sys\n"
            f"raw = sys.stdin.readline()\n"
            f"argv = sys.argv[1:]\n"
            f"settings = json.loads(argv[argv.index('--settings') + 1])\n"
            f"with open({str(log_recover)!r}, 'a', encoding='utf-8') as f:\n"
            f"    f.write(json.dumps({{'argv': argv, 'stdin': raw}}) + '\\n')\n"
            f"if 'read_file(*)' not in settings['permissions'].get('deny', []):\n"
            f"    print(json.dumps({{'event': 'result', 'result': {{'status': 'SUCCESS', 'response': '', "
            f"'denied_actions': [{{'action': 'read_file', 'display_name': 'ReadFile'}}]}}}}), flush=True)\n"
            f"else:\n"
            f"    print(json.dumps({{'event': 'result', 'result': {{'status': 'SUCCESS', 'response': 'STEP: allow\\nREASON: Routine local commit.'}}}}), flush=True)\n",
        )
        with mock.patch.object(config, "agy_command", return_value=str(recover_agy)), \
                mock.patch.object(config, "refused_exe", return_value=""):
            reply2, info2 = antigravity.ENGINE.ask("Decide", str(TMP), summary_thread="decider")
        self.assertEqual((reply2, info2), ("STEP: allow\nREASON: Routine local commit.", {}))
        seen_recover = [json.loads(line) for line in log_recover.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(seen_recover), 2)
        self.assertIn("A tool call was denied by read-only policy", json.loads(seen_recover[1]["stdin"])["message"]["content"])

        # 3. Summary turns already deny all tools and do not retry on denied_actions.
        log_sum = TMP / "ask-sum-denied.jsonl"
        sum_denied = self._fake_agy_script(
            "sum-denied",
            f"import json, sys\n"
            f"sys.stdin.readline()\n"
            f"with open({str(log_sum)!r}, 'a', encoding='utf-8') as f:\n"
            f"    f.write(json.dumps({{'argv': sys.argv[1:]}}) + '\\n')\n"
            f"print(json.dumps({{'event': 'result', 'result': {{'status': 'SUCCESS', 'response': '', "
            f"'denied_actions': [{{'action': 'read_file', 'display_name': 'ReadFile'}}]}}}}), flush=True)\n",
        )
        with mock.patch.object(config, "agy_command", return_value=str(sum_denied)), \
                mock.patch.object(config, "refused_exe", return_value=""):
            sreply, sinfo = antigravity.ENGINE.ask("Summarize", str(TMP), summary_thread="T9")
        self.assertEqual(sreply, "")
        self.assertIn("denied actions", sinfo.get("error", ""))
        seen_sum = [json.loads(line) for line in log_sum.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(seen_sum), 1)


class Notices(unittest.TestCase):
    """agy's usage-limit messages (from the agy 1.5.27 binary) are the account's limit: the thread waits for the reset."""

    def test_agy_quota_messages_are_notices(self):
        for text, when in [
            ("You've reached your quota limit. Resets 2026-12-18T22:34:56Z.", "2026-12-18T22:34:56Z"),
            ("You've reached your weekly quota limit. Resets in 6 days, 23 hours.", "6 days, 23 hours"),
            ("the run ended with an error: You have exhausted your quota on this model.", "unknown time"),
            ("model gemini-4-hydrogen-high is out of quota until 3:30pm", "3:30pm"),
        ]:
            with self.subTest(text=text):
                self.assertEqual(limits.notice(text), when)
        self.assertEqual(limits.notice("I checked the quota code and raised the limit to 20."), "")

    def test_an_exact_reset_is_waited_for_exactly(self):
        now = time.mktime((2026, 12, 11, 23, 0, 0, 0, 0, -1))
        self.assertEqual(limits.until("2026-12-18T22:34:56Z", now), "2026-12-18T22:35:30Z")     # + the margin
        self.assertEqual(limits.until("2026-12-18T22:34+01:00", now), "2026-12-18T21:35:30Z")
        self.assertEqual(limits.until("6 days, 23 hours", now),
                         time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 6 * 86400 + 23 * 3600 + limits.MARGIN_SECS)))
        # one that has passed: try again later, as for any notice without a usable time
        self.assertEqual(limits.until("2020-01-01T00:00:00Z", now),
                         time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + limits.RETRY_SECS)))


if __name__ == "__main__":
    unittest.main()
