"""A step the board approves (the policy, or a go-ahead in force) reaches Claude Code as an explicit "allow" from the
command hook, so its own auto-mode safety check does not second-guess it; and what that check refuses anyway is a
decision on record that the orchestrator sees. No engine and no command is ever run: the hook is a process fed JSON,
the board a stand-in server or the board's own functions on a throwaway data folder.
Run:  python -I tests\\test_hook_allows_go_aheads.py
"""
import http.server
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
from typing import ClassVar

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-hook-allows-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import agents, classifier, config, decisions, grants, permissions, policy, store

assert config.DATA == TMP, "tests must never touch the real data folder"
HOOK = HERE / "board" / "gates" / "policy_hook.py"
PROD = "az containerapp update -n invoice-processor -g rg --image registry.example/app:2"
HANDS_OFF = {"preset": "hands-off", "production_names": ["invoice processor"]}


class FakeBoard(http.server.BaseHTTPRequestHandler):
    answer: ClassVar[dict] = {"allow": False}
    seen: ClassVar[list] = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        FakeBoard.seen.append((self.path, body))
        data = json.dumps(FakeBoard.answer).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


class HookAsksTheBoard(unittest.TestCase):
    def setUp(self):
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeBoard)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        FakeBoard.seen = []
        self.policy = TMP / "hook-policy.json"
        self.policy.write_text(json.dumps(HANDS_OFF), encoding="utf-8")

    def hook(self, command, answer, port=None, ids=True):
        FakeBoard.answer = answer
        port = port or self.server.server_address[1]
        args = ["--board-home", str(HERE), "--board-port", str(port)] + (["--board-thread", "T1", "--board-run", "r1"] if ids else [])
        event = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(TMP)})
        got = subprocess.run([sys.executable, "-I", str(HOOK), *args], input=event, capture_output=True, text=True,
                             env=dict(os.environ, BOARD_POLICY=str(self.policy)), timeout=60)
        return json.loads(got.stdout)["hookSpecificOutput"] if got.stdout.strip() else None

    def test_a_step_the_board_approves_is_an_explicit_allow(self):
        out = self.hook(PROD, {"allow": True, "why": "it has a go-ahead: changing production"})
        self.assertEqual(out["permissionDecision"], "allow")
        self.assertIn("go-ahead", out["permissionDecisionReason"])
        path, body = FakeBoard.seen[0]
        self.assertEqual(body["cwd"], str(TMP))
        self.assertEqual((path, body["thread"], body["run"], body["tool"], body["input"]["command"]), ("/api/perm/peek", "T1", "r1", "Bash", PROD))

    def test_every_local_gate_preserves_run_and_execution_cwd_in_peek(self):
        FakeBoard.answer = {"allow": True, "why": "approved for this run"}
        cwd = "C:\\cogit\\cogit-core\\cogit-foundation"
        for engine, flag, event in [
            ("pi", "", {"tool": "bash", "input": {"command": PROD}, "cwd": cwd}),
            ("agy", "--agy", {"toolCall": {"name": "run_command", "args": {"CommandLine": PROD, "Cwd": cwd}},
                                "cwd": "C:/other"}),
            ("codex", "--codex", {"tool_name": "exec_command", "tool_input": {"cmd": PROD, "workdir": cwd},
                                    "cwd": "C:/other"}),
        ]:
            with self.subTest(engine=engine):
                spec = json.loads(agents.pi_gate("T1", "r1")["BOARD_PI_GATE"])
                spec["rules"]["port"] = self.server.server_address[1]
                got = subprocess.run([*spec["argv"], *([flag] if flag else [])], input=json.dumps(event),
                                     capture_output=True, text=True, timeout=60,
                                     env=dict(os.environ, BOARD_POLICY=str(self.policy), BOARD_PI_GATE=json.dumps(spec),
                                              BOARD_THREAD="stale-thread", BOARD_RUN="stale-run"))
                self.assertEqual(got.returncode, 0, got.stderr)
                expected = {"pi": '{"block": false}', "agy": '{"decision": "auto_approve"}', "codex": ''}[engine]
                self.assertEqual(got.stdout.strip(), expected, got.stderr)
                path, body = FakeBoard.seen[-1]
                self.assertEqual((path, body["thread"], body["run"], body["cwd"], body["input"]["command"]),
                                 ("/api/perm/peek", "T1", "r1", cwd, PROD))

    def test_a_step_the_board_does_not_approve_still_goes_to_the_board_as_a_question(self):
        self.assertEqual(self.hook(PROD, {"allow": False})["permissionDecision"], "ask")

    def test_a_board_that_does_not_answer_changes_nothing(self):
        dead = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeBoard)
        port = dead.server_address[1]
        dead.server_close()
        self.assertEqual(self.hook(PROD, {"allow": True}, port=port)["permissionDecision"], "ask")

    def test_without_the_thread_and_run_the_board_is_not_asked(self):
        self.assertEqual(self.hook(PROD, {"allow": True}, ids=False)["permissionDecision"], "ask")
        self.assertEqual(FakeBoard.seen, [])

    def test_a_command_nobody_decides_is_not_asked_about(self):
        self.assertIsNone(self.hook("ls -la", {"allow": True}))
        self.assertEqual(FakeBoard.seen, [])


class BoardAnswersTheLook(unittest.TestCase):
    def setUp(self):
        policy.FORCED = dict(HANDS_OFF)
        store.state.clear()
        store.state.update({"threads": {"T1": {"id": "T1", "title": "demo", "goal": "g", "cwd": str(TMP), "driver": "board",
                                               "status": "need", "run": "running", "options": [], "runId": "r1"}},
                            "messages": [], "permissions": []})
        self.t = store.state["threads"]["T1"]
        self.addCleanup(setattr, policy, "FORCED", None)

    def look(self, command):
        return permissions.peek({"thread": "T1", "run": "r1", "tool": "Bash", "input": {"command": command}, "at": store.now()})

    def test_no_go_ahead_means_no_allow_and_nothing_is_booked(self):
        self.assertEqual(self.look(PROD), {"allow": False})
        self.assertEqual(store.state["permissions"], [])

    def test_the_users_go_ahead_is_booked_as_an_allowed_step_and_used(self):
        grants.user_spoke(self.t, "Deploy the fix to production now.")
        got = self.look(PROD)
        self.assertTrue(got["allow"], got)
        (card,) = store.state["permissions"]
        self.assertEqual((card["state"], card["by"], card["auto"], card["hook"]), ("allowed", "policy", True, True))
        self.assertEqual(card["policy"]["classes"], ["production"])
        self.assertEqual(self.t["goAheads"]["user"]["production"]["used"], "r1")     # the yes is this run's now

    def test_the_orchestrators_go_ahead_counts_for_its_own_kinds_of_step(self):
        grants.orchestrator_sent(self.t, "m1", ["merge-pr"])
        grants.run_started(self.t, {"id": "m1"}, "r1")
        self.assertTrue(self.look("gh pr merge 12 --merge")["allow"])

    def test_only_supported_tools_and_never_another_threads_state(self):
        self.assertEqual(permissions.peek({"thread": "T1", "run": "r1", "tool": "Read", "input": {"file_path": "x"}}), {"allow": False})
        self.assertEqual(permissions.peek({"thread": "T9", "run": "r1", "tool": "Bash", "input": {"command": "ls"}}), {"allow": False})

    def test_a_run_that_is_not_the_current_one_gets_no_yes(self):
        grants.user_spoke(self.t, "Deploy the fix to production now.")
        got = permissions.peek({"thread": "T1", "run": "old-run", "tool": "Bash", "input": {"command": PROD}})
        self.assertEqual(got, {"allow": False})


class TheSafetyCheckIsTold(unittest.TestCase):
    def test_the_go_aheads_in_force_are_in_its_environment(self):
        policy.FORCED = dict(HANDS_OFF)
        self.addCleanup(setattr, policy, "FORCED", None)
        t = {"id": "T1", "runId": "r1", "goAheads": {"user": {"production": {"at": store.now(), "why": "your message: restart it"}}}}
        s = json.loads(agents.claude_settings(cwd=str(TMP), tid="T1", run="r1", go_aheads=grants.describe(t)))
        env = " ".join(s["autoMode"]["environment"])
        self.assertIn("the user has approved", env)
        self.assertIn("changing production", env)
        args = s["hooks"]["PreToolUse"][0]["hooks"][0]["args"]
        self.assertEqual((args[args.index("--board-thread") + 1], args[args.index("--board-run") + 1]), ("T1", "r1"))
        plain = json.loads(agents.claude_settings(cwd=str(TMP)))
        self.assertNotIn("--board-thread", plain["hooks"]["PreToolUse"][0]["hooks"][0]["args"])
        self.assertNotIn("the user has approved", " ".join(plain.get("autoMode", {}).get("environment", [])))


class ClassifierRefusals(unittest.TestCase):
    """The stream of a real board run (permission bridge on): the refusal comes as the tool's error text, no system event."""
    TEXT = ("Permission for this action was denied by the Claude Code auto mode classifier. Reason: [Destructive or Unwanted "
            "Actions]. If you have other tasks that don't depend on this action, continue working on those. IMPORTANT: ...")
    STREAM: ClassVar[list] = [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "tu1", "name": "Bash",
                                                       "input": {"command": "git push --force origin main"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tu1", "is_error": True, "content": TEXT}]}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "tu2", "name": "Bash", "input": {"command": "ls"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tu2", "content": TEXT, "is_error": False}]}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "tu3", "name": "Bash",
                                                       "input": {"command": "npm publish"}}]}},      # the board's own no
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tu3", "is_error": True,
                                                  "content": "The orchestrator said no to this step: not now."}]}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "tu4", "name": "WebFetch",
                                                       "input": {"url": "https://example.org/docs"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tu4", "is_error": True,
                                                  "content": [{"type": "text", "text": TEXT.replace("Destructive or Unwanted Actions",
                                                                                                    "Unsanctioned Communication")}]}]}},
    ]

    def setUp(self):
        policy.FORCED = dict(HANDS_OFF)
        self.addCleanup(setattr, policy, "FORCED", None)
        store.state.clear()
        store.state.update({"threads": {"T1": {"id": "T1", "cwd": str(TMP)}}, "messages": [], "permissions": []})
        if store.DECISIONS_LOG.exists():
            store.DECISIONS_LOG.unlink()

    def seen(self, events=None):
        seen = classifier.Seen()
        for ev in events or self.STREAM:
            classifier.see(ev, seen)
        return seen

    def test_a_refusal_in_the_tool_result_is_a_decision_the_board_sees(self):
        seen = self.seen()
        self.assertEqual(seen.refused, {"tu1": "[Destructive or Unwanted Actions]", "tu4": "[Unsanctioned Communication]"},
                         "the classifier's text counts (a string or a list of text blocks), the board's own no does not")
        self.assertEqual(classifier.record("T1", "r1", seen, None), 2, "no result event is needed: the stream has the steps")
        rows = [json.loads(x) for x in store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(r["decision"], r["thread"], r["source"], r["tool"]) for r in rows],
                         [("classifier-denied", "T1", "classifier", "Bash"), ("classifier-denied", "T1", "classifier", "WebFetch")])
        self.assertIn("git push --force", rows[0]["step"])
        self.assertIn("Destructive", rows[0]["why"])
        self.assertIn("https://example.org/docs", rows[1]["step"])

    def test_the_result_events_denials_give_a_step_the_stream_did_not(self):
        seen = self.seen([self.STREAM[1]])                              # only the result text: the tool call was not seen
        denials = [{"tool_name": "Bash", "tool_use_id": "tu1", "tool_input": {"command": "git push --force origin main"}}]
        self.assertEqual(classifier.record("T1", "r1", seen, denials), 1)
        self.assertIn("git push --force", store.state["threads"]["T1"]["classifierDenied"]["steps"][0]["step"])
        classifier.record("T1", "r1", self.seen([self.STREAM[1]]), None)
        self.assertIn("not in the stream", store.state["threads"]["T1"]["classifierDenied"]["steps"][0]["step"])

    def test_the_system_event_of_a_run_without_the_bridge_counts_too(self):
        seen = classifier.Seen()
        event = {"type": "system", "subtype": "permission_denied", "tool_name": "Bash", "tool_use_id": "tu9",
                 "decision_reason_type": "classifier", "decision_reason": "[Sensitive Information Leakage]"}
        classifier.see(event, seen)
        classifier.see({**event, "decision_reason_type": "hook", "tool_use_id": "tu8"}, seen)       # the board's own hook: no
        self.assertEqual(seen.refused, {"tu9": "[Sensitive Information Leakage]"})

    def test_the_orchestrator_is_told_and_the_notes_go_with_the_next_run(self):
        classifier.record("T1", "r1", self.seen(), None)
        text = "\n".join(classifier.lines(store.state["threads"]["T1"]))
        self.assertIn("SAFETY CHECK REFUSED", text)
        self.assertIn("git push --force origin main", text)
        self.assertIn("never send the agent to the same command again unchanged", text.lower())
        self.assertIn("the user's to approve", text)                     # what the board's own policy says about it
        self.assertIn("SAFETY CHECK REFUSED", "\n".join(decisions.classifier.lines(store.state["threads"]["T1"])))
        classifier.record("T1", "r2", classifier.Seen(), [])             # the next run was not refused
        self.assertEqual(classifier.lines(store.state["threads"]["T1"]), [])
        t = store.state["threads"]["T1"]
        self.assertIn("git push --force", "\n".join(classifier.earlier(t, "history")))
        decisions.grants.user_spoke(t, "Here is the revised plan")
        self.assertEqual(classifier.earlier(t, "history"), [])

    def test_a_run_read_by_the_board_records_its_refusals(self):
        # runs._read_run takes each stream event through classifier.see and, at the result, classifier.record
        import inspect
        from board import runs
        src = inspect.getsource(runs._read_run)
        self.assertIn("classifier.Seen()", src)
        self.assertIn("classifier.see(ev, refused)", src)
        self.assertIn("classifier.record(tid, run_id, refused", src)


if __name__ == "__main__":
    unittest.main()
