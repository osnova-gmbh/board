"""board/session_attach.py against real files and real processes: transcripts laid out the way each CLI writes them
(in a temporary home folder), a live steer runner driving the fixture agent, and real process liveness.
Run:  python -I -m pytest tests/test_session_attach.py -q
"""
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
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-attach-data-"))
os.environ["BOARD_DATA"] = str(TMP)
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA

from http.server import ThreadingHTTPServer

from board import config, store, web
from board import session_attach as sa

assert config.DATA == TMP, "tests must never touch the real data folder"

SID = "01a2c368-978f-7c73-aff9-037dd1f52aaa"


def jl(*rows) -> str:
    return "".join(json.dumps(r) + "\n" for r in rows)


def work_folder(home: pathlib.Path) -> str:
    """A synthetic working folder (built at run time, never a real person's path)."""
    return str(home / "work" / "repo.one")


class ResumeTargets(unittest.TestCase):
    def test_every_engine_has_a_cli_command_and_honest_live_rule(self):
        for engine in sa.ENGINES:
            r = sa.resume_target(engine, SID, "/srv/x")
            self.assertEqual(r["engine"], engine)
            self.assertIn(SID, r["cli"])
            self.assertIn(r["live"], ("after_exit", "queue"))
            self.assertTrue(r["pitfalls"])

    def test_desktop_links_match_the_installed_apps(self):
        self.assertEqual(sa.resume_target("claude", SID)["desktop_uri"], f"claude://resume?session={SID}")
        self.assertEqual(sa.resume_target("codex", SID)["desktop_uri"], f"codex://threads/{SID}")
        self.assertEqual(sa.resume_target("antigravity", SID)["desktop_uri"], "")
        self.assertEqual(sa.resume_target("pi", SID)["desktop_uri"], "")

    def test_commands(self):
        self.assertEqual(sa.resume_target("claude", SID)["cli"], ["claude", "--resume", SID])
        self.assertEqual(sa.resume_target("claude", SID)["fork_cli"], ["claude", "--resume", SID, "--fork-session"])
        self.assertEqual(sa.resume_target("codex", SID)["cli"], ["codex", "resume", SID])
        self.assertEqual(sa.resume_target("codex", SID)["queue_cli"][:3], ["codex", "queue", "--thread"])
        self.assertEqual(sa.resume_target("antigravity", SID)["cli"], ["agy", "--conversation", SID])
        self.assertEqual(sa.resume_target("pi", "9237d0c1")["cli"], ["pi", "--session", "9237d0c1"])

    def test_ids_that_would_break_a_link_or_a_command_are_refused(self):
        for bad in ("", "x", f"{SID}&evil=1", f"{SID} --dangerously-skip-permissions", "../../etc", "-rf"):
            for engine in sa.ENGINES:
                with self.assertRaises(ValueError, msg=f"{engine} {bad!r}"):
                    sa.resume_target(engine, bad)
        with self.assertRaises(ValueError):
            sa.resume_target("gemini", SID)
        self.assertEqual(sa.check_session_id("claude", SID.upper()), SID)


class Discovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="board-attach-")
        self.home = pathlib.Path(self.tmp.name)
        self.cwd = work_folder(self.home)

    def tearDown(self):
        self.tmp.cleanup()

    def test_slugs_follow_the_cli_conventions(self):
        drive = "C:" + "\\" + "work" + "\\" + ".codex" + "\\" + "a_b"
        self.assertEqual(sa.claude_project_slug(drive), "C--work--codex-a-b")
        self.assertEqual(sa.pi_session_slug(drive), "--C--work-.codex-a_b--")

    def test_claude_transcript_is_found_by_folder_and_by_scan(self):
        f = self.home / ".claude" / "projects" / sa.claude_project_slug(self.cwd) / f"{SID}.jsonl"
        f.parent.mkdir(parents=True)
        f.write_text("{}\n", encoding="utf-8")
        self.assertEqual(sa.session_file("claude", SID, self.cwd, self.home), f)
        self.assertEqual(sa.session_file("claude", SID, "", self.home), f)
        self.assertIsNone(sa.session_file("claude", str(uuid.uuid4()), self.cwd, self.home))

    def test_codex_rollout_and_archive(self):
        self.assertIsNone(sa.session_file("codex", SID, home=self.home))
        a = self.home / ".codex" / "archived_sessions" / f"rollout-2026-12-01T00-00-00-{SID}.jsonl"
        a.parent.mkdir(parents=True)
        a.write_text("{}\n", encoding="utf-8")
        self.assertEqual(sa.session_file("codex", SID, home=self.home), a)
        f = self.home / ".codex" / "sessions" / "2026" / "12" / "29" / f"rollout-2026-12-29T21-05-41-{SID}.jsonl"
        f.parent.mkdir(parents=True)
        f.write_text("{}\n", encoding="utf-8")
        self.assertEqual(sa.session_file("codex", SID, home=self.home), f)

    def test_pi_session_by_full_or_partial_id(self):
        f = self.home / ".pi" / "agent" / "sessions" / sa.pi_session_slug(self.cwd) / f"2026-12-27T02-21-23-767Z_{SID}.jsonl"
        f.parent.mkdir(parents=True)
        f.write_text("{}\n", encoding="utf-8")
        self.assertEqual(sa.session_file("pi", SID, self.cwd, self.home), f)
        self.assertEqual(sa.session_file("pi", SID[:8], "", self.home), f)

    def test_antigravity_has_no_transcript_file(self):
        (self.home / ".gemini" / "antigravity" / "conversations").mkdir(parents=True)
        (self.home / ".gemini" / "antigravity" / "conversations" / f"{SID}.db").write_bytes(b"SQLite format 3\0")
        self.assertIsNone(sa.session_file("antigravity", SID, home=self.home))

    def test_claude_writer_from_the_cli_registry_with_real_liveness(self):
        reg = self.home / ".claude" / "sessions"
        reg.mkdir(parents=True)
        p = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(30)"])
        try:
            (reg / f"{p.pid}.json").write_text(json.dumps({"pid": p.pid, "sessionId": SID, "status": "busy",
                                                           "cwd": self.cwd, "kind": "print"}), encoding="utf-8")
            (reg / "bad.json").write_text("{not json", encoding="utf-8")
            self.assertTrue(sa.pid_alive(p.pid))
            w = sa.claude_writer(SID, self.home)
            self.assertEqual((w or {}).get("pid"), p.pid)
            d = sa.attach_descriptor("claude", SID, self.cwd, home=self.home)
            self.assertTrue(d["live"])
            self.assertEqual(d["send"], "wait")             # the desktop app would refuse it too
        finally:
            p.kill()
            p.wait(10)
        self.assertFalse(sa.pid_alive(p.pid))
        self.assertIsNone(sa.claude_writer(SID, self.home))
        self.assertEqual(sa.attach_descriptor("claude", SID, self.cwd, home=self.home)["send"], "resume")
        self.assertFalse(sa.pid_alive(0))
        self.assertFalse(sa.pid_alive("x"))  # type: ignore[arg-type]


class Tailing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="board-attach-tail-")
        self.dir = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_claude_transcript_lines(self):
        f = self.dir / "c.jsonl"
        f.write_text(jl(
            {"type": "summary", "summary": "x"},
            {"type": "user", "message": {"role": "user", "content": "check the queue"}, "sessionId": SID},
            {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": ""},
                                                          {"type": "text", "text": "Looking."},
                                                          {"type": "tool_use", "id": "tu1", "name": "Bash",
                                                           "input": {"command": "ls", "description": "list files"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tu1", "content": "a"}]}},
            {"type": "result", "result": "All clear.", "session_id": SID, "is_error": False},
        ), encoding="utf-8")
        ev, off = sa.tail_session_events(f)
        self.assertEqual(off, f.stat().st_size)
        self.assertEqual([e["kind"] for e in ev], ["user", "think", "say", "work", "tool_end", "turn_end"])
        self.assertEqual(ev[0]["text"], "check the queue")
        self.assertIn("list files", ev[3]["text"])
        self.assertEqual(ev[-1]["session"], SID)

    def test_codex_rollout_lines(self):
        f = self.dir / "r.jsonl"
        f.write_text(jl(
            {"type": "session_meta", "payload": {"id": SID, "cwd": "/srv/x"}},
            {"type": "response_item", "payload": {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "rules"}]}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "go"}]}},
            {"type": "response_item", "payload": {"type": "reasoning", "summary": []}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "commentary",
                                                  "content": [{"type": "output_text", "text": "I'll check."}]}},
            {"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": "c1", "name": "exec", "input": "ls"}},
            {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "c1", "output": []}},
            {"type": "event_msg", "payload": {"type": "token_count"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "Done."}},
        ), encoding="utf-8")
        ev, _ = sa.tail_session_events(f)
        self.assertEqual([e["kind"] for e in ev], ["session", "user", "think", "say", "work", "tool_end", "turn_end"])
        self.assertFalse(ev[3]["final"])
        self.assertEqual(ev[-1]["text"], "Done.")

    def test_pi_session_lines(self):
        f = self.dir / "p.jsonl"
        f.write_text(jl(
            {"type": "session", "version": 3, "id": SID, "cwd": "/srv/x"},
            {"type": "model_change", "id": "a", "parentId": None, "modelId": "m"},
            {"type": "message", "id": "b", "parentId": "a", "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]}},
            {"type": "message", "id": "c", "parentId": "b", "message": {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "."}, {"type": "toolCall", "id": "t1", "name": "ls", "arguments": "{}"}]}},
            {"type": "message", "id": "d", "parentId": "c", "message": {"role": "toolResult", "toolCallId": "t1", "content": []}},
            {"type": "message", "id": "e", "parentId": "d", "message": {"role": "assistant", "stopReason": "stop",
                                                                         "content": [{"type": "text", "text": "Two files."}]}},
        ), encoding="utf-8")
        ev, _ = sa.tail_session_events(f)
        self.assertEqual([e["kind"] for e in ev], ["session", "user", "think", "work", "tool_end", "say"])
        self.assertTrue(ev[-1]["final"])

    def test_partial_line_waits_and_a_shrunk_file_starts_again(self):
        f = self.dir / "g.jsonl"
        line = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "one"}})
        with f.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(line + "\n" + line[:20])
        ev, off = sa.tail_session_events(f)
        self.assertEqual([e["text"] for e in ev], ["one"])
        self.assertEqual(off, len(line) + 1)
        self.assertEqual(sa.tail_session_events(f, off), ([], off))          # half a line: nothing yet
        with f.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(line[20:] + "\nnot json\n")
        ev2, off2 = sa.tail_session_events(f, off)
        self.assertEqual([e["text"] for e in ev2], ["one"])
        self.assertEqual(off2, f.stat().st_size)
        f.write_text(line + "\n", encoding="utf-8")                            # rewritten shorter
        ev3, _ = sa.tail_session_events(f, off2)
        self.assertEqual(len(ev3), 1)
        self.assertEqual(sa.tail_session_events(self.dir / "missing.jsonl", 7), ([], 7))

    def test_hand_to_runner_refuses_bad_ids_and_missing_folders(self):
        with self.assertRaises(FileNotFoundError):
            sa.hand_to_runner(self.dir / "nope", "x")
        (self.dir / "steer").mkdir()
        with self.assertRaises(ValueError):
            sa.hand_to_runner(self.dir / "steer", "x", mid="../escape")
        mid = sa.hand_to_runner(self.dir / "steer", "hello")
        self.assertEqual(json.loads((self.dir / "steer" / f"{mid}.json").read_text(encoding="utf-8")), {"id": mid, "text": "hello"})
        self.assertEqual([p.name for p in (self.dir / "steer").iterdir()], [f"{mid}.json"])   # no half-written leftovers


class LiveSteerRunner(unittest.TestCase):
    """The whole path with a real runner: Board's steer runner drives the fixture agent (a zero-cost CLI that speaks
    the agent wire format), the descriptor sees the live run, a follow-up goes in, and the tailed log shows it was taken
    and answered in the same process."""

    def test_attach_to_a_running_board_run_and_send_a_follow_up(self):
        with tempfile.TemporaryDirectory(prefix="board-attach-live-") as tmp:
            data = pathlib.Path(tmp)
            runs, logs = data / "runs", data / "logs"
            rdir = runs / "T9-r1"
            (rdir / "steer").mkdir(parents=True)
            logs.mkdir()
            log = logs / "T9-r1.jsonl"
            cfg = {"engine": "fixture-agent",
                   "argv": [sys.executable, "-I", str(ROOT / "board" / "runners" / "fixture_agent.py"),
                            "--model", "fixture-small/chaos:slow_chunks:400", "--session", "s-attach"],
                   "cwd": str(data), "text": "first task", "steer_dir": str(rdir / "steer"), "stop_file": str(rdir / "stop")}
            (rdir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
            with log.open("w", encoding="utf-8") as out:
                p = subprocess.Popen([sys.executable, "-I", str(ROOT / "board" / "runners" / "steer_runner.py"), str(rdir / "run.json")],
                                     stdout=out, stderr=subprocess.STDOUT, cwd=str(ROOT))
            try:
                thread = {"log": str(log), "pid": p.pid, "runner": True}    # no steerDir: found from the run folder
                deadline = time.time() + 15
                while not log.stat().st_size and time.time() < deadline:
                    time.sleep(0.05)
                d = sa.attach_descriptor("antigravity", SID, str(data), thread=thread, runs_dir=runs)
                self.assertTrue(d["live"])
                self.assertEqual(d["send"], "steer")
                self.assertEqual(d["follow"], str(log))
                self.assertEqual(pathlib.Path(d["steer_dir"]), rdir / "steer")
                mid = sa.hand_to_runner(d["steer_dir"], "second task")
                p.wait(60)
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait(10)
            ev, off = sa.tail_session_events(log)
            self.assertEqual(off, log.stat().st_size)
            steered = [e for e in ev if e["kind"] == "steered" and e["id"] == mid]
            self.assertEqual(len(steered), 1, ev)
            self.assertTrue(steered[0]["ok"], steered)
            finals = [e["text"] for e in ev if e["kind"] == "say" and e["final"]]
            self.assertTrue(any("second task" in t for t in finals), finals)
            self.assertTrue(any(e["kind"] == "session" and e["session"] == "s-attach" for e in ev))
            ended = sa.attach_descriptor("antigravity", SID, str(data), thread=thread, runs_dir=runs)
            self.assertFalse(ended["live"])
            self.assertEqual(ended["send"], "resume")
            self.assertEqual(ended["follow"], str(log))                      # no agy transcript: the last run log


class HttpRoutes(unittest.TestCase):
    """GET /api/session-attach and POST /api/session-attach/steer over a real HTTP server: the page's session may use
    them; no session and an agent run's calls (also with the page's cookie) are refused."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="board-attach-http-")
        self.dir = pathlib.Path(self.tmp.name)
        self._state, self._procs = store.state, dict(store.procs)
        store.state = {"threads": {}, "messages": [], "permissions": []}
        store.procs.clear()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        self.port = self.srv.server_port
        self._hosts, self._origins = set(web.HOSTS), set(web.ORIGINS)
        web.HOSTS.add(f"127.0.0.1:{self.port}")
        web.ORIGINS.add(f"http://127.0.0.1:{self.port}")
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.sleeper = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(120)"])
        self.steer = self.dir / "steer"
        self.steer.mkdir()
        self.log = self.dir / "T1-r1.jsonl"
        self.log.write_text(jl(
            {"type": "user", "message": {"role": "user", "content": "first question"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "first answer"}]}},
            {"type": "user", "message": {"role": "user", "content": "second question"}},
        ), encoding="utf-8")

    def tearDown(self):
        self.sleeper.kill()
        self.sleeper.wait(10)
        self.srv.shutdown()
        self.srv.server_close()
        web.HOSTS.clear()
        web.HOSTS.update(self._hosts)
        web.ORIGINS.clear()
        web.ORIGINS.update(self._origins)
        store.state = self._state
        store.procs.clear()
        store.procs.update(self._procs)
        self.tmp.cleanup()

    def live_thread(self, tid="T1"):
        store.state["threads"][tid] = {"id": tid, "engine": "claude", "ccid": SID, "cwd": str(self.dir), "run": "running",
                                       "pid": self.sleeper.pid, "log": str(self.log), "runner": True, "steerDir": str(self.steer)}

    def call(self, method, path, body=None, authed=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Host": f"127.0.0.1:{self.port}"}
        if authed:
            headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
            headers["Origin"] = f"http://127.0.0.1:{self.port}"
        raw = None
        if body is not None:
            raw = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = resp.read().decode()
            return resp.status, (json.loads(data) if data else {})
        finally:
            conn.close()

    def test_the_routes_belong_to_the_page_only(self):
        for route in ("/api/session-attach", "/api/session-attach/steer"):
            self.assertNotIn(route, web.AGENT_PATHS)
            self.assertNotIn(route, web.AGENT_READS)
            self.assertNotIn(route, web.RELAY_ACTIONS)
        self.assertTrue(web.needs_user("/api/session-attach/steer", {"thread": "T1", "text": "x"}))

    def test_no_session_is_refused(self):
        self.live_thread()
        self.assertEqual(self.call("GET", "/api/session-attach", authed=False)[0], 401)
        self.assertEqual(self.call("GET", "/api/session-attach?thread=T1", authed=False)[0], 401)
        status, _ = self.call("POST", "/api/session-attach/steer", {"thread": "T1", "text": "hi"}, authed=False)
        self.assertEqual(status, 403)
        self.assertEqual(list(self.steer.iterdir()), [])

    def test_an_agent_run_with_the_pages_cookie_is_refused(self):
        self.live_thread()
        store.state["threads"]["T7"] = {"id": "T7", "engine": "claude", "run": "running", "pid": os.getpid(), "runId": "r7",
                                        "cwd": str(self.dir)}     # this test process stands for T7's agent run
        status, body = self.call("GET", "/api/session-attach?thread=T1")
        self.assertEqual(status, 403, body)
        status, body = self.call("POST", "/api/session-attach/steer", {"thread": "T1", "text": "hi"})
        self.assertEqual(status, 403, body)
        self.assertEqual(list(self.steer.iterdir()), [])

    def test_list_and_inspect_with_the_transcript_tail(self):
        self.live_thread()
        store.state["threads"]["T2"] = {"id": "T2", "engine": "claude", "run": "idle"}          # no session: not listed
        status, body = self.call("GET", "/api/session-attach")
        self.assertEqual(status, 200)
        self.assertEqual(body["sessions"], [{"thread": "T1", "engine": "claude", "session": SID, "run": "running", "live": True}])
        status, body = self.call("GET", "/api/session-attach?thread=T1")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["live"])
        self.assertEqual(body["send"], "steer")
        self.assertEqual(body["thread"], "T1")
        self.assertEqual([e["text"] for e in body["events"] if e["kind"] in ("user", "say")],
                         ["first question", "first answer", "second question"])
        self.assertEqual(body["next"], self.log.stat().st_size)
        for private in ("follow", "steer_dir", "stop_file"):
            self.assertNotIn(private, body)
        self.assertNotIn(str(self.log), json.dumps(body))
        self.assertNotIn(str(self.steer), json.dumps(body))
        status, body = self.call("GET", "/api/session-attach?thread=T1&lines=1")
        self.assertEqual([e["text"] for e in body["events"]], ["second question"])
        with self.log.open("a", encoding="utf-8") as fh:
            fh.write(jl({"type": "assistant", "message": {"content": [{"type": "text", "text": "later answer"}]}}))
        status, more = self.call("GET", f"/api/session-attach?thread=T1&start={body['next']}")
        self.assertEqual([e["text"] for e in more["events"]], ["later answer"])

    def test_inspect_by_session_id_and_bad_asks(self):
        self.live_thread()
        status, body = self.call("GET", f"/api/session-attach?session={SID.upper()}&engine=claude")
        self.assertEqual((status, body["thread"], body["send"]), (200, "T1", "steer"))
        status, body = self.call("GET", f"/api/session-attach?session={uuid.uuid4()}&engine=claude")
        self.assertEqual(status, 200)
        self.assertEqual((body["thread"], body["live"], body["send"], body["following"]), ("", False, "resume", False))
        self.assertEqual(self.call("GET", "/api/session-attach?session=../../etc/passwd&engine=claude")[0], 400)
        self.assertEqual(self.call("GET", f"/api/session-attach?session={SID}&engine=gemini")[0], 400)
        self.assertEqual(self.call("GET", "/api/session-attach?thread=T404")[0], 404)

    def test_steer_hands_the_message_to_the_running_runner(self):
        self.live_thread()
        status, body = self.call("POST", "/api/session-attach/steer", {"thread": "T1", "text": "change course"})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        files = list(self.steer.glob("*.json"))
        self.assertEqual([f.stem for f in files], [body["id"]])
        self.assertEqual(json.loads(files[0].read_text(encoding="utf-8")), {"id": body["id"], "text": "change course"})

    def test_steer_refuses_what_cannot_take_a_live_message(self):
        self.live_thread()
        self.assertEqual(self.call("POST", "/api/session-attach/steer", {"thread": "T1", "text": "  "})[0], 400)
        self.assertEqual(self.call("POST", "/api/session-attach/steer", {"thread": "T1", "text": 5})[0], 400)
        self.assertEqual(self.call("POST", "/api/session-attach/steer", {"text": "hi"})[0], 400)
        self.assertEqual(self.call("POST", "/api/session-attach/steer", {"thread": "T404", "text": "hi"})[0], 404)
        store.state["threads"]["T1"]["pid"] = 0                         # the run ended: nothing to steer, resume instead
        status, body = self.call("POST", "/api/session-attach/steer", {"thread": "T1", "text": "hi"})
        self.assertEqual(status, 409, body)
        self.assertEqual(body["send"], "resume")
        self.assertEqual(body["resume"]["cli"], ["claude", "--resume", SID])
        status, body = self.call("POST", "/api/session-attach/steer", {"session": SID, "engine": "claude", "text": "hi"})
        self.assertEqual(status, 409, body)
        self.assertEqual(list(self.steer.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
