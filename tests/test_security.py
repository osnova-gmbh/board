"""Security fixes: the session cookie (C1), permission answers only for the asking bridge (C2), agent-proposed threads
are held (H3), prompts on stdin and no .cmd/.bat agents (H4/H5), reads inside the thread's folder and secret files
always asked (H6), thread settings checked at load (M7), no network paths (M8), no outside fonts (L10), and who may
ask is settled before a body is read (L11).
Run:  python -I -m pytest tests/test_security.py
"""
import hashlib
import http.client
import importlib.util
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-security-test-"))
os.environ["BOARD_DATA"] = str(TMP)
os.environ["BOARD_SESSION"] = "inherited-session-for-the-test"
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import agents, app, config, decider, permissions, reviews, runs, summaries, store, threads, web
assert config.DATA == TMP, "tests must never touch the real data folder"
from http.server import ThreadingHTTPServer

HOST = f"127.0.0.1:{config.PORT}"
ORIGIN = f"http://127.0.0.1:{config.PORT}"


class Server(unittest.TestCase):
    """A throwaway copy of the board's HTTP handler on a spare port."""

    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        self._state, self._start = store.state, runs.start_run
        store.state = {"threads": {}, "messages": [], "permissions": []}
        self.started = []
        runs.start_run = lambda tid, msg: self.started.append((tid, msg))

    def tearDown(self):
        store.state, runs.start_run = self._state, self._start

    def req(self, method, path, body=None, cookie=None, origin=ORIGIN, host=HOST, raw=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": host, "Content-Type": "application/json", **(headers or {})}
        if origin:
            h["Origin"] = origin
        if cookie:
            h["Cookie"] = f"{web.COOKIE}={cookie}"
        data = raw if raw is not None else (json.dumps(body or {}).encode() if method == "POST" else None)
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        out = r.read()
        hdrs = dict(r.getheaders())
        c.close()
        return r.status, out, hdrs

    def thread(self, tid="T1", **kw):
        t = {"id": tid, "title": "t", "driver": "board", "cwd": str(TMP), "status": "need", "run": "idle", "options": [],
             "mode": "default", "allowed": [], **kw}
        store.state["threads"][tid] = t
        return t


class SessionCookie(Server):
    """C1: the page carries no secret; the browser signs in once with a one-time link; the cookie is the user."""

    def test_session_comes_from_the_restart_and_is_not_inherited_by_agents(self):
        self.assertEqual(config.SESSION, "inherited-session-for-the-test")
        self.assertTrue(config.RESTARTED)
        self.assertNotIn("BOARD_SESSION", os.environ, "agents and their programs never inherit the session")
        self.assertNotIn("BOARD_SESSION", runs.agent_env())

    def test_restart_hands_the_session_to_the_new_process(self):
        seen = {}
        saved_popen, saved_exit, saved_save = runs.subprocess.Popen, runs.os._exit, store.save_and_push
        runs.subprocess.Popen = lambda *a, **kw: seen.update(kw)
        runs.os._exit = lambda code: seen.update(exit=code)
        store.save_and_push = lambda: None
        try:
            runs.restart_board()
        finally:
            runs.subprocess.Popen, runs.os._exit, store.save_and_push = saved_popen, saved_exit, saved_save
        self.assertNotIn("BOARD_SESSION", seen["env"])
        handoff = pathlib.Path(seen["env"]["BOARD_SESSION_FILE"])
        self.assertEqual(handoff.read_text(encoding="utf-8"), config.SESSION)
        handoff.unlink()
        self.assertEqual(seen["exit"], 0)

    def test_nothing_but_the_page_is_served_without_the_cookie(self):
        for path in ("/static/board.js", "/static/board.css", "/api/state", "/api/events",
                     "/api/safe", "/api/history?thread=T1", "/api/skills?thread=T1", "/uploads/T1/x.png"):
            st, _, _ = self.req("GET", path)
            self.assertEqual(st, 401, path)
        st, _, _ = self.req("GET", "/api/state", cookie="wrong")
        self.assertEqual(st, 401)

    def test_the_page_has_no_secret_in_it(self):
        st, page, _ = self.req("GET", "/", cookie=config.SESSION)
        self.assertEqual(st, 200)
        self.assertNotIn(config.SESSION.encode(), page)
        self.assertNotIn(b"board-token", page)

    def test_opening_the_page_hands_over_the_cookie(self):
        for path in ("/", "/index.html", "/login", "/login?key=old-link"):
            st, _, h = self.req("GET", path)
            self.assertEqual(st, 303, path)
            cookie = h["Set-Cookie"]
            self.assertIn(f"{web.COOKIE}={config.SESSION}", cookie)
            for flag in ("HttpOnly", "SameSite=Strict", "Path=/"):
                self.assertIn(flag, cookie)
            self.assertEqual(h["Location"], "/")
        self.assertEqual(self.req("GET", "/", cookie="stale-from-before-a-restart")[0], 303)
        # browsers keep cookies per host, not per port: a second board on this PC must not overwrite this one's
        self.assertEqual(web.COOKIE, f"board_session_{config.PORT}")

    def test_the_page_still_checks_the_host(self):
        self.assertEqual(self.req("GET", "/", host="evil.example:7820")[0], 403)
        self.assertEqual(self.req("GET", "/login", host="evil.example:7820")[0], 403)

    def test_the_cookie_is_the_user(self):
        self.thread("T1")
        st, _, _ = self.req("POST", "/api/pin", {"thread": "T1", "on": True}, cookie=config.SESSION)
        self.assertEqual(st, 200)
        self.assertEqual(self.req("POST", "/api/pin", {"thread": "T1", "on": True})[0], 403)
        self.assertEqual(self.req("POST", "/api/pin", {"thread": "T1", "on": True}, cookie=config.SESSION, origin="http://evil.example")[0], 403,
                         "the Origin check stays")

    def test_the_old_page_token_is_no_key(self):
        self.thread("T1")
        st, _, _ = self.req("POST", "/api/pin", {"thread": "T1", "on": True}, headers={"X-Board-Token": config.SESSION})
        self.assertEqual(st, 403)

    def test_agents_may_still_send_and_their_message_is_theirs(self):
        self.thread("T1")
        st, _, _ = self.req("POST", "/api/send", {"thread": "T1", "text": "Run the tests and report."})
        self.assertEqual(st, 200)
        self.assertTrue(store.state["messages"][-1].get("from_agent"))

    def test_sign_in_at_start_prints_and_opens_one_link(self):
        opened, printed = [], []
        saved = (app.webbrowser.open, config.RESTARTED, os.environ.get("BOARD_NO_BROWSER"))
        app.webbrowser.open = opened.append
        config.RESTARTED = False
        os.environ.pop("BOARD_NO_BROWSER", None)
        import builtins
        real_print = builtins.print
        builtins.print = lambda *a, **k: printed.append(" ".join(map(str, a)))
        try:
            app.sign_in()
            time.sleep(0.2)
            os.environ["BOARD_NO_BROWSER"] = "1"
            app.sign_in()
            time.sleep(0.2)
            config.RESTARTED = True
            app.sign_in()
        finally:
            builtins.print = real_print
            app.webbrowser.open, config.RESTARTED = saved[0], saved[1]
            if saved[2] is None:
                os.environ.pop("BOARD_NO_BROWSER", None)
            else:
                os.environ["BOARD_NO_BROWSER"] = saved[2]
        self.assertEqual(len(opened), 1, "BOARD_NO_BROWSER=1 skips the browser")
        self.assertEqual(opened[0], f"http://127.0.0.1:{config.PORT}/")
        self.assertFalse([p for p in printed if "key=" in p], "no sign-in link any more")
        self.assertFalse(any("/login?key=" in p for p in printed[2:]), "after a menu restart no link is made")

    def test_page_script_works_with_both_boards(self):
        js = (HERE / "static" / "board.js").read_text(encoding="utf-8")
        self.assertIn('"X-Board-Token":BOARD_TOKEN', js, "an older board still reads the page token")
        self.assertIn("r.status===401", js)


class PermissionAnswers(Server):
    """C2: only the bridge that asked can fetch its answer; nothing is answered through writable files."""

    def setUp(self):
        super().setUp()
        for f in list(config.PENDING.glob("*")) + list(config.DECISIONS.glob("*")):
            f.unlink()

    def thread(self, tid="T1", **kw):
        # a running thread whose agent run is this test's own process (the bridge's question comes from here)
        return super().thread(tid, **{"run": "running", "runId": "r1", "pid": os.getpid(), **kw})

    def pending(self, rid="abc123def456", proof="secret-proof", **kw):
        """The bridge's question, as it sends it: POST /api/perm/ask, without the session."""
        req = {"id": rid, "thread": "T1", "run": "r1", "tool": "Bash", "input": {"command": "npm publish"},
               "proof_sha256": hashlib.sha256(proof.encode()).hexdigest(), **kw}
        st, out, _ = self.req("POST", "/api/perm/ask", req)
        self.assertEqual(st, 200, out)
        return req

    def req(self, method, path, body=None, cookie=None, **kw):
        if cookie:
            for t in store.state["threads"].values():
                t["pid"] = 0             # a click with the page's cookie: the test's process is the user's browser now
        return super().req(method, path, body, cookie, **kw)

    class _Stop(Exception):
        pass

    def watch_once(self):
        """One round of the watcher. Only the permissions module sees a sleep that ends the round. The real time.sleep
        stays as it is: a bridge thread that sleeps between two polls meanwhile must not be ended with it."""
        stop = self._Stop

        class OneRound:
            def __getattr__(self, name):
                return getattr(time, name)

            def sleep(self, _s):
                raise stop

        saved = permissions.time
        permissions.time = OneRound()
        try:
            permissions.watch_permissions()
        except self._Stop:
            pass
        finally:
            permissions.time = saved

    def test_answer_needs_the_proof(self):
        self.thread("T1")
        self.pending()
        self.watch_once()
        self.assertEqual(store.state["permissions"][-1]["state"], "waiting")
        self.assertEqual(json.loads(self.req("GET", "/api/perm/answer?id=abc123def456&proof=secret-proof")[1]), {"answered": False})
        self.assertEqual(self.req("GET", "/api/perm/answer?id=abc123def456&proof=wrong")[0], 403)
        self.assertEqual(self.req("GET", "/api/perm/answer?id=nope&proof=secret-proof")[0], 403)
        st, _, _ = self.req("POST", "/api/permission", {"id": "abc123def456", "allow": False, "message": "not now"}, cookie=config.SESSION)
        self.assertEqual(st, 200)
        ans = json.loads(self.req("GET", "/api/perm/answer?id=abc123def456&proof=secret-proof")[1])
        self.assertEqual((ans["answered"], ans["allow"]), (True, False))
        # the agent hears the user's no for this step, with their words, not a bare "denied"
        self.assertIn("The user said no to this step on its card", ans["message"])
        self.assertIn('"not now"', ans["message"])
        self.assertFalse((config.DECISIONS / "abc123def456.json").exists(), "no answer file another program could write")

    def test_a_written_decision_file_answers_nothing(self):
        self.thread("T1")
        self.pending(rid="feed00000001")
        self.watch_once()
        (config.DECISIONS / "feed00000001.json").write_text(json.dumps({"allow": True}), encoding="utf-8")
        ans = json.loads(self.req("GET", "/api/perm/answer?id=feed00000001&proof=secret-proof")[1])
        self.assertFalse(ans["answered"])

    def test_auto_allowed_request_is_fetched_too(self):
        self.thread("T1")
        self.pending(rid="a0a0a0a0a0a0", tool="TodoWrite", input={})
        self.watch_once()
        ans = json.loads(self.req("GET", "/api/perm/answer?id=a0a0a0a0a0a0&proof=secret-proof")[1])
        self.assertEqual((ans["answered"], ans["allow"]), (True, True))
        self.assertFalse((config.DECISIONS / "a0a0a0a0a0a0.json").exists())

    def test_an_older_bridge_still_gets_its_file(self):
        # a run an older board started (re-attached at start) still writes its question into a file
        self.thread("T1")
        permissions.FILE_BRIDGE_RUNS.add("r1")
        self.addCleanup(permissions.FILE_BRIDGE_RUNS.discard, "r1")
        req = {"id": "01d0000000aa", "thread": "T1", "run": "r1", "tool": "Bash", "input": {"command": "npm publish"}}
        (config.PENDING / "01d0000000aa.json").write_text(json.dumps(req), encoding="utf-8")
        self.watch_once()
        self.req("POST", "/api/permission", {"id": "01d0000000aa", "allow": True}, cookie=config.SESSION)
        self.assertTrue(json.loads((config.DECISIONS / "01d0000000aa.json").read_text())["allow"])
        self.assertEqual(self.req("GET", "/api/perm/answer?id=01d0000000aa&proof=")[0], 403)

    def test_malformed_pending_files_dont_stop_the_watcher(self):
        self.thread("T1")
        (config.PENDING / "zzz.json").write_text(json.dumps({"thread": "T1"}), encoding="utf-8")
        (config.PENDING / "abcabcabcabc.json").write_text(json.dumps({"id": "different123", "thread": "T1"}), encoding="utf-8")
        (config.PENDING / "bad.json").write_text("[1,2]", encoding="utf-8")
        self.watch_once()
        self.assertEqual(store.state["permissions"], [])
        for f in ("zzz.json", "abcabcabcabc.json", "bad.json"):
            (config.PENDING / f).unlink()

    def test_the_bridge_end_to_end(self):
        """perm_mcp.ask sends only a hash, fetches its answer over HTTP with its secret, and returns it."""
        self.thread("T1", runId="r9")
        os.environ.update(BOARD_DIR=str(TMP), BOARD_THREAD="T1", BOARD_RUN="r9", BOARD_PORT=str(self.port))
        spec = importlib.util.spec_from_file_location("perm_mcp_test", HERE / "perm_mcp.py")
        pm = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pm)
        out = {}
        th = threading.Thread(target=lambda: out.update(r=pm.ask({"tool_name": "Bash", "input": {"command": "npm publish"}}, wait=0.05)), daemon=True)
        web.HOSTS.add(f"127.0.0.1:{self.port}")          # the bridge names the port it connects to
        self.addCleanup(web.HOSTS.discard, f"127.0.0.1:{self.port}")
        web.ORIGINS.add(f"http://127.0.0.1:{self.port}")
        self.addCleanup(web.ORIGINS.discard, f"http://127.0.0.1:{self.port}")
        th.start()
        for _ in range(100):
            if store.state["permissions"]:
                break
            time.sleep(0.05)
        req = store.state["permissions"][0]
        self.assertIn("proof_sha256", req)
        self.assertNotIn("proof", req)
        self.assertEqual(list(config.PENDING.glob("*.json")), [], "no request file: the question went over HTTP")
        self.req("POST", "/api/permission", {"id": req["id"], "allow": True}, cookie=config.SESSION)
        th.join(10)
        self.assertEqual(out["r"]["behavior"], "allow")
        # the board's port reaches the bridge through its MCP config
        cfg = json.loads(agents.mcp_config("T1", "r1"))
        self.assertEqual(cfg["mcpServers"]["board"]["env"]["BOARD_PORT"], str(config.PORT))


class HeldThreads(Server):
    """H3: a thread the orchestrator (or any agent) makes without the session starts at once (the user's call, 5 Dec).
    Its first message stays marked as an agent's. Only the user's click starts or discards a thread an older board held."""

    def new(self, cookie=None, **kw):
        body = {"title": "fix the parser", "goal": "parser tests pass", "cwd": str(TMP), "first_message": "Fix it.", **kw}
        st, out, _ = self.req("POST", "/api/threads/new", body, cookie=cookie)
        return st, json.loads(out)

    def send_as_owner(self, body):
        from unittest.mock import patch
        with patch.dict(os.environ, BOARD_MOBILE_BEARER_TOKEN=config.SESSION):
            return self.req("POST", "/api/send", body, headers={"Authorization": f"Bearer {config.SESSION}"})

    def held_by_an_older_board(self):
        _, out = self.new(cookie=config.SESSION)
        tid = out["thread"]
        self.started.clear()
        m = next(m for m in store.state["messages"] if m["thread"] == tid)
        m["state"] = "held"
        store.state["threads"][tid].update(held=True, status="need", options=[dict(o) for o in threads.HELD_OPTIONS])
        return tid, m

    def test_agent_thread_runs_at_once(self):
        st, out = self.new()
        self.assertEqual(st, 200)
        self.assertNotIn("held", out)
        tid = out["thread"]
        t = store.state["threads"][tid]
        self.assertNotIn("held", t)
        self.assertEqual(t["options"], [])
        m = next(m for m in store.state["messages"] if m["thread"] == tid)
        self.assertEqual(m["state"], "queued")
        self.assertTrue(m.get("from_agent"), "still an agent's message, not the user's")
        self.assertEqual([x[0] for x in self.started], [tid])
        self.assertIs(self.started[0][1], m)
        # the orchestrator can send it its next message
        self.assertEqual(self.req("POST", "/api/send", {"thread": tid, "text": "Go on."})[0], 200)

    def test_an_older_held_thread_starts_only_on_the_users_click(self):
        tid, m = self.held_by_an_older_board()
        # an agent can't start it, nor send it anything else
        self.assertEqual(self.req("POST", "/api/send", {"thread": tid, "text": web.HELD_START})[0], 403)
        self.assertEqual(self.req("POST", "/api/send", {"thread": tid, "text": "Go on."})[0], 409)
        self.assertEqual(self.started, [])
        st, _, _ = self.send_as_owner({"thread": tid, "text": web.HELD_START, "by": "you"})
        self.assertEqual(st, 200)
        self.assertEqual([x[0] for x in self.started], [tid])
        self.assertIs(self.started[0][1], m)
        self.assertEqual(m["state"], "queued")
        self.assertNotIn("held", store.state["threads"][tid])

    def test_discard(self):
        tid, _m = self.held_by_an_older_board()
        st, _, _ = self.send_as_owner({"thread": tid, "text": web.HELD_DISCARD, "by": "you"})
        self.assertEqual(st, 200)
        self.assertEqual(self.started, [])
        self.assertEqual(store.state["threads"][tid]["status"], "done")
        self.assertEqual(next(m for m in store.state["messages"] if m["thread"] == tid)["state"], "deleted")

    def test_the_user_starts_at_once(self):
        st, out = self.new(cookie=config.SESSION)
        self.assertEqual(st, 200)
        self.assertNotIn("held", out)
        self.assertEqual([x[0] for x in self.started], [out["thread"]])

    def test_start_text_on_an_ordinary_thread_is_just_a_message(self):
        self.thread("T1")
        st, _, _ = self.send_as_owner({"thread": "T1", "text": web.HELD_START, "by": "you"})
        self.assertEqual(st, 200)
        self.assertEqual(len(self.started), 1)


class PromptsOnStdin(unittest.TestCase):
    """H4/H5: the message never goes into an agent's arguments; .cmd/.bat agent programs are refused."""

    def test_claude_args_have_no_message(self):
        t = {"id": "T1", "cwd": str(TMP), "mode": "default", "allowed": []}
        args = agents.claude_args("T1", t, "Deploy now --dangerously-skip-permissions & calc", "r1", resume=False)
        self.assertFalse(any("Deploy now" in a for a in args))
        self.assertEqual(args[:2], [config.CLAUDE, "-p"])

    def test_spawn_feeds_stdin(self):
        log = TMP / "spawn.log"
        p = runs.spawn([sys.executable, "-I", "-c", "import sys; print(sys.stdin.read().upper())"], str(TMP), log,
                       runs.agent_env(), "hello & goodbye")
        p.wait(20)
        time.sleep(0.1)
        self.assertEqual(log.read_text().strip(), "HELLO & GOODBYE")

    def test_cmd_and_bat_refused(self):
        for exe in (r"C:\npm\claude.cmd", "codex.BAT", "/x/claude.cmd"):
            self.assertTrue(config.refused_exe(exe), exe)
            with self.assertRaises(RuntimeError):
                runs.spawn([exe, "-p"], str(TMP), TMP / "x.log", {}, "x")
        for exe in (r"C:\x\claude.exe", "/usr/bin/claude", "claude"):
            self.assertEqual(config.refused_exe(exe), "", exe)

    def test_refused_start_fails_the_message_with_the_reason(self):
        saved_state, saved_claude, saved_save = store.state, config.CLAUDE, store.save_and_push
        store.state = {"threads": {"T1": {"id": "T1", "cwd": str(TMP), "engine": "claude", "mode": "default", "allowed": [],
                                          "status": "need", "run": "idle"}}, "messages": [], "permissions": []}
        msg = {"id": "m1", "thread": "T1", "text": "hi", "state": "queued"}
        store.state["messages"].append(msg)
        config.CLAUDE = r"C:\npm\claude.cmd"
        store.save_and_push = lambda: None
        try:
            runs.start_run("T1", msg)
        finally:
            store.state, config.CLAUDE, store.save_and_push = saved_state, saved_claude, saved_save
        self.assertEqual(msg["state"], "failed")
        self.assertIn(".cmd/.bat", msg["answer"])

    def test_engine_and_summary_prompts_go_on_stdin(self):
        prompt = "private prompt — do not expose in argv"
        reply = json.dumps({"result": json.dumps({"summary": "ready"})})
        with (mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, reply, "")) as spy,
              mock.patch.object(agents, "engine_missing", return_value=False),
              mock.patch.object(summaries.continuity, "is_out", return_value=False),
              mock.patch.object(summaries.continuity, "over_cap", return_value=False)):
            decider.run_engine_claude(prompt, str(TMP))
            self.assertEqual(spy.call_count, 1)
            self.assertEqual(summaries.summary_note(prompt, "T1")["summary"], "ready")
            self.assertEqual(spy.call_count, 2)
            for call in spy.call_args_list:
                self.assertEqual(call.kwargs["input"], prompt)
                self.assertNotIn(prompt, " ".join(call.args[0]))

        # Reviews are long-lived Popen runs. Observe the actual pipe write and
        # stop launch before it registers the fake process or starts a watcher.
        class Spawned(Exception):
            pass

        state = {"threads": {"T1": {"cwd": str(TMP)}, "T2": {"reviewOf": "T1", "engine": "claude"}}, "messages": []}
        spawn = runs.spawn

        def spawn_only(*args):
            spawn(*args)
            raise Spawned

        closed = threading.Event()
        with (mock.patch.object(store, "state", state), mock.patch.object(config, "LOGS", TMP),
              mock.patch.object(subprocess, "Popen") as popen, mock.patch.object(runs.peers, "contain")):
            proc = popen.return_value
            proc.stdin.close.side_effect = closed.set
            with mock.patch.object(runs, "spawn", spawn_only), self.assertRaises(Spawned):
                reviews.start_review("T2", {"orch_reason": prompt}, "quality")
            self.assertTrue(closed.wait(3))
            self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.PIPE)
            self.assertIn(prompt, proc.stdin.write.call_args.args[0].decode())
            self.assertNotIn(prompt, " ".join(popen.call_args.args[0]))


class ReadsAndSecrets(unittest.TestCase):
    """H6: reads need no card only inside the thread's folder; secret files always get a card."""

    def setUp(self):
        self.cwd = TMP / "proj"
        (self.cwd / "src").mkdir(parents=True, exist_ok=True)
        self.t = {"id": "T1", "cwd": str(self.cwd), "allowed": []}

    def req(self, tool, **inp):
        return {"id": "x", "thread": "T1", "tool": tool, "input": inp}

    def test_reads_inside_the_folder_pass(self):
        for tool, inp in (("Read", {"file_path": str(self.cwd / "src" / "a.py")}), ("Read", {"file_path": "src/a.py"}),
                          ("Grep", {"pattern": "TODO"}), ("Grep", {"pattern": "x", "path": "src", "glob": "*.py"}),
                          ("Glob", {"pattern": "**/*.py"}), ("LS", {"path": str(self.cwd)})):
            self.assertTrue(permissions.auto_allow(self.t, self.req(tool, **inp)), (tool, inp))

    def test_reads_outside_the_folder_get_a_card(self):
        for tool, inp in (("Read", {"file_path": "/etc/passwd"}), ("Read", {"file_path": "../other/x"}),
                          ("Read", {"file_path": "~/notes.txt"}), ("Read", {}), ("Grep", {"pattern": "x", "path": "/"}),
                          ("Glob", {"pattern": "../**/*.py"}), ("Glob", {"pattern": "/etc/*"}), ("LS", {"path": ".."}),
                          ("Read", {"file_path": r"\\server\share\x.txt"})):
            self.assertFalse(permissions.auto_allow(self.t, self.req(tool, **inp)), (tool, inp))

    def test_a_link_out_of_the_folder_is_outside(self):
        link = self.cwd / "out"
        if not link.exists():
            try:
                link.symlink_to(TMP, target_is_directory=True)
            except OSError:
                self.skipTest("no symlinks here")
        self.assertFalse(permissions.auto_allow(self.t, self.req("Read", file_path="out/x.txt")))

    def test_secrets_always_get_a_card(self):
        t = dict(self.t, allowed=["Read", "Bash"])
        for tool, inp in (("Read", {"file_path": ".env"}), ("Read", {"file_path": "src/.env.local"}),
                          ("Read", {"file_path": "certs/server.pem"}), ("Read", {"file_path": "deploy.key"}),
                          ("Read", {"file_path": "~/.ssh/id_ed25519"}), ("Read", {"file_path": "id_rsa"}),
                          ("Read", {"file_path": "/home/u/.aws/credentials"}), ("Read", {"file_path": ".git-credentials"}),
                          ("Read", {"file_path": ".npmrc"}), ("Read", {"file_path": ".pypirc"}),
                          ("Read", {"file_path": r"C:\Users\u\AppData\Roaming\GitHub CLI\hosts.yml"}),
                          ("Read", {"file_path": "/home/u/.config/gh/hosts.yml"}), ("Read", {"file_path": "/home/u/.codex/auth.json"}),
                          ("Read", {"file_path": "/home/u/.claude/.credentials.json"}), ("Grep", {"pattern": "x", "glob": "*.pem"}),
                          ("Glob", {"pattern": "**/.env"}), ("Bash", {"command": "cat .env"}), ("Bash", {"command": "type .npmrc"})):
            self.assertTrue(permissions.secret_request(tool, inp), (tool, inp))
            self.assertFalse(permissions.auto_allow(t, self.req(tool, **inp)), (tool, inp))

    def test_ordinary_names_are_not_secrets(self):
        for name in ("src/main.py", "tests/test_key.py", "keys.md", "environment.md", "docs/env.md", "monkey.py"):
            self.assertFalse(permissions.is_secret_path(name), name)
            self.assertFalse(permissions.mentions_secret(name), name)

    def test_shell_reads_follow_the_same_rule(self):
        cwd = str(self.cwd)
        for cmd in ("cat src/a.py", "ls", "rg -n TODO src", "head -n 5 README.md", "grep -rn x ."):
            self.assertTrue(permissions.safe_command(cmd, cwd), cmd)
        for cmd in ("cat /etc/passwd", "cat ../x", "cat .env", "rg --glob=*.pem x", "rg -f ~/.ssh/id_rsa x",
                    "Get-Content -Path:C:\\Users\\u\\.ssh\\id_rsa", "ls ~", "cat %USERPROFILE%\\x", "find / -name x"):
            self.assertFalse(permissions.safe_command(cmd, cwd), cmd)
        self.assertFalse(permissions.safe_command("cat src/a.py"), "without a known folder, nothing passes")

    def test_the_cli_is_told(self):
        t = {"id": "T1", "cwd": str(TMP), "mode": "default", "allowed": ["Read"]}
        args = agents.claude_args("T1", t, "x", "r1", resume=False)
        allowed = args[args.index("--allowedTools") + 1].split(",")
        for tool in ("Grep", "Glob", "LS", "NotebookRead"):
            self.assertNotIn(tool, allowed, "a read the board must see is not pre-allowed in the CLI")
        ask = json.loads(args[args.index("--settings") + 1])["permissions"]["ask"]
        for rule in ("Read(**/.env)", "Read(**/*.pem)", "Read(**/.ssh/**)", "Read(~/.codex/auth.json)"):
            self.assertIn(rule, ask)
        self.assertFalse(json.loads(args[args.index("--settings") + 1])["fastMode"])


class SettingsAtLoad(unittest.TestCase):
    """M7: what state.json says about a thread's mode and allowed tools is checked, never trusted."""

    def test_check_settings(self):
        t = {"mode": "bypassPermissions", "allowed": ["Read", "Edit,Write", 7, "", "x" * 300, "Bash(npm test:*)"]}
        store.check_settings(t)
        self.assertEqual(t["mode"], "default")
        self.assertEqual(t["allowed"], ["Read", "Bash(npm test:*)"])
        t = {"mode": "plan", "allowed": "Bash"}
        store.check_settings(t)
        self.assertEqual((t["mode"], t["allowed"]), ("plan", []))

    def test_claude_never_gets_another_mode(self):
        for bad in ("bypassPermissions", "dontAsk", None, 5):
            self.assertEqual(agents.thread_mode({"mode": bad}), "auto")
        self.assertEqual(agents.thread_mode({"mode": "acceptEdits"}), "acceptEdits")

    def test_network_folder_stops_running(self):
        t = {"cwd": r"\\server\share\repo", "driver": "board"}
        store.check_settings(t)
        self.assertNotEqual(t["driver"], "board")


class NetworkPaths(Server):
    """M8: no thread folder and no file link on a network path."""

    def test_is_unc(self):
        for p in (r"\\server\share", "//server/share", r"\\?\UNC\server\share", r"\??\UNC\server\share"):
            self.assertTrue(config.is_unc(p), p)
        for p in (r"C:\work", "/home/u", "relative/x", ""):
            self.assertFalse(config.is_unc(p), p)

    def test_endpoints_refuse_them(self):
        body = {"title": "t", "goal": "g", "cwd": r"\\attacker\share", "first_message": "x"}
        self.assertEqual(self.req("POST", "/api/threads/new", body, cookie=config.SESSION)[0], 400)
        self.assertEqual(self.req("POST", "/api/open", {"path": r"\\attacker\share\x.txt"}, cookie=config.SESSION)[0], 400)
        with self.assertRaises(ValueError):
            threads.new_thread("t", "g", "//attacker/share", "x")


class NoOutsideFonts(unittest.TestCase):
    """L10: the page loads nothing from other sites."""

    def test_no_google_fonts(self):
        page = "".join((HERE / f).read_text(encoding="utf-8") for f in ("static/index.html", "static/board.css", "static/board.js"))
        self.assertNotIn("fonts.googleapis", page)
        self.assertNotIn("fonts.gstatic", page)


class AuthBeforeBody(Server):
    """L11: Host, Origin and the session are checked before the body is read; refused bodies stay unread."""

    def raw_post(self, path, headers, body=b"", send_body=True):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        head = f"POST {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
        s.sendall(head.encode() + (body if send_body else b""))
        data = s.recv(4096)
        s.close()
        return int(data.split(b" ", 2)[1])

    def test_refused_without_reading_a_huge_body(self):
        # claims 20 MB but sends nothing: the answer comes at once, so the body was never waited for
        h = {"Host": HOST, "Origin": ORIGIN, "Content-Type": "application/json", "Content-Length": str(20 * 1024 * 1024)}
        t0 = time.time()
        self.assertEqual(self.raw_post("/api/pin", h, send_body=False), 403)
        self.assertEqual(self.raw_post("/api/send", dict(h, Origin="http://evil.example"), send_body=False), 403)
        self.assertEqual(self.raw_post("/api/send", dict(h, Host="evil.example"), send_body=False), 403)
        self.assertEqual(self.raw_post("/api/send", h, send_body=False), 413, "an agent's body is small")
        self.assertLess(time.time() - t0, 4)


if __name__ == "__main__":
    unittest.main()
