"""The board names the agent that asks, and a question it has taken is never reported as refused.
  - a thread's own run, and the orchestrator's main and intake runs, asked over HTTP from a real child process of a
    real spawned run (runs.spawn: marked, in a job of its own on Windows): the board names each
  - the orchestrator's intake run is known from the moment its process exists, before its ledger line is written
  - a question the bridge sends again (the reply never reached it) is taken, not refused, and is decided once
  - a refusal in the log says which check failed: the run is not the current one, or the asking process is not the agent
Run:  python -I -m pytest tests/test_caller_check.py
"""
import hashlib
import json
import os
import pathlib
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-caller-check-test-"))
_s = socket.socket()
_s.bind(("127.0.0.1", 0))
PORT = _s.getsockname()[1]
_s.close()
os.environ["BOARD_DATA"] = str(TMP)
os.environ["BOARD_PORT"] = str(PORT)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA and port
from board import app, config, intake, peers, runs, store, usage, web
assert config.DATA == TMP and config.PORT == PORT, "tests must never touch the real board"
del os.environ["BOARD_PORT"]      # the board has read it: other test files in this run must not inherit it

SUPPORTED = sys.platform == "win32" or sys.platform.startswith("linux")

# the stand-in agent: starts a grandchild (as an agent's shell starts its tools), which asks the board and prints the answer
AGENT = "import subprocess, sys\nsubprocess.run([sys.executable, '-I', sys.argv[1], *sys.argv[2:]])\n"
CHILD = r"""
import hashlib, http.client, json, sys
port, path, thread, run, rid = sys.argv[1:6]
body = {"thread": thread, "run": run, "tool": "Bash", "input": {"command": "echo hi"}}
if path == "/api/perm/ask":
    body.update(id=rid, at="2026-12-13T00:00:00Z", proof_sha256=hashlib.sha256(b"secret").hexdigest())
out = []
for _ in range(2 if path == "/api/perm/ask" else 1):          # a question sent twice: the bridge's retry
    c = http.client.HTTPConnection("127.0.0.1", int(port), timeout=10)
    c.request("POST", path, body=json.dumps(body), headers={"Host": "127.0.0.1:" + port, "Origin": "http://127.0.0.1:" + port,
                                                          "Content-Type": "application/json"})
    r = c.getresponse()
    out.append([r.status, r.read().decode()[:160]])
print(json.dumps(out), flush=True)
"""


def start_agent(name, *args):
    """A run the way the board starts one; its grandchild runs CHILD with args. Returns (process, log file)."""
    (TMP / "agent.py").write_text(AGENT, encoding="utf-8")
    (TMP / "child.py").write_text(CHILD, encoding="utf-8")
    log = TMP / f"{name}.jsonl"
    p = runs.spawn([sys.executable, "-I", str(TMP / "agent.py"), str(TMP / "child.py"), str(PORT), *args], str(TMP), log,
                   dict(os.environ))
    return p, log


def answers(p, log):
    p.wait(60)
    return json.loads(log.read_text(encoding="utf-8").strip().splitlines()[-1])


class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = app.Server(("127.0.0.1", PORT), web.H)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.logged = []
        cls.patches = [mock.patch.object(store, "save_and_push"),
                       mock.patch.object(store, "log_decision", side_effect=cls.logged.append)]
        for p in cls.patches:
            p.start()

    @classmethod
    def tearDownClass(cls):
        for p in cls.patches:
            p.stop()
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        store.state["threads"], store.state["messages"], store.state["permissions"] = {}, [], []
        store.procs.clear()
        self.logged.clear()


@unittest.skipUnless(SUPPORTED, "the board can look up its callers on Windows and Linux only")
class TheBoardNamesItsAgents(Server):
    def test_a_threads_own_run_is_named_and_a_question_sent_twice_is_taken_both_times(self):
        p, log = start_agent("T9-r1", "/api/perm/ask", "T9", "r1234567", "aa11bb22cc33")
        store.procs["T9"] = p
        store.state["threads"]["T9"] = {"run": "running", "runId": "r1234567", "pid": p.pid, "status": "working",
                                        "pidStarted": peers.started(p.pid), "cwd": str(TMP)}
        got = answers(p, log)
        self.assertEqual([g[0] for g in got], [200, 200], got)
        self.assertEqual([r["id"] for r in store.state["permissions"]], ["aa11bb22cc33"], "decided once")
        self.assertEqual([e for e in self.logged if e.get("decision") == "agent-refused"], [])

    def test_a_threads_run_is_named_after_a_restart_by_what_the_board_kept_of_it(self):
        # no process object (the board started again and found the run going): its recorded pid and start time say it
        p, log = start_agent("T9-r2", "/api/perm/peek", "T9", "r1234567", "-")
        store.state["threads"]["T9"] = {"run": "running", "runId": "r1234567", "pid": p.pid, "status": "working",
                                        "pidStarted": peers.started(p.pid), "cwd": str(TMP)}
        self.assertEqual(answers(p, log)[0][0], 200)

    def test_the_orchestrators_main_run_is_named(self):
        p, log = start_agent("ORCH-m1", "/api/perm/peek", "ORCH", "main1", "-")
        store.procs["ORCH"] = p
        store.state["threads"]["ORCH"] = {"run": "running", "runId": "main1", "pid": p.pid, "status": "working",
                                          "pidStarted": peers.started(p.pid), "cwd": str(TMP)}
        self.assertEqual(answers(p, log)[0][0], 200)

    def test_the_orchestrators_intake_run_is_named_next_to_its_main_run(self):
        p, log = start_agent("ORCH_intake-i1", "/api/perm/peek", "ORCH", "ir9", "-")
        store.state["threads"]["ORCH"] = {"run": "running", "runId": "main1", "status": "working", "cwd": str(TMP),
                                          "intakeLane": {"log": [], "cur": {"run": "ir9", "pid": p.pid, "msgs": []}}}
        self.assertEqual(answers(p, log)[0][0], 200)

    def test_another_threads_run_is_refused_and_the_log_says_why(self):
        p, log = start_agent("T8-r1", "/api/perm/peek", "T9", "r1234567", "-")       # T8's process says it is T9
        store.procs["T8"] = p
        store.state["threads"]["T8"] = {"run": "running", "runId": "r8", "pid": p.pid, "status": "working", "cwd": str(TMP)}
        store.state["threads"]["T9"] = {"run": "running", "runId": "r1234567", "status": "working", "cwd": str(TMP)}
        self.assertEqual(answers(p, log)[0][0], 403)
        refused = [e["message"] for e in self.logged if e.get("decision") == "agent-refused"]
        self.assertTrue(refused and "thread T8" in refused[0], refused)

    def test_a_run_that_is_not_the_current_one_is_refused_and_the_log_says_so(self):
        p, log = start_agent("T9-old", "/api/perm/peek", "T9", "oldrun01", "-")
        store.procs["T9"] = p
        store.state["threads"]["T9"] = {"run": "running", "runId": "newrun02", "pid": p.pid, "status": "working",
                                        "cwd": str(TMP)}
        self.assertEqual(answers(p, log)[0][0], 403)
        refused = [e["message"] for e in self.logged if e.get("decision") == "agent-refused"]
        self.assertTrue(refused and "not this thread's current one" in refused[0], refused)

    def test_every_refusal_logs_the_expected_run_and_what_the_lookup_found(self):
        p, log = start_agent("T9-facts", "/api/perm/peek", "T9", "oldrun01", "-")
        store.procs["T9"] = p
        store.state["threads"]["T9"] = {"run": "running", "runId": "newrun02", "pid": p.pid, "status": "working",
                                        "cwd": str(TMP)}
        self.assertEqual(answers(p, log)[0][0], 403)
        entry = next(e for e in self.logged if e.get("decision") == "agent-refused")
        self.assertEqual(entry["asked_run"], "oldrun01")
        self.assertEqual((entry["expected"]["run"], entry["expected"]["pid"]), ("newrun02", p.pid))
        found = entry["found"]
        self.assertIn(p.pid, found["chain"], found)                    # the asking process descends from the run's process
        self.assertEqual(found["roots"], {str(p.pid): "T9"})           # and the lookup says which parent is a run

    def test_a_refused_orchestrator_call_logs_what_was_found_too(self):
        class Call(web.H):
            def __init__(self):
                self.path, self._authed = "/api/threads/hold", False
                self.client_address, self.server = ("127.0.0.1", 1), None
            def _user(self):
                return False
        store.state["threads"]["ORCH"] = {"run": "running", "runId": "main1", "pid": 4242, "status": "working"}
        with mock.patch.object(Call, "_agent", return_value=""):
            self.assertFalse(Call()._may_orchestrate("hold or release a thread at"))
        entry = next(e for e in self.logged if e.get("decision") == "agent-refused")
        self.assertEqual((entry["expected"]["run"], entry["expected"]["pid"]), ("main1", 4242))
        self.assertIn("found", entry)


class TheIntakeRunIsKnownAtOnce(unittest.TestCase):
    def test_its_pid_is_recorded_before_the_ledger_line_is_written(self):
        # the run's first question can come while the ledger line is still being written: the board must know it by then
        store.state["threads"]["ORCH"] = {"id": "ORCH", "title": "orchestrator", "engine": "claude", "run": "running",
                                          "cwd": str(TMP), "options": [], "runId": "main1",
                                          "intakeLane": {"log": [], "cur": {"run": "ir1", "msgs": ["mi"]}}}
        lead = {"id": "mi", "thread": "ORCH", "text": "hi", "state": "queued", "at": store.now()}
        store.state["messages"].append(lead)

        class P:
            pid = 999_996
        seen = []
        with mock.patch.object(runs, "spawn", return_value=P()), \
                mock.patch.object(usage, "record_start", side_effect=lambda *a, **k: seen.append(intake.pid())), \
                mock.patch.object(intake.threading, "Thread"), mock.patch.object(intake.threading, "Timer"), \
                mock.patch.object(store, "save_and_push"), mock.patch.object(intake.orch, "board_view", return_value=""):
            intake.start("ir1", [lead])
        self.assertEqual(seen, [999_996])


class AQuestionTheBoardTookIsNotRefused(unittest.TestCase):
    def setUp(self):
        from board import permissions
        self.permissions = permissions
        store.state["threads"] = {"T9": {"run": "running", "runId": "r1", "cwd": str(TMP)}}
        store.state["permissions"] = []
        patch = mock.patch.object(store, "save_and_push")
        patch.start()
        self.addCleanup(patch.stop)
        self.req = {"id": "aa11bb22cc33", "thread": "T9", "run": "r1", "tool": "Bash", "input": {"command": "echo hi"},
                    "at": "2026-12-13T00:00:00Z", "proof_sha256": hashlib.sha256(b"one").hexdigest()}

    def test_the_same_question_again_is_taken_and_nothing_is_done_twice(self):
        self.assertTrue(self.permissions.take_request(dict(self.req)))
        self.assertEqual(self.permissions.take_request(dict(self.req)), "again")
        self.assertEqual(len(store.state["permissions"]), 1)

    def test_another_run_cannot_take_over_a_question_id(self):
        self.permissions.take_request(dict(self.req))
        for change in ({"proof_sha256": hashlib.sha256(b"two").hexdigest()}, {"thread": "T8"}, {"run": "r2"}):
            with self.subTest(change=change):
                self.assertEqual(self.permissions.take_request({**self.req, **change}), "")
        self.assertEqual(len(store.state["permissions"]), 1)


if __name__ == "__main__":
    unittest.main()
