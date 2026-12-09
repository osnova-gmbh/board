"""A message sent while a thread works waits in the queue; "send now" steers it into the live run, for every engine
that takes input mid-run (otherwise it stops the run, as before). Board side: /api/send and /api/send-now. Runner side: steer_runner.py (Claude, Pi) and
codex_runner.py (Codex) against fake agent processes that behave like the real ones (no model is called).
Run:  python -I tests\\test_steering.py
"""
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-steer-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, orch, runs, store, web
assert config.DATA == TMP, "tests must never touch the real data folder"
sys.path.insert(0, str(HERE))
import steer_runner


class FakeRequest(web.H):
    def __init__(self, path, body):
        raw = json.dumps(body).encode()
        self.path, self.rfile = path, io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}", "Cookie": f"{web.COOKIE}={config.SESSION}"}
        self.out = None

    def _json(self, code, obj):
        self.out = (code, obj)


def post(path, body):
    r = FakeRequest(path, body)
    r.do_POST()
    return r.out


class BoardSide(unittest.TestCase):
    """/api/send and /api/send-now: steer when the run takes input, otherwise wait; never kill."""

    def setUp(self):
        self._state, self._procs = store.state, dict(store.procs)
        self.killed, self.started = [], []
        self._kill, self._start, self._ua = runs.kill_tree, runs.start_run, orch.user_answered
        runs.kill_tree = lambda p: self.killed.append(p)
        runs.start_run = lambda tid, m: self.started.append(m["id"])
        orch.user_answered = lambda tid, text: None
        store.state = {"threads": {}, "messages": []}
        store.procs.clear()

    def tearDown(self):
        runs.kill_tree, runs.start_run, orch.user_answered = self._kill, self._start, self._ua
        store.state = self._state
        store.procs.clear(); store.procs.update(self._procs)

    def running(self, tid, engine, runner=True, runner_engine=None):
        d = pathlib.Path(tempfile.mkdtemp(dir=TMP, prefix=f"steer-{tid}-"))   # a fresh folder for each run
        t = {"title": tid, "cwd": str(TMP), "engine": engine, "run": "running", "status": "working", "mode": "default",
             "driver": "board"}
        if runner:
            t.update(runner=True, runnerEngine=runner_engine or engine, steerDir=str(d), stopFile=str(d / "stop"))
        store.state["threads"][tid] = t
        store.state["messages"].append({"id": f"{tid}-run", "thread": tid, "text": "first", "state": "running"})
        store.procs[tid] = type("P", (), {"pid": 1})()
        return t, d

    def test_send_to_a_busy_thread_always_waits_in_the_queue(self):
        # the user's rule (5 Dec): a message to a running thread, ORCH included, goes into the visible queue and is
        # delivered only by "send now" or when the run ends; nothing is steered or delivered on its own
        for tid, engine in (("T1", "claude"), ("T2", "codex"), ("T3", "pi"), ("ORCH", "claude")):
            _t, d = self.running(tid, engine)
            code, out = post("/api/send", {"thread": tid, "text": f"also do X ({engine})", "by": "you"})
            self.assertEqual((code, out.get("queued"), out.get("steered")), (200, True, None), tid)
            self.assertEqual(store.state["messages"][-1]["state"], "queued")
            self.assertEqual(list(d.glob("*.json")), [])
            self.assertEqual(store.state["messages"][-2]["state"], "running")   # the run goes on
        self.assertEqual((self.killed, self.started), ([], []))

    def test_send_now_steers_every_engine_that_takes_input(self):
        for tid, engine in (("T1", "claude"), ("T2", "codex"), ("T3", "pi")):
            _t, d = self.running(tid, engine)
            post("/api/send", {"thread": tid, "text": f"steer me ({engine})", "by": "you"})
            m = store.state["messages"][-1]
            code, out = post("/api/send-now", {"id": m["id"]})
            self.assertEqual((code, out.get("steered")), (200, True), engine)
            self.assertEqual(m["state"], "steering")
            self.assertNotIn("from_agent", m)                          # still the user's own message
            # the agent reads the user's words as theirs, with the ask to answer them first (8 Dec: "what is ECB" came
            # in bare between two tool calls and was never answered); the chat keeps the words as typed
            got = json.loads((d / f"{m['id']}.json").read_text(encoding="utf-8"))["text"]
            self.assertIn("\n\n" + m["text"] + "\n\n", got)
            self.assertTrue(got.startswith("The user wrote to you while you work"))
            self.assertIn("Reply to it first", got)
            self.assertIn("in your final report as well", got)     # a reply given mid-run is gone once the run ends
            self.assertEqual(m["text"], f"steer me ({engine})")
            self.assertEqual(store.state["messages"][-2]["state"], "running")
        self.assertEqual(self.killed, [])

    def test_runner_of_another_engine_never_takes_the_message(self):
        _t, d = self.running("T1", "claude", runner_engine="codex")     # a Codex thread that moved to Claude
        post("/api/send", {"thread": "T1", "text": "hello", "by": "you"})
        _code, out = post("/api/send-now", {"id": store.state["messages"][-1]["id"]})
        self.assertEqual(out.get("stopped"), True)                     # the old way: stop, then this starts
        self.assertEqual(list(d.glob("*.json")), [])

    def test_send_now_on_a_run_that_cant_take_input_keeps_the_old_way(self):
        _t, _d = self.running("T1", "codex", runner=False)              # a plain `codex exec` run
        post("/api/send", {"thread": "T1", "text": "later", "by": "you"})
        post("/api/send", {"thread": "T1", "text": "this one first", "by": "you"})
        second = store.state["messages"][-1]
        code, out = post("/api/send-now", {"id": second["id"]})
        self.assertEqual((code, out.get("stopped")), (200, True))
        self.assertEqual(len(self.killed), 1)
        self.assertEqual(store.state["messages"][0]["state"], "stopped")
        self.assertTrue(second.get("now"))
        self.assertEqual(store.state["messages"][1]["state"], "queued")    # the other one still waits its turn

    def test_send_now_steers_a_waiting_message_into_the_run(self):
        _t, d = self.running("T1", "claude")
        m = {"id": "q1", "thread": "T1", "text": "waited", "state": "queued"}
        store.state["messages"].append(m)
        _code, out = post("/api/send-now", {"id": "q1"})
        self.assertEqual(out.get("steered"), True)
        self.assertEqual(m["state"], "steering")
        self.assertTrue((d / "q1.json").exists())
        self.assertEqual(self.killed, [])

    def test_idle_thread_starts_at_once(self):
        store.state["threads"]["T1"] = {"title": "x", "cwd": str(TMP), "engine": "claude", "run": "idle", "mode": "default",
                                         "driver": "board"}
        _code, _out = post("/api/send", {"thread": "T1", "text": "go", "by": "you"})
        self.assertEqual(len(self.started), 1)


class ClaudeRunStartsSteerable(unittest.TestCase):
    def test_claude_run_goes_through_the_runner(self):
        seen = {}
        saved_spawn, saved_state = runs.spawn, store.state
        try:
            store.state = {"threads": {"T1": {"title": "x", "cwd": str(TMP), "engine": "claude", "mode": "default"}},
                           "messages": []}
            msg = {"id": "m1", "thread": "T1", "text": "do it", "state": "queued"}
            store.state["messages"].append(msg)

            def fake_spawn(args, cwd, log, env, prompt=None):
                seen.update(args=args, prompt=prompt)
                raise OSError("not really")
            runs.spawn = fake_spawn
            runs.start_run("T1", msg)
            t = store.state["threads"]["T1"]
            self.assertTrue(seen["args"][2].endswith("steer_runner.py"))
            self.assertIsNone(seen["prompt"])                          # the text is the runner's, not the command line's
            cfg = json.loads(pathlib.Path(seen["args"][3]).read_text(encoding="utf-8"))
            self.assertEqual((cfg["engine"], cfg["argv"][1]), ("claude", "-p"))
            # the user's own words open the run as theirs, to be answered first (8 Dec: "what is route-5" started a
            # run, the resumed session first reported its stopped wait, and the agent never answered the question)
            self.assertTrue(cfg["text"].startswith("The user wrote to you (sent from the board, word for word):\n\ndo it\n\n"))
            self.assertIn("Reply to it first", cfg["text"])
            self.assertNotIn("do it", cfg["argv"])
            self.assertEqual((t["runner"], t["runnerEngine"]), (True, "claude"))
            # the orchestrator's message is an instruction and goes in as it is
            orch_msg = {"id": "m2", "thread": "T1", "text": "Orchestrator: go on", "state": "queued", "by_orch": True}
            store.state["messages"].append(orch_msg)
            runs.start_run("T1", orch_msg)
            cfg = json.loads(pathlib.Path(seen["args"][3]).read_text(encoding="utf-8"))
            self.assertEqual(cfg["text"], "Orchestrator: go on")
        finally:
            runs.spawn, store.state = saved_spawn, saved_state


# ---- fake agents: they behave like the real CLIs, with a 1.5 s "tool call" in the middle of the turn ----

FAKE_CLAUDE = textwrap.dedent('''
    import json, os, queue, sys, threading, time
    q = queue.Queue()
    def rd():
        for line in sys.stdin:
            q.put(json.loads(line))
        q.put(None)
    threading.Thread(target=rd, daemon=True).start()
    print(json.dumps({"type": "system", "subtype": "init", "session_id": "s1", "pid": os.getpid()}), flush=True)
    while True:
        m = q.get()
        if m is None:
            break
        got = [m]
        print(json.dumps({"type": "user", "isReplay": True, "uuid": m["uuid"], "message": m["message"]}), flush=True)
        print(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "sleep"}}]}}), flush=True)
        time.sleep(1.5)
        while not q.empty():                       # read at the tool boundary, same turn
            x = q.get()
            if x is None:
                q.put(None); break
            got.append(x)
            print(json.dumps({"type": "user", "isReplay": True, "uuid": x["uuid"], "message": x["message"]}), flush=True)
        text = " + ".join(g["message"]["content"][0]["text"] for g in got)
        print(json.dumps({"type": "result", "subtype": "success", "result": "ANSWER: " + text + " ✓", "session_id": "s1",
                          "user_message_uuids": [g["uuid"] for g in got]}), flush=True)
''')

FAKE_PI = textwrap.dedent('''
    import json, os, queue, sys, threading, time
    q, steers = queue.Queue(), []
    def out(o):
        print(json.dumps(o), flush=True)
    def rd():
        for line in sys.stdin:
            m = json.loads(line)
            if m["type"] == "steer":
                steers.append(m["message"])
                out({"id": m.get("id"), "type": "response", "command": "steer", "success": True, "data": {"disposition": "queued"}})
                out({"type": "queue_update", "steering": list(steers), "followUp": []})
            else:
                q.put(m)
        q.put(None)
    threading.Thread(target=rd, daemon=True).start()
    m = q.get()
    out({"id": m["id"], "type": "response", "command": "prompt", "success": True, "data": {"disposition": "started"}})
    out({"type": "agent_start", "pid": os.getpid()})
    out({"type": "tool_execution_start", "toolName": "bash", "args": {"command": "sleep 1"}})
    time.sleep(1.5)
    texts = [m["message"]]
    for s in list(steers):
        steers.remove(s); texts.append(s)
        out({"type": "queue_update", "steering": list(steers), "followUp": []})
        out({"type": "message_end", "message": {"role": "user", "content": [{"type": "text", "text": s}]}})
    out({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "ANSWER: " + " + ".join(texts)}], "stopReason": "stop"}})
    out({"type": "agent_end", "messages": []})
    out({"type": "agent_settled", "aborted": False})
    q.get()                                        # until stdin closes
''')

FAKE_CODEX = textwrap.dedent('''
    import json, os, sys, threading, time
    lock, steers, turn = threading.Lock(), [], {"text": None}
    def out(o):
        with lock:
            print(json.dumps(o), flush=True)
    def run_turn():
        out({"method": "turn/started", "params": {"turn": {"id": "turn1"}}})
        time.sleep(1.5)
        text = " + ".join([turn["text"]] + steers)
        out({"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "ANSWER: " + text}}})
        out({"method": "turn/completed", "params": {"turn": {"id": "turn1", "status": "completed"}}})
    for line in sys.stdin:
        m = json.loads(line)
        meth, rid, p = m.get("method"), m.get("id"), m.get("params") or {}
        if meth == "initialize":
            out({"id": rid, "result": {"pid": os.getpid()}})
        elif meth == "thread/start":
            out({"id": rid, "result": {"thread": {"id": "thr1"}}})
        elif meth == "turn/start":
            turn["text"] = p["input"][0]["text"]
            out({"id": rid, "result": {"turn": {"id": "turn1"}}})
            threading.Thread(target=run_turn, daemon=True).start()
        elif meth == "turn/steer":
            steers.append(p["input"][0]["text"])
            out({"id": rid, "result": {"turnId": p["expectedTurnId"]}})
''')


class RunnersWithFakeAgents(unittest.TestCase):
    """Each runner takes a steer file in the middle of a run; the answer reflects it, and the agent was started once."""

    def drive(self, runner, cfg, rdir):
        (rdir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        p = subprocess.Popen([sys.executable, "-I", str(HERE / runner), str(rdir / "run.json")], stdout=subprocess.PIPE,
                             text=True, encoding="utf-8")
        time.sleep(0.8)                                               # the agent is in its tool call now
        (rdir / "steer" / "s1.json").write_text(json.dumps({"id": "s1", "text": "STEER"}), encoding="utf-8")
        out, _ = p.communicate(timeout=60)
        evs = [json.loads(ln) for ln in out.splitlines() if ln.strip().startswith("{")]
        self.assertEqual(p.returncode, 0, out)
        self.assertIn({"type": "board.steered", "id": "s1", "ok": True}, evs)
        return evs

    def setup_dir(self, name):
        rdir = TMP / f"run-{name}"
        (rdir / "steer").mkdir(parents=True, exist_ok=True)
        return rdir

    def test_claude(self):
        rdir = self.setup_dir("claude")
        (rdir / "fake_claude.py").write_text(FAKE_CLAUDE, encoding="utf-8")
        evs = self.drive("steer_runner.py", {"engine": "claude", "argv": [sys.executable, "-I", str(rdir / "fake_claude.py"), "-p"],
                                             "cwd": str(rdir), "text": "FIRST", "steer_dir": str(rdir / "steer"),
                                             "stop_file": str(rdir / "stop")}, rdir)
        results = [e["result"] for e in evs if e.get("type") == "result"]
        self.assertEqual(results, ["ANSWER: FIRST + STEER ✓"])    # one turn, the steer inside it; UTF-8 kept
        self.assertEqual(len([e for e in evs if e.get("subtype") == "init"]), 1)

    def test_pi(self):
        rdir = self.setup_dir("pi")
        (rdir / "fake_pi.py").write_text(FAKE_PI, encoding="utf-8")
        evs = self.drive("steer_runner.py", {"engine": "pi", "argv": [sys.executable, "-I", str(rdir / "fake_pi.py")],
                                             "cwd": str(rdir), "text": "FIRST", "steer_dir": str(rdir / "steer"),
                                             "stop_file": str(rdir / "stop")}, rdir)
        answers = [e["item"]["text"] for e in evs if e.get("type") == "item.completed"]
        self.assertEqual(answers, ["ANSWER: FIRST + STEER"])
        self.assertEqual(evs[-1], {"type": "turn.completed", "status": "completed", "total_cost_usd": 0.0})

    def test_codex(self):
        rdir = self.setup_dir("codex")
        (rdir / "app-server").write_text(FAKE_CODEX, encoding="utf-8")   # `python app-server …` runs the fake
        evs = self.drive("codex_runner.py", {"codex": sys.executable, "cwd": str(rdir), "text": "FIRST",
                                             "steer_dir": str(rdir / "steer"), "stop_file": str(rdir / "stop")}, rdir)
        answers = [e["item"]["text"] for e in evs if e.get("type") == "item.completed"]
        self.assertEqual(answers, ["ANSWER: FIRST + STEER"])
        self.assertEqual(len([e for e in evs if e.get("type") == "thread.started"]), 1)


FAKE_CLAUDE_DONE = textwrap.dedent('''
    import json, sys
    sys.stdout.reconfigure(encoding="utf-8")
    m = json.loads(sys.stdin.readline())
    print(json.dumps({"type": "system", "subtype": "init", "session_id": "s1"}), flush=True)
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "a \\u2192 b \\U0001f916 \\u241e"}]}},
                     ensure_ascii=False), flush=True)
    print(json.dumps({"type": "result", "subtype": "success", "result": "DONE \\u2192 ok", "session_id": "s1",
                      "user_message_uuids": [m["uuid"]]}, ensure_ascii=False), flush=True)
    for line in sys.stdin:       # like Claude: after its result it waits for more input until stdin closes
        pass
''')


class ClaudeRunEnds(unittest.TestCase):
    """6 Dec: six Claude runs stayed "working" for hours. The run must end at the result (stdin closed, answer on the
    board's log), and a line the runner can't handle must never leave it hanging."""

    def cfg(self, name):
        rdir = TMP / f"run-{name}"
        (rdir / "steer").mkdir(parents=True, exist_ok=True)
        (rdir / "fake.py").write_text(FAKE_CLAUDE_DONE, encoding="utf-8")
        return {"engine": "claude", "argv": [sys.executable, "-I", str(rdir / "fake.py"), "-p"], "cwd": str(rdir),
                "text": "go", "steer_dir": str(rdir / "steer"), "stop_file": str(rdir / "stop")}

    def test_result_ends_the_run_and_the_answer_reaches_the_log(self):
        cfg = self.cfg("done")
        path = TMP / "run-done" / "run.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        env = dict(os.environ, PYTHONIOENCODING="cp1252")          # the code page a detached runner gets on Windows
        t0 = time.time()
        p = subprocess.run([sys.executable, "-I", str(HERE / "steer_runner.py"), str(path)], capture_output=True,
                           timeout=30, env=env)
        self.assertLess(time.time() - t0, 20)
        evs = [json.loads(ln) for ln in p.stdout.decode("utf-8").splitlines() if ln.startswith("{")]
        self.assertEqual([e["result"] for e in evs if e.get("type") == "result"], ["DONE → ok"])
        self.assertIn("a → b \U0001f916 ␞", json.dumps([e.get("message") for e in evs], ensure_ascii=False))

    def test_a_line_the_runner_cant_handle_never_hangs_the_run(self):
        class Boom(steer_runner.ClaudeAdapter):
            def on_line(self, line):
                if '"assistant"' in line:
                    raise RuntimeError("cannot handle this line")
                super().on_line(line)
        steer_runner.ADAPTERS["boom"] = Boom
        out, sys.stdout = sys.stdout, io.StringIO()
        try:
            cfg = dict(self.cfg("boom"), engine="boom")
            res = {}
            th = threading.Thread(target=lambda: res.update(rc=steer_runner.run(cfg)), daemon=True)
            th.start()
            th.join(30)
            text = sys.stdout.getvalue()
        finally:
            sys.stdout = out
            steer_runner.ADAPTERS.pop("boom", None)
        self.assertFalse(th.is_alive(), "the runner hung")
        self.assertEqual(res.get("rc"), 0)
        self.assertIn("runner skipped a line", text)
        self.assertIn("DONE", text)


class FakeProc:
    def __init__(self):
        self.stdin = io.StringIO()


class AdapterEdges(unittest.TestCase):
    def test_claude_ends_only_when_every_message_was_answered(self):
        out, sys.stdout = sys.stdout, io.StringIO()
        try:
            a = steer_runner.ClaudeAdapter(FakeProc())
            a.start("one")
            a.steer("s1", "two")                         # arrived after the last tool call: it starts a second turn
            first, second = a.sent
            a.on_line(json.dumps({"type": "result", "result": "r1", "user_message_uuids": [first]}))
            self.assertFalse(a.finished.is_set())
            a.on_line(json.dumps({"type": "result", "result": "r2", "user_message_uuids": [second]}))
            self.assertTrue(a.finished.is_set())
            with self.assertRaises(steer_runner.TooLate):   # too late: the board queues it for the next run
                a.steer("s2", "three")
        finally:
            sys.stdout = out

    def test_claude_flags(self):
        argv = steer_runner.ClaudeAdapter.argv(["claude", "-p", "--output-format", "stream-json", "--verbose"])
        self.assertEqual(argv[argv.index("--input-format") + 1], "stream-json")
        self.assertIn("--replay-user-messages", argv)
        self.assertEqual(argv.count("--output-format"), 1)

    def test_steer_file_too_late_is_reported_not_lost(self):
        d = TMP / "late"
        d.mkdir(exist_ok=True)
        (d / "x.json").write_text(json.dumps({"id": "x", "text": "late"}), encoding="utf-8")
        a = steer_runner.ClaudeAdapter(FakeProc())
        a.closing = True
        out, sys.stdout = sys.stdout, io.StringIO()
        try:
            steer_runner.take_steers(d, a)
            line = json.loads(sys.stdout.getvalue())
        finally:
            sys.stdout = out
        self.assertEqual((line["id"], line["ok"]), ("x", False))


if __name__ == "__main__":
    unittest.main()
