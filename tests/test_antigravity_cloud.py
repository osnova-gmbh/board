"""Remote identity and real ACP subprocess interactions, without calling a model or the user's account."""
import json
import os
import pathlib
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TEMP = tempfile.TemporaryDirectory(prefix="board-agy-cloud-test-")
TMP = pathlib.Path(TEMP.name)
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
from fixtures.continuity.stand_in import make_python_cli
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import agents, cloud, config, continuity, decisions, ownbranches, runs, store, summaries
from board.engines import antigravity_cloud, codex_cloud
from board.engines.base import RunContext
from board.runners import antigravity_cloud_runner as relay

assert config.DATA == TMP / "data"
SID = "019f0000-0000-7000-8000-000000000003"
ALIAS = "019f0000-0000-7000-8000-000000000004"


class CliSupport(unittest.TestCase):
    def probe(self, version=("1.5.30", ""), help_=("", "--remote-agent"), acp=("", "--stdio"), returncode=0):
        folder = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(dir=TMP)))
        receipt = folder / "calls.jsonl"
        script = folder / "cli.py"
        outputs = {"--version": version, "--help": help_, "acp --help": acp}
        script.write_text(f"""import json,sys
with open({str(receipt)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
out, err = {outputs!r}[" ".join(sys.argv[1:])]
print(out)
print(err, file=sys.stderr)
raise SystemExit({returncode})
""", encoding="utf-8")
        executable = make_python_cli(folder / "bin", script, name="agy")
        antigravity_cloud._supports.cache_clear()
        self.addCleanup(antigravity_cloud._supports.cache_clear)
        supported = antigravity_cloud._supports(executable, 0.0)
        self.assertEqual([json.loads(line) for line in receipt.read_text(encoding="utf-8").splitlines()],
                         [["--version"], ["--help"], ["acp", "--help"]])
        return supported

    def test_windows_help_on_stderr_with_version_on_stdout(self):
        self.assertTrue(self.probe())

    def test_all_probes_accept_either_output_stream(self):
        for stderr in (False, True):
            with self.subTest(stderr=stderr):
                def output(text, stderr=stderr):
                    return ("", text) if stderr else (text, "")
                self.assertTrue(self.probe(version=output("1.5.30"),
                                           help_=output("--remote-agent"), acp=output("--stdio")))

    def test_missing_flags_are_rejected(self):
        for stream in ("stdout", "stderr"):
            output = ("usage", "") if stream == "stdout" else ("", "usage")
            with self.subTest(stream=stream, flag="--remote-agent"):
                self.assertFalse(self.probe(help_=output))
            with self.subTest(stream=stream, flag="--stdio"):
                self.assertFalse(self.probe(acp=output))

    def test_old_or_missing_version_is_rejected(self):
        for version in ("1.5.29", "1.4.99", "unknown", ""):
            for stderr in (False, True):
                with self.subTest(version=version, stderr=stderr):
                    self.assertFalse(self.probe(version=("", version) if stderr else (version, "")))

    def test_failed_help_is_rejected_even_with_required_flags(self):
        self.assertFalse(self.probe(returncode=1))


class Placement(unittest.TestCase):
    def test_effort_without_a_model_suffix(self):
        t = {"cloudPick": "gemini-4-neon", "effort": "ultra"}
        self.assertEqual(antigravity_cloud.effort(t), "max")
        t.pop("effort")
        self.assertEqual(antigravity_cloud.effort(t), "high")

    def test_native_provider_keeps_its_local_identity_and_resumes_only_compatible_cloud_sessions(self):
        t = {"id": "T1", "engine": "antigravity", "cwd": str(TMP), "agy_sid": "local-id",
             "model": "gemini-4-neon-low", "run": "idle"}
        store.state["threads"], store.state["messages"] = {"T1": t}, []
        with mock.patch.object(antigravity_cloud, "missing", return_value=""), mock.patch.object(store, "log_decision"):
            self.assertEqual(cloud.set_cloud("T1", True, env="cloud_project"), "")
            self.assertEqual((t["cloudProvider"], cloud.model(t), cloud.env_id(t)),
                             ("antigravity", "gemini-4-neon-low", "cloud_project"))
            t.update(cloudSid=SID, cloudModel=cloud.model(t), cloudSessionEnv="cloud_project")
            self.assertEqual(cloud.session(t), SID)
            t["cloudEnv"] = "other_project"
            self.assertEqual(cloud.session(t), "")
            self.assertEqual(cloud.set_cloud("T1", False), "")
        self.assertEqual(t["agy_sid"], "local-id")
        self.assertNotIn("cloudSid", t)

    def test_plan_passes_large_text_in_a_config_and_uses_the_native_provider(self):
        t = {"engine": "antigravity", "cwd": str(TMP), "cloud": True, "model": "gemini-4-neon-low"}
        ctx = RunContext("T2", t, {"id": "M1"}, "r1", "large 雲\n" * 5000)
        with mock.patch.object(antigravity_cloud, "missing", return_value=""), \
                mock.patch.object(cloud, "handover", return_value="handover"):
            plan = antigravity_cloud.plan_run(ctx)
        cfg = json.loads(pathlib.Path(plan.args[-1]).read_text(encoding="utf-8"))
        self.assertEqual(pathlib.Path(plan.args[-2]).name, "antigravity_cloud_runner.py")
        self.assertIn(ctx.text, cfg["text"])
        self.assertIn(cloud.WAIT_RULE, cfg["text"])
        self.assertNotIn(ctx.text, plan.args)
        self.assertEqual(runs.launch_facts(plan.args)["engine"], "antigravity")
        self.assertIn("Antigravity", cloud.check_options(skill_list=["core"], engine="antigravity"))

    def test_an_outstanding_remote_turn_is_distinct_from_reported_tool_activity(self):
        activity = runs.RunActivity()
        activity.see({"type": "board.remote-request", "pending": True})
        self.assertTrue(activity.remote_pending)
        self.assertFalse(activity.tools)
        activity.see({"type": "result", "is_error": False, "result": "done"})
        self.assertFalse(activity.remote_pending)


class NativeBootstrap(unittest.TestCase):
    def setUp(self):
        self.folder = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(dir=TMP)))
        self.cfg = {"agy": "agy", "cwd": str(self.folder), "text": "actual task must never reach the terminal",
                    "stop_file": str(self.folder / "stop")}

    def terminal(self, first="esc to cancel\n? for shortcuts", trust=False):
        records = {"writes": [], "closed": False}

        class FakeTerminal:
            def __init__(self, args, cwd, env):
                records.update(args=args, cwd=cwd, env=env)
                self.lines = queue.Queue()
                self.lines.put("Do you trust the contents of this project?" if trust else first)
                (self_folder / "cloud-bootstrap.log").write_text(
                    f"Created conversation {ALIAS} (backend=BACKEND_TYPE_REMOTE_AICODE)\n"
                    "cloudproxy: starting on ACE uVM test\n", encoding="utf-8")

            def read(self, *args):
                value = self.lines.get(timeout=5)
                if value is None:
                    raise EOFError
                return value

            def write(self, text):
                records["writes"].append(text)
                if len(records["writes"]) == 2:
                    self.lines.put(f"Resume with:\r\nagy --remote-agent --conversation={SID}\r\n")

            def close(self):
                records["closed"] = True
                self.lines.put(None)

        self_folder = self.folder
        return FakeTerminal, records

    def test_exports_the_canonical_resume_id_instead_of_the_diagnostic_alias(self):
        terminal, records = self.terminal()
        with mock.patch.object(relay, "Terminal", terminal), mock.patch.object(relay.time, "sleep"):
            sid, marker = relay.bootstrap(self.cfg, {})
        self.assertEqual(sid, SID)
        self.assertNotEqual(sid, ALIAS)
        self.assertIn(marker, " ".join(records["args"]))
        self.assertNotIn(self.cfg["text"], " ".join(records["args"]))
        self.assertIn("--remote-agent", records["args"])
        self.assertNotIn("--print", records["args"])
        self.assertTrue(records["closed"])

    def test_untrusted_folders_are_never_approved_automatically(self):
        terminal, records = self.terminal(trust=True)
        # A trust dialog precedes creation: no cloud readiness line exists in this case.
        original = terminal.__init__

        def start(instance, *args):
            original(instance, *args)
            (self.folder / "cloud-bootstrap.log").write_text("", encoding="utf-8")

        with mock.patch.object(terminal, "__init__", start), mock.patch.object(relay, "Terminal", terminal):
            with self.assertRaisesRegex(RuntimeError, "folder trust"):
                relay.bootstrap(self.cfg, {})
        self.assertEqual(records["writes"], [])
        self.assertTrue(records["closed"])

    def test_first_run_onboarding_wizard_fails_fast_without_sending_input(self):
        color_screen = (
            "\x1b[?2026$p\x1b]7501;?\x07"
            "Welcome to the Antigravity CLI. You are currently not signed in.\r\n"
            "Signing in...\r\n"
            "\x1b[9AWelcome to Antigravity CLI!\r\n\x1b[K\r\n"
            "\x1b[1mChoose your color scheme:\x1b[0m\r\n  > terminal\r\n  [Next]\r\n"
        )
        terms_screen = "\x1b[2J\x1b[1mTerms of Service & Data Use\x1b[0m\r\nhttps://antigravity.google/terms\r\n"
        for label, screen in (("color-scheme", color_screen), ("terms-of-service", terms_screen)):
            with self.subTest(screen=label):
                terminal, records = self.terminal(first=screen)
                original = terminal.__init__

                def start(instance, *args, _orig=original):
                    _orig(instance, *args)
                    (self.folder / "cloud-bootstrap.log").write_text("", encoding="utf-8")

                started = time.monotonic()
                with mock.patch.object(terminal, "__init__", start), mock.patch.object(relay, "Terminal", terminal):
                    with self.assertRaisesRegex(RuntimeError, r"first-run onboarding.*onboarding\.json"):
                        relay.bootstrap(self.cfg, {})
                self.assertLess(time.monotonic() - started, 5.0)
                self.assertEqual(records["writes"], [])
                self.assertTrue(records["closed"])
                args = records["args"]
                self.assertIn("--settings", args)
                self.assertEqual(json.loads(args[args.index("--settings") + 1]), {"trustedWorkspaces": [str(self.folder)]})

    def test_real_pty_onboarding_wizard_fails_fast_and_transient_signin_does_not_false_trigger(self):
        if os.name == "nt":
            self.skipTest("POSIX PTY process test")
        argv_file = self.folder / "wizard-args.json"
        wizard_script = self.folder / "fake_agy_wizard.py"
        wizard_script.write_text(
            f"""import json, pathlib, sys, time
pathlib.Path({str(argv_file)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
sys.stdout.write("\\x1b[?25lWelcome to the Antigravity CLI. You are currently not signed in.\\r\\n")
sys.stdout.write("Signing in...\\r\\n")
sys.stdout.flush()
time.sleep(0.05)
sys.stdout.write("\\x1b[9AWelcome to Antigravity CLI!\\r\\nChoose your color scheme:\\r\\n  > terminal\\r\\n  [Next]\\r\\n")
sys.stdout.flush()
time.sleep(30)
""",
            encoding="utf-8",
        )
        cfg = {**self.cfg, "agy": make_python_cli(self.folder / "bin", wizard_script, name="agy")}
        started = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, r"first-run onboarding.*Choose your color scheme"):
            relay.bootstrap(cfg, dict(os.environ))
        self.assertLess(time.monotonic() - started, 5.0)
        args = json.loads(argv_file.read_text(encoding="utf-8"))
        self.assertEqual(json.loads(args[args.index("--settings") + 1]), {"trustedWorkspaces": [str(self.folder)]})
        self.assertIn("Choose your color scheme:", (self.folder / "cloud-bootstrap-terminal.txt").read_text(encoding="utf-8"))

        # A transient "Signing in..." banner followed by normal handshake must still succeed without false-triggering.
        ok_script = self.folder / "fake_agy_ok.py"
        ok_script.write_text(
            f"""import os, pathlib, sys, termios, time, tty
fd = sys.stdin.fileno()
old = termios.tcgetattr(fd)
tty.setraw(fd)
try:
    log_path = pathlib.Path(sys.argv[sys.argv.index("--log-file") + 1])
    sys.stdout.write("Welcome to the Antigravity CLI. You are currently not signed in.\\r\\nSigning in...\\r\\n")
    sys.stdout.flush()
    time.sleep(0.05)
    log_path.write_text("Created conversation {ALIAS} (backend=BACKEND_TYPE_REMOTE_AICODE)\\n", encoding="utf-8")
    sys.stdout.write("esc to cancel\\r\\n")
    sys.stdout.flush()
    time.sleep(0.05)
    sys.stdout.write("? for shortcuts\\r\\n")
    sys.stdout.flush()
    count = 0
    while count < 2:
        data = os.read(fd, 64)
        if not data:
            break
        count += data.count(b"\\x03")
    sys.stdout.write("Resume with:\\r\\nagy --remote-agent --conversation={SID}\\r\\n")
    sys.stdout.flush()
    time.sleep(0.1)
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, old)
""",
            encoding="utf-8",
        )
        ok_cfg = {**self.cfg, "agy": make_python_cli(self.folder / "bin-ok", ok_script, name="agy")}
        sid, _ = relay.bootstrap(ok_cfg, dict(os.environ))
        self.assertEqual(sid, SID)


class StructuredTurns(unittest.TestCase):
    def setUp(self):
        self.folder = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(dir=TMP)))
        self.cfg = {"agy": "agy", "cwd": str(self.folder), "session": SID, "environment": "", "effort": "low",
                    "model": "gemini-4-neon-low", "text": "Unicode 雲\n" * 4000, "read_only": True,
                    "stop_file": str(self.folder / "stop")}
        self.events = []

    def fake(
        self,
        mode: str = "ok",
        chunks: list[str] | None = None,
        tool_updates: list[dict[str, object]] | None = None,
    ) -> tuple[pathlib.Path, pathlib.Path]:
        script = self.folder / "acp.py"
        receipt = self.folder / "requests.jsonl"
        out_chunks = ["NEW ", "ANSWER 雲"] if chunks is None else list(chunks)
        out_tools = [] if tool_updates is None else list(tool_updates)
        script.write_text(f'''import json,os,sys
with open({str(self.folder / 'launches.jsonl')!r}, "a", encoding="utf-8") as launches:
    launches.write(json.dumps(sys.argv[1:]) + "\\n")
assert sys.argv[1:3] == ["acp", "--stdio"], sys.argv
sys.stdout.reconfigure(encoding="utf-8")
sys.stdin.reconfigure(encoding="utf-8",newline="")
receipt={str(receipt)!r}
mode={mode!r}
out_chunks={out_chunks!r}
out_tools={out_tools!r}
def send(value):
    print(json.dumps({{"jsonrpc":"2.0",**value}},ensure_ascii=False),flush=True)
def update(kind,text):
    send({{"method":"session/update","params":{{"sessionId":{SID!r},"update":{{"sessionUpdate":kind,"content":{{"type":"text","text":text}}}}}}}})
pending=None
for line in sys.stdin:
    r=json.loads(line)
    with open(receipt,"a",encoding="utf-8") as f:f.write(json.dumps(r,ensure_ascii=False)+"\\n")
    method=r.get("method")
    if method=="initialize":
        send({{"id":r["id"],"result":{{"protocolVersion":1}}}})
        with open({str(self.folder / 'keys.json')!r},"w") as f:json.dump([k for k in ("GEMINI_API_KEY","GOOGLE_API_KEY","OPENAI_API_KEY","ANTHROPIC_API_KEY") if k in os.environ],f)
    elif method=="session/load":
        update("agent_message_chunk","OLD ANSWER MUST NOT BE REPLAYED")
        send({{"id":r["id"],"result":{{"configOptions":[{{"id":"thought_level"}}]}}}})
    elif method in ("session/set_config_option","session/set_mode"):
        send({{"id":r["id"],"result":{{}}}})
    elif method=="session/prompt":
        pending=r["id"]
        if mode=="deny":
            send({{"id":1000,"method":"session/request_permission","params":{{"options":[{{"optionId":"yes","kind":"allow_once"}},{{"optionId":"no","kind":"reject_once"}}]}}}})
        elif mode=="fail":
            send({{"id":pending,"error":{{"code":-1,"message":"cloud unavailable"}}}})
        elif mode=="stop":
            update("agent_message_chunk",out_chunks[0])
        else:
            for tool_ev in out_tools:
                send({{"method":"session/update","params":{{"sessionId":{SID!r},"update":tool_ev}}}})
            for chunk in out_chunks:
                update("agent_message_chunk",chunk)
            send({{"id":pending,"result":{{"stopReason":"end_turn","usage":{{"inputTokens":7,"outputTokens":3}}}}}})
    elif method=="session/cancel":
        send({{"id":pending,"result":{{"stopReason":"cancelled"}}}})
    elif r.get("id")==1000:
        send({{"id":pending,"result":{{"stopReason":"end_turn"}}}})
''', encoding="utf-8")
        return script, receipt

    def run_fake(
        self,
        mode: str = "ok",
        on_emit: object = None,
        chunks: list[str] | None = None,
        tool_updates: list[dict[str, object]] | None = None,
    ) -> tuple[int, list[dict[str, object]]]:
        script, receipt = self.fake(mode, chunks=chunks, tool_updates=tool_updates)
        launches = self.folder / "launches.jsonl"
        before = len(launches.read_text(encoding="utf-8").splitlines()) if launches.exists() else 0
        self.cfg["agy"] = make_python_cli(self.folder / "bin", script, name="agy")
        config_path = self.folder / "runner.json"
        config_path.write_text(json.dumps(self.cfg), encoding="utf-8")
        lines = queue.Queue()
        with (self.folder / "runner-errors.log").open("w", encoding="utf-8") as errors, subprocess.Popen(
                [sys.executable, "-I", str(HERE / "board" / "runners" / "antigravity_cloud_runner.py"), str(config_path)],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors, text=True, encoding="utf-8") as proc:
            def read():
                for line in proc.stdout:
                    lines.put(line)
                lines.put(None)
            reader = threading.Thread(target=read)
            reader.start()
            try:
                while True:
                    line = lines.get(timeout=60)
                    if line is None:
                        break
                    event = json.loads(line)
                    self.events.append(event)
                    if callable(on_emit):
                        on_emit(event)
                result = proc.wait(timeout=10)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                reader.join(timeout=5)
                self.assertFalse(reader.is_alive(), "runner output reader leaked")
                proc.stdout.close()
        self.assertEqual(len(launches.read_text(encoding="utf-8").splitlines()), before + 1)
        requests = [json.loads(line) for line in receipt.read_text(encoding="utf-8").splitlines()]
        return result, requests

    def test_exact_input_and_subscription_auth_with_history_excluded_from_the_final_answer(self):
        with mock.patch.dict(os.environ, {k: "must-not-reach-child" for k in (
                "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")}):
            result, requests = self.run_fake()
        self.assertEqual(result, 0)
        prompt = next(r for r in requests if r.get("method") == "session/prompt")
        self.assertEqual(prompt["params"]["prompt"][0]["text"], self.cfg["text"])
        self.assertFalse(any(r.get("method") == "session/new" for r in requests))
        self.assertEqual(next(e["result"] for e in self.events if e.get("type") == "result"), "NEW ANSWER 雲")
        self.assertEqual(json.loads((self.folder / "keys.json").read_text()), [])
        self.assertEqual(self.events[0]["session"], SID)
        self.assertFalse(any(e.get("type") in ("board.session", "thread.started") for e in self.events))

    def test_stop_waits_for_native_cancellation_and_does_not_report_completion(self):
        def stop_after_output(event):
            if event.get("type") == "assistant":
                pathlib.Path(self.cfg["stop_file"]).write_text("stop", encoding="utf-8")
        result, requests = self.run_fake("stop", stop_after_output)
        self.assertEqual(result, 0)
        self.assertTrue(any(r.get("method") == "session/cancel" for r in requests))
        self.assertTrue(self.events[-1]["remote_cancel_confirmed"])
        self.assertFalse(any(e.get("type") == "result" for e in self.events))

    def test_permission_requests_are_declined_instead_of_autoapproved(self):
        result, _ = self.run_fake("deny")
        self.assertEqual(result, 1)
        self.assertIn("requested permission", self.events[-1]["result"])
        receipt = [json.loads(s) for s in (self.folder / "requests.jsonl").read_text().splitlines()]
        reply = next(r for r in receipt if r.get("id") == 1000)
        self.assertEqual(reply["result"]["outcome"], {"outcome": "selected", "optionId": "no"})

    def test_a_submission_error_never_retries_or_changes_to_local_execution(self):
        result, requests = self.run_fake("fail")
        self.assertEqual(result, 1)
        self.assertIn("cloud unavailable", self.events[-1]["result"])
        self.assertEqual(sum(r.get("method") == "session/prompt" for r in requests), 1)

    def test_acp_individual_quota_chunks_trigger_cloud_failover_with_is_error_false(self) -> None:
        fixtures_dir = HERE / "tests" / "fixtures" / "continuity"
        standalone = json.loads((fixtures_dir / "antigravity-limit-individual.json").read_text(encoding="utf-8"))["text"]
        trailing = json.loads((fixtures_dir / "antigravity-limit-individual-trailing.json").read_text(encoding="utf-8"))["text"]
        self.assertGreater(len(trailing), continuity.MAX_TEXT)
        banner_idx = trailing.index("\n\u26a0")
        cases: list[tuple[str, list[str], str]] = [
            ("standalone", [standalone], standalone),
            ("trailing-beyond-max-text", [trailing[:banner_idx], trailing[banner_idx:]], trailing),
        ]
        for idx, (label, chunks, expected_text) in enumerate(cases):
            with self.subTest(case=label):
                self.events.clear()
                rc, _ = self.run_fake(chunks=chunks)
                self.assertEqual(rc, 0)
                result_ev = next(e for e in self.events if e.get("type") == "result")
                self.assertFalse(result_ev["is_error"])
                self.assertEqual(result_ev["result"], expected_text)
                lines = [json.dumps(e, ensure_ascii=False) for e in self.events]
                tid = f"TA{idx}"
                store.state["threads"], store.state["messages"], store.state["accounts"] = {}, [], {}
                t = {
                    "title": "Antigravity ACP failover", "goal": "Continue work", "cwd": str(self.folder),
                    "engine": "antigravity", "cloud": True, "cloudProvider": "antigravity",
                    "cloudSid": SID, "cloudPick": "gemini-4-neon-low", "status": "working",
                    "run": "running", "options": [],
                }
                store.state["threads"][tid] = t
                msg = {
                    "id": f"m{idx}", "thread": tid, "text": "Continue work",
                    "at": store.now(), "state": "running", "startedAt": store.now(),
                }
                store.state["messages"].append(msg)
                log = self.folder / f"{tid}-run.jsonl"
                log.write_text("\n".join(lines) + "\n", encoding="utf-8")
                t["log"] = str(log)
                store.procs[tid] = object()
                started: list[tuple[str, str]] = []
                cont_cfg = {"enabled": True, "order": {"work": ["antigravity", "codex", "claude", "pi"]},
                            "wait_minutes": 0, "return": "stay"}
                with mock.patch.object(config, "SETTINGS_FILE", self.folder / "no-board-settings.json"), \
                        mock.patch.object(config, "setting", side_effect=lambda k, d=None, _c=cont_cfg: _c if k == "continuity" else d), \
                        mock.patch.object(codex_cloud, "missing", return_value=""), \
                        mock.patch.object(antigravity_cloud, "missing", return_value=""), \
                        mock.patch.object(agents, "engine_missing", return_value=""), \
                        mock.patch.object(ownbranches, "of", return_value=frozenset({"feat/agy-acp-quota"})), \
                        mock.patch.object(decisions, "decide_next"), \
                        mock.patch.object(summaries, "summarize"), \
                        mock.patch.object(runs, "start_run", side_effect=lambda rt, m, _s=started: _s.append((rt, m["id"]))), \
                        mock.patch.object(runs, "tail", return_value=iter(lines)):
                    runs.read_run(tid, msg, 0, log)
                self.assertTrue(t["cloud"])
                self.assertEqual((t["engine"], t["cloudProvider"]), ("codex", "codex"))
                self.assertNotIn("cloudSid", t)
                self.assertNotIn("cloudPick", t)
                self.assertTrue(continuity.is_out("antigravity"))
                self.assertFalse(continuity.is_out("claude"))
                self.assertEqual(t["movedFrom"]["branch"], "feat/agy-acp-quota")
                self.assertTrue(t["movedFrom"]["cloud"])
                self.assertEqual(started, [(tid, msg["id"])])
        # With only paid pi left in continuity.order, the real ACP is_error=False quota stream holds instead of falling back
        self.events.clear()
        rc, _ = self.run_fake(chunks=[trailing[:banner_idx], trailing[banner_idx:]])
        self.assertEqual(rc, 0)
        lines = [json.dumps(e, ensure_ascii=False) for e in self.events]
        store.state["threads"], store.state["messages"], store.state["accounts"] = {}, [], {}
        t_hold = {
            "title": "Antigravity ACP hold", "goal": "Wait for reset", "cwd": str(self.folder),
            "engine": "antigravity", "cloud": True, "cloudProvider": "antigravity",
            "cloudSid": SID, "status": "working", "run": "running", "options": [],
        }
        store.state["threads"]["TH"] = t_hold
        msg_hold = {"id": "mh", "thread": "TH", "text": "Continue", "at": store.now(), "state": "running", "startedAt": store.now()}
        store.state["messages"].append(msg_hold)
        log_hold = self.folder / "TH-run.jsonl"
        log_hold.write_text("\n".join(lines) + "\n", encoding="utf-8")
        t_hold["log"] = str(log_hold)
        store.procs["TH"] = object()
        started_hold: list[tuple[str, str]] = []
        pi_only = {"enabled": True, "order": {"work": ["antigravity", "pi"]}, "wait_minutes": 0, "return": "stay"}
        with mock.patch.object(config, "SETTINGS_FILE", self.folder / "no-board-settings.json"), \
                mock.patch.object(config, "setting", side_effect=lambda k, d=None, _c=pi_only: _c if k == "continuity" else d), \
                mock.patch.object(antigravity_cloud, "missing", return_value=""), \
                mock.patch.object(agents, "engine_missing", return_value=""), \
                mock.patch.object(decisions, "decide_next"), \
                mock.patch.object(summaries, "summarize"), \
                mock.patch.object(runs, "start_run", side_effect=lambda rt, m: started_hold.append((rt, m["id"]))), \
                mock.patch.object(runs, "tail", return_value=iter(lines)):
            runs.read_run("TH", msg_hold, 0, log_hold)
        self.assertTrue(t_hold["cloud"])
        self.assertEqual((t_hold["engine"], t_hold["cloudProvider"], t_hold["cloudSid"]), ("antigravity", "antigravity", SID))
        self.assertIn("limit", t_hold)
        self.assertTrue(continuity.is_out("antigravity"))
        self.assertEqual(started_hold, [])

    def test_tool_result_is_error_semantics_and_strict_push_ownership(self) -> None:
        repo_dir = self.folder / "repo"
        repo_dir.mkdir()
        subprocess.run(["git", *config.GIT_SAFE, "init", str(repo_dir)], check=True, capture_output=True)
        subprocess.run(
            ["git", *config.GIT_SAFE, "-C", str(repo_dir), "remote", "add", "origin", "https://github.com/osnova-gmbh/board.git"],
            check=True, capture_output=True,
        )
        self.cfg["cwd"] = str(repo_dir)
        tool_updates: list[dict[str, object]] = [
            {"sessionUpdate": "tool_call", "toolCallId": "call-ok", "status": "in_progress",
             "rawInput": {"CommandLine": "git push -u origin feat-agy-ok"}},
            {"sessionUpdate": "tool_call_update", "toolCallId": "call-ok", "status": "completed",
             "rawOutput": {"exitCode": 0}},
            {"sessionUpdate": "tool_call", "toolCallId": "call-unknown", "status": "in_progress",
             "rawInput": {"CommandLine": "git push -u origin feat-agy-unknown"}},
            {"sessionUpdate": "tool_call_update", "toolCallId": "call-unknown", "status": "completed"},
            {"sessionUpdate": "tool_call", "toolCallId": "call-fail", "status": "in_progress",
             "rawInput": {"CommandLine": "git push -u origin feat-agy-fail"}},
            {"sessionUpdate": "tool_call_update", "toolCallId": "call-fail", "status": "failed"},
        ]
        rc, _ = self.run_fake(tool_updates=tool_updates)
        self.assertEqual(rc, 0)

        # Verify emitted tool_result events carry explicit boolean is_error values.
        results: dict[str, dict[str, object]] = {}
        for ev in self.events:
            if ev.get("type") != "user":
                continue
            msg = ev.get("message")
            blocks = msg.get("content") if isinstance(msg, dict) else []
            for block in blocks if isinstance(blocks, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    results[str(block.get("tool_use_id") or "")] = block
        self.assertIn("call-ok", results)
        self.assertIn("call-fail", results)
        self.assertIs(results["call-ok"].get("is_error"), False)
        self.assertIs(results["call-unknown"].get("is_error"), True)
        self.assertIs(results["call-fail"].get("is_error"), True)

        # Persist the exact runner log and launch binding, then run ownbranches.py unmodified.
        tid, run_id = "T_OWN_AGY", "r_own_agy"
        own_cfg = ownbranches.config
        own_cfg.LOGS.mkdir(parents=True, exist_ok=True)
        own_cfg.DATA.mkdir(parents=True, exist_ok=True)
        log = own_cfg.LOGS / f"{tid}-{run_id}.jsonl"
        log.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in self.events) + "\n", encoding="utf-8")
        usage = own_cfg.DATA / "usage.jsonl"
        with usage.open("a", encoding="utf-8") as out:
            out.write(json.dumps({"ev": "start", "thread": tid, "run": run_id,
                                  "repo": "osnova-gmbh/board", "cwd": str(repo_dir)}) + "\n")

        proof_ok = ownbranches.saved_push_evidence(tid, "osnova-gmbh/board", "feat-agy-ok")
        self.assertEqual(proof_ok.get("basis"), "successful-origin-push")
        self.assertEqual(proof_ok.get("tool_id"), "call-ok")
        self.assertEqual(ownbranches.saved_push_evidence(tid, "osnova-gmbh/board", "feat-agy-fail"), {})
        self.assertEqual(ownbranches.saved_push_evidence(tid, "osnova-gmbh/board", "feat-agy-unknown"), {})

        thread = {"cloud": True, "cloudProvider": "antigravity", "cwd": str(repo_dir)}
        # A command alone lacks the GitHub push and time binding required for a PR.
        self.assertFalse(ownbranches.verify_cloud(
            tid, thread, "osnova-gmbh/board", 888,
            {"headRefName": "feat-agy-ok", "headRefOid": "a" * 40, "isCrossRepository": False}, "",
        ))
        self.assertFalse(ownbranches.verify_cloud(
            tid, thread, "osnova-gmbh/board", 888,
            {"headRefName": "feat-agy-fail", "headRefOid": "b" * 40, "isCrossRepository": False}, "",
        ))

        # Preserve strictness in ownbranches.py: a tool_result omitting is_error must STILL be rejected.
        tid_strict, run_strict = "T_OWN_STRICT", "r_own_strict"
        strict_log = own_cfg.LOGS / f"{tid_strict}-{run_strict}.jsonl"
        strict_events = [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "call-missing", "name": "Bash",
                 "input": {"command": "git push -u origin feat-missing-flag"}}
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "call-missing"}
            ]}},
        ]
        strict_log.write_text("\n".join(json.dumps(e) for e in strict_events) + "\n", encoding="utf-8")
        with usage.open("a", encoding="utf-8") as out:
            out.write(json.dumps({"ev": "start", "thread": tid_strict, "run": run_strict,
                                  "repo": "osnova-gmbh/board", "cwd": str(repo_dir)}) + "\n")
        self.assertEqual(ownbranches.saved_push_evidence(tid_strict, "osnova-gmbh/board", "feat-missing-flag"), {})


    def test_a_completed_command_with_a_failing_exit_code_is_not_a_successful_push(self) -> None:
        tool_updates: list[dict[str, object]] = [
            {"sessionUpdate": "tool_call", "toolCallId": "call-rejected", "status": "in_progress",
             "rawInput": {"CommandLine": "git push -u origin feat-agy-rejected"}},
            {"sessionUpdate": "tool_call_update", "toolCallId": "call-rejected", "status": "completed",
             "rawOutput": {"exitCode": 1, "output": "! [remote rejected]"}},
            {"sessionUpdate": "tool_call", "toolCallId": "call-pushed", "status": "in_progress",
             "rawInput": {"CommandLine": "git push -u origin feat-agy-pushed"}},
            {"sessionUpdate": "tool_call_update", "toolCallId": "call-pushed", "status": "completed",
             "rawOutput": {"exitCode": 0}},
        ]
        rc, _ = self.run_fake(tool_updates=tool_updates)
        self.assertEqual(rc, 0)
        results = {block["tool_use_id"]: block["is_error"] for ev in self.events if ev.get("type") == "user"
                   for block in ev["message"]["content"] if block.get("type") == "tool_result"}
        self.assertEqual(results, {"call-rejected": True, "call-pushed": False})

if __name__ == "__main__":
    unittest.main()
