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
from board import config, decisions, runs, steer, store, summaries, web
assert config.DATA == TMP, "tests must never touch the real data folder"
sys.path.insert(0, str(HERE))
from board.runners import steer_runner


import real_post

_post = real_post.poster(web)


def post(path, body):
    return _post(path, {"via": "typed", **body})


class BoardSide(unittest.TestCase):
    """/api/send and /api/send-now: steer when the run takes input, otherwise wait; never kill."""

    def setUp(self):
        self._state, self._procs = store.state, dict(store.procs)
        self.killed, self.started = [], []
        self._kill, self._start = runs.kill_tree, runs.start_run
        runs.kill_tree = lambda p: self.killed.append(p)
        runs.start_run = lambda tid, m: self.started.append(m["id"])
        store.state = {"threads": {}, "messages": []}
        store.procs.clear()

    def tearDown(self):
        runs.kill_tree, runs.start_run = self._kill, self._start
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
        # a real process stands for the run: the board finds who calls it by the socket owner's process tree, so this
        # test process must not be the run (it is not: the run is its own child that does nothing)
        run = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(600)"])
        self.addCleanup(run.kill)
        store.procs[tid] = run
        return t, d

    def test_a_request_without_the_page_origin_or_session_never_reaches_steering(self):
        """The real HTTP layer refuses it before the handler: nothing is queued, steered or stopped."""
        _t, d = self.running("T1", "claude")
        for kw in ({"origin": "http://evil.example"}, {"origin": False}):
            with self.subTest(kw=kw):
                code, out = _post.request("/api/send", {"via": "typed", "thread": "T1", "text": "sneaky", "by": "you"}, **kw)[:2]
                self.assertEqual(code, 403, out)
                self.assertFalse([m for m in store.state["messages"] if m.get("text") == "sneaky"])
        self.assertEqual((self.killed, self.started, list(d.glob("*.json"))), ([], [], []))

    def test_send_to_a_busy_work_thread_waits_in_the_queue(self):
        # ORCH has its own immediate intake or auto-steering path. Work threads still require "send now".
        for tid, engine in (("T1", "claude"), ("T2", "codex"), ("T3", "pi")):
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
            msg = {"principal": "user", "id": "m1", "thread": "T1", "text": "do it", "state": "queued"}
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
            self.assertTrue(cfg["text"].startswith("Orchestrator: go on\n\n(message "))     # its kind and id: the agent quotes them
            self.assertEqual(cfg["text"].count("Orchestrator: go on"), 1)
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
        open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "in-tool-call"), "w").close()   # readiness: the tool call has begun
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
            elif m["type"] == "get_state":           # like Pi: the model and thinking level it runs with
                out({"id": m.get("id"), "type": "response", "command": "get_state", "success": True,
                     "data": {"model": {"provider": "openrouter", "id": "deepseek/x"}, "thinkingLevel": "high"}})
            else:
                q.put(m)
        q.put(None)
    threading.Thread(target=rd, daemon=True).start()
    m = q.get()
    out({"id": m["id"], "type": "response", "command": "prompt", "success": True, "data": {"disposition": "started"}})
    out({"type": "agent_start", "pid": os.getpid()})
    out({"type": "tool_execution_start", "toolName": "bash", "args": {"command": "sleep 1"}})
    open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "in-tool-call"), "w").close()   # readiness: the tool call has begun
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
        open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "in-tool-call"), "w").close()   # readiness: the tool call has begun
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
        p = subprocess.Popen([sys.executable, "-I", str(HERE / "board" / "runners" / runner), str(rdir / "run.json")], stdout=subprocess.PIPE,
                             text=True, encoding="utf-8")
        ready = rdir / "in-tool-call"                                 # the fake agent says when it is in its tool call
        end = time.time() + 30
        while not ready.exists() and p.poll() is None and time.time() < end:
            time.sleep(0.02)
        self.assertTrue(ready.exists(), "the agent never reached its tool call")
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
        # Pi's own word on what it runs with, for the run ledger
        self.assertIn({"type": "board.engine", "engine": "pi", "model": "openrouter/deepseek/x", "effort": "high"}, evs)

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
        p = subprocess.run([sys.executable, "-I", str(HERE / "board" / "runners" / "steer_runner.py"), str(path)], capture_output=True,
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
    def test_agy_preserves_response_with_string_or_missing_step_index(self):
        for step in (0, "0", "answer", None, [], {}, 0.5):
            with self.subTest(step=step):
                a = steer_runner.AgyAdapter(FakeProc())
                out, sys.stdout = sys.stdout, io.StringIO()
                try:
                    for text, state in (("hello ", "ACTIVE"), ("world", "DONE")):
                        body = {"step_type": "agent_response", "text_delta": text, "state": state}
                        if step is not None:
                            body["step_index"] = step
                        a.on_line(json.dumps({"event": "step_update", "step_update": body}))
                    events = [json.loads(line) for line in sys.stdout.getvalue().splitlines()]
                finally:
                    sys.stdout = out
                self.assertEqual([ev["item"]["text"] for ev in events], ["hello world"])
                self.assertEqual(a.texts, {})

    def test_agy_normalizes_numeric_step_and_flushes_partial_text_on_result(self):
        a = steer_runner.AgyAdapter(FakeProc())
        out, sys.stdout = sys.stdout, io.StringIO()
        try:
            for step, text in ((0, "hello "), ("0", "world")):
                a.on_line(json.dumps({"event": "step_update", "step_update": {
                    "step_type": "agent_response", "step_index": step, "text_delta": text}}))
            a.on_line(json.dumps({"event": "result", "result": {"status": "SUCCESS"}}))
            events = [json.loads(line) for line in sys.stdout.getvalue().splitlines()]
        finally:
            sys.stdout = out
        self.assertEqual(events[0]["item"]["text"], "hello world")
        self.assertEqual(events[1]["type"], "turn.completed")
        self.assertEqual(a.texts, {})

    def test_claude_ignores_switch_response_after_switch_cleared(self):
        a = steer_runner.ClaudeAdapter(FakeProc())
        a.switch_id = "stale"
        out, sys.stdout = sys.stdout, io.StringIO()
        try:
            a.on_line(json.dumps({"type": "control_response", "response": {
                "request_id": "stale", "subtype": "success"}}))
            self.assertNotIn("board.model", sys.stdout.getvalue())
        finally:
            sys.stdout = out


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


STEERED_OK = {"type": "board.steered", "id": "st1", "ok": True}     # the runner took message st1


def steered_ok(mid):
    return {"type": "board.steered", "id": mid, "ok": True}


class SteeredMessagesGetAReply(unittest.TestCase):
    """Delivered is not answered (10 Dec: "what exactly are you busy with?" was steered into a Claude run, read between
    two tool calls, and never answered; the steered row stayed bare). The board follows the run's log for every engine:
    the reply goes under the steered row, an agent that works past the message is reminded, and a message still
    without a reply when the run ends goes again as the thread's very next message."""

    def setUp(self):
        self._state, self._procs = store.state, dict(store.procs)
        self._tail, self._start, self._sum, self._dec = runs.tail, runs.start_run, summaries.summarize, decisions.decide_next
        self.started = []
        runs.start_run = lambda tid, m: self.started.append(m["id"])
        summaries.summarize = lambda msg: None
        decisions.decide_next = lambda *a, **k: None
        store.state = {"threads": {}, "messages": [], "permissions": []}
        store.procs.clear()

    def tearDown(self):
        runs.tail, runs.start_run, summaries.summarize, decisions.decide_next = self._tail, self._start, self._sum, self._dec
        store.state = self._state
        store.procs.clear(); store.procs.update(self._procs)

    def run_with(self, engine, events, run_state="running", more=(), **sm_fields):
        """One run of thread T1 on engine reads events; st1 (and the ids in more) were handed to its runner."""
        d = pathlib.Path(tempfile.mkdtemp(dir=TMP, prefix=f"reply-{engine}-"))
        store.state["threads"]["T1"] = {"title": "x", "cwd": str(TMP), "engine": engine, "run": "running",
                                        "status": "working", "mode": "default", "driver": "board", "options": [],
                                        "runner": True, "runnerEngine": engine, "steerDir": str(d),
                                        "stopFile": str(d / "stop")}
        msg = {"id": "run1", "thread": "T1", "text": "deploy the pilot", "at": store.now(), "state": run_state}
        sm = {"id": "st1", "thread": "T1", "text": "what exactly are you busy with?", "at": store.now(),
              "state": "steering", **sm_fields}
        store.state["messages"] += [msg, sm]
        for mid in more:
            store.state["messages"].append({"id": mid, "thread": "T1", "text": f"and {mid}?", "at": store.now(),
                                            "state": "steering"})
        store.procs["T1"] = object()
        lines = [json.dumps(e) for e in events]
        runs.tail = lambda path, pid: iter(lines)
        runs.read_run("T1", msg, 999_999, TMP / "none.jsonl")
        return msg, sm, d

    def message(self, mid):
        return next(m for m in store.state["messages"] if m["id"] == mid)

    # what each engine's log looks like
    @staticmethod
    def claude_text(text, sub=False):
        return {"type": "assistant", "parent_tool_use_id": "toolu_1" if sub else None,
                "message": {"content": [{"type": "text", "text": text}]}}

    @staticmethod
    def claude_tool(sub=False):
        return {"type": "assistant", "parent_tool_use_id": "toolu_1" if sub else None,
                "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "scp a b"}}]}}

    @staticmethod
    def claude_took_in(text, mid="st1"):
        return {"type": "user", "isReplay": True, "uuid": "u-" + mid,
                "message": {"role": "user", "content": [{"type": "text", "text": steer.steered_text(text, mid=mid)}]}}

    @staticmethod
    def item_text(text):
        return {"type": "item.completed", "item": {"type": "agent_message", "text": text}}

    @staticmethod
    def item_tool(kind="command_execution"):
        return {"type": "item.started", "item": {"type": kind, "command": "scp a b"}}

    def test_the_agent_is_asked_for_a_reply_marked_with_the_messages_id(self):
        got = steer.steered_text("what is ECB", mid="ab12")
        self.assertIn('"To your message [ab12]:"', got)
        self.assertIn("before your next tool call", got)
        self.assertIn("Reply to it first", got)
        # the mark is not part of the reply shown, markdown around it neither
        self.assertEqual(steer.reply_in("Sure.\n\n**To your message [ab12]:** ECB is the central bank."),
                         ("ab12", "ECB is the central bank."))
        self.assertEqual(steer.reply_in("To your message: the pilot."), ("", "the pilot."))
        self.assertIsNone(steer.reply_in("Waiting for the six items to settle."))

    def test_claude_reply_goes_under_the_steered_row(self):
        msg, sm, d = self.run_with("claude", [
            STEERED_OK, self.claude_tool(),                                  # before Claude read it: doesn't count
            self.claude_took_in("what exactly are you busy with?"),
            self.claude_text("To your message [st1]: I'm installing the pilot on the test VM, stage 2 of 3."),
            self.claude_tool(), self.claude_tool(), self.claude_tool(),
            {"type": "result", "result": "Stage 2 is done.", "total_cost_usd": 0.1}])
        self.assertEqual(sm["state"], "steered")
        self.assertEqual(sm["reply"], "I'm installing the pilot on the test VM, stage 2 of 3.")
        self.assertEqual(list(d.glob("*.json")), [])                     # answered: no reminder
        self.assertEqual((msg["state"], self.started), ("answered", []))

    def test_claude_that_works_past_the_message_is_reminded_then_it_goes_again(self):
        # the run from 10 Dec: read between two tool calls, then six more tool calls and a report without a reply
        msg, sm, d = self.run_with("claude", [
            STEERED_OK, self.claude_took_in("what exactly are you busy with?"),
            self.claude_tool(), self.claude_tool(),
            self.claude_text("This PC's outbound address alternates between two IPs."),
            self.claude_tool(), self.claude_tool(), self.claude_tool(), self.claude_tool(),
            {"type": "result", "result": "Stage 2 is done.", "total_cost_usd": 0.1}])
        reminders = sorted(f.name for f in d.glob("*.json"))
        self.assertEqual(reminders, ["st1-r1.json", "st1-r2.json"])     # after 2 and after 6 tool calls, no more
        r = json.loads((d / "st1-r1.json").read_text(encoding="utf-8"))
        self.assertEqual(r["id"], "st1-r1")
        self.assertIn("what exactly are you busy with?", r["text"])
        self.assertIn("To your message [st1]:", r["text"])
        self.assertEqual((msg["state"], sm["reminded"]), ("answered", 2))
        self.assertEqual((sm["state"], sm.get("resent"), sm.get("now")), ("queued", True, True))
        self.assertEqual(self.started, ["st1"])                          # the very next message, without a click

    def test_a_reply_in_claudes_final_report_counts(self):
        _msg, sm, _d = self.run_with("claude", [
            STEERED_OK, self.claude_took_in("what exactly are you busy with?"),
            {"type": "result", "result": "Done.\n\nTo your message [st1]: the pilot install.", "total_cost_usd": 0.1}])
        self.assertEqual((sm["state"], sm["reply"]), ("steered", "the pilot install."))
        self.assertEqual(self.started, [])

    def test_one_reply_answers_one_message(self):
        # review, 10 Dec: a reply was credited to every message waiting, also one it never answered. Two messages
        # steered into a Codex run: the agent answers st1 and repeats that reply in its report; st2 stays unanswered
        _msg, sm, _d = self.run_with("codex", [
            STEERED_OK, self.item_text("To your message [st1]: the migration, 3 of 5 steps."),
            steered_ok("st2"), self.item_tool(),
            self.item_text("All done.\n\nTo your message [st1]: the migration, 3 of 5 steps.")], more=("st2",))
        st2 = self.message("st2")
        self.assertEqual((sm["state"], sm["reply"]), ("steered", "the migration, 3 of 5 steps."))
        self.assertNotIn("reply", st2)
        self.assertEqual((st2["state"], st2.get("resent")), ("queued", True))
        self.assertEqual(self.started, ["st2"])

    def test_a_reply_without_an_id_answers_the_oldest_message_only(self):
        _msg, sm, _d = self.run_with("pi", [
            STEERED_OK, steered_ok("st2"), self.item_text("To your message: stage 2."),
            self.item_text("To your message: and stage 3 next.")], more=("st2",))
        self.assertEqual((sm["reply"], self.message("st2")["reply"]), ("stage 2.", "and stage 3 next."))
        self.assertEqual(self.started, [])

    def test_codex_and_pi_tool_calls_under_way_dont_count(self):
        # the message reaches the model only after the tool calls it already started: no reminder for those
        _msg, _sm, d = self.run_with("pi", [STEERED_OK, self.item_tool(), self.item_tool(), self.item_tool()])
        self.assertEqual(list(d.glob("*.json")), [])
        # once the model wrote again it has read the message: from there on every tool call counts
        _msg, _sm, d = self.run_with("pi", [STEERED_OK, self.item_tool(), self.item_text("Next step."),
                                           self.item_tool(), self.item_tool()])
        self.assertEqual([f.name for f in d.glob("*.json")], ["st1-r1.json"])

    def test_pi_without_a_reply_is_reminded_and_goes_again(self):
        msg, sm, d = self.run_with("pi", [
            STEERED_OK, self.item_text("Working."), self.item_tool(), self.item_tool(), self.item_text("All done."),
            {"type": "turn.completed", "status": "completed", "total_cost_usd": 0.01}])
        self.assertEqual([f.name for f in d.glob("*.json")], ["st1-r1.json"])
        self.assertEqual((msg["state"], sm["state"], self.started), ("answered", "queued", ["st1"]))

    def test_codex_mcp_tool_calls_count_too(self):
        _msg, _sm, d = self.run_with("codex", [
            STEERED_OK, self.item_text("Looking it up."), self.item_tool("mcp_tool_call"), self.item_tool("mcp_tool_call")])
        self.assertEqual([f.name for f in d.glob("*.json")], ["st1-r1.json"])
        sys.path.insert(0, str(HERE))
        src = (HERE / "board" / "runners" / "codex_runner.py").read_text(encoding="utf-8")
        self.assertIn('if ty == "mcpToolCall":', src)                   # the runner passes them on

    def test_a_sub_agents_steps_are_not_the_agents_reply_or_its_tool_calls(self):
        _msg, sm, d = self.run_with("claude", [
            STEERED_OK, self.claude_took_in("what exactly are you busy with?"),
            self.claude_tool(sub=True), self.claude_tool(sub=True), self.claude_tool(sub=True),
            self.claude_text("To your message [st1]: something a sub-agent says", sub=True)])
        self.assertEqual(list(d.glob("*.json")), [])
        self.assertNotIn("reply", sm)

    def test_a_restart_reads_the_log_again_without_reminding_twice(self):
        # review, 10 Dec: after a board restart the log is read from its start; reminder 1 was sent already
        events = [STEERED_OK, self.claude_took_in("what exactly are you busy with?"), self.claude_tool(),
                  self.claude_tool(), self.claude_tool()]
        _msg, sm, d = self.run_with("claude", events, state="steered", steeredAt="2026-12-10T10:00:00Z", reminded=1)
        self.assertEqual(list(d.glob("*.json")), [])
        self.assertEqual((sm["reminded"], sm["steeredAt"]), (1, "2026-12-10T10:00:00Z"))
        # answered already: the replay keeps the reply and reminds nothing
        _msg, sm, d = self.run_with("claude", [*events, self.claude_text("To your message [st1]: later words.")],
                                    state="steered", reply="first words.", repliedAt="2026-12-10T10:01:00Z")
        self.assertEqual(list(d.glob("*.json")), [])
        self.assertEqual((sm["reply"], sm["repliedAt"]), ("first words.", "2026-12-10T10:01:00Z"))
        self.assertEqual(self.started, [])             # neither replay ended with a report: nothing goes again

    def test_a_turn_only_to_reply_keeps_the_report_as_the_answer(self):
        report = "Stage 2 is done.\nDONE: stage 2\nLEFT: stage 3\nNEEDS YOU: nothing"
        msg, sm, _d = self.run_with("claude", [
            STEERED_OK, {"type": "result", "result": report, "total_cost_usd": 0.1},
            self.claude_took_in("what exactly are you busy with?"),
            {"type": "result", "result": "To your message [st1]: stage 2, done now.", "total_cost_usd": 0.2}])
        self.assertEqual(sm["reply"], "stage 2, done now.")
        self.assertTrue(msg["answer"].startswith("To your message [st1]: stage 2, done now."))
        self.assertIn("DONE: stage 2", msg["answer"])

    # the orchestrator's reply of 11 Dec (18:44Z): a steered message answered by the whole report, closing lines and all
    REPORT_AS_REPLY = ("To your message [st1]: You're right. You asked for the waiting threads to become screens, "
                       "and the change deleted them instead.\n\nOn the number of questions:\n"
                       "- **T146** fixes this in the board.\n  - A \"continue\" without a reason is no longer kept for you.\n"
                       "- **T140, T144:** goal reached.\n\n"
                       "DONE: T132 restores waiting threads as screens first; T146 cuts false questions\n"
                       "LEFT: T132 and T146 builds, then a board restart; T3 bootstrap not applied\n"
                       "NEEDS YOU: Run the T3 bootstrap on subscription 77ee1f9c\n"
                       "GOAL REACHED: no\nCHECKPOINT: approach\n"
                       "OPTION: Bootstrap re-run, check | I re-ran the T3 bootstrap and key copy on subscription "
                       "77ee1f9c. Check the vault, key, secrets, storage and roles read-only again, then start T4 once "
                       "T140 is done.")

    def test_a_reply_that_is_the_whole_report_shows_its_summary_not_its_closing_lines(self):
        summarized = []
        summaries.summarize = lambda m: summarized.append(m["id"])
        msg, sm, _d = self.run_with("claude", [
            STEERED_OK, self.claude_took_in("what exactly are you busy with?"), self.claude_tool(),
            self.claude_text(self.REPORT_AS_REPLY),
            {"type": "result", "result": self.REPORT_AS_REPLY, "total_cost_usd": 2.26}])
        # the reply under the steered row is the prose only, and it points at the run whose report it is
        self.assertTrue(sm["reply"].startswith("You're right."))
        self.assertTrue(sm["reply"].endswith("goal reached."))
        for closing in ("DONE:", "LEFT:", "NEEDS YOU:", "GOAL REACHED:", "CHECKPOINT:", "OPTION:"):
            self.assertNotIn(closing, sm["reply"])
        self.assertEqual(sm["replyIn"], "run1")
        # the run's own answer keeps the whole report: its closing lines are read and its summary is made
        t = store.state["threads"]["T1"]
        self.assertEqual((msg["state"], msg["answer"]), ("answered", self.REPORT_AS_REPLY))
        for _ in range(50):                            # the summary is written in a thread of its own
            if summarized:
                break
            time.sleep(0.05)
        self.assertEqual(summarized, ["run1"])
        self.assertEqual(t["asked"], "Run the T3 bootstrap on subscription 77ee1f9c")   # its NEEDS YOU line, read
        self.assertTrue(t["left"].startswith("T132 and T146 builds"))
        self.assertEqual(self.started, [])

    def test_a_short_reply_does_not_point_at_the_report(self):
        _msg, sm, _d = self.run_with("claude", [
            STEERED_OK, self.claude_took_in("what exactly are you busy with?"),
            self.claude_text("To your message [st1]: the pilot install."),
            {"type": "result", "result": "Done.\nDONE: pilot\nLEFT: nothing\nNEEDS YOU: nothing", "total_cost_usd": 0.1}])
        self.assertEqual(sm["reply"], "the pilot install.")
        self.assertNotIn("replyIn", sm)

    def test_a_reminder_that_cant_be_written_never_breaks_the_run(self):
        self.assertFalse(steer.nudge({"steerDir": str(TMP / "gone" / "steer")}, "st1", "x", 1))

    def test_a_stopped_run_leaves_the_unanswered_message_to_the_user(self):
        msg, sm, _d = self.run_with("claude", [
            STEERED_OK, self.claude_took_in("what exactly are you busy with?"), self.claude_tool()], run_state="stopped")
        self.assertEqual((msg["state"], sm["state"], sm.get("noReply")), ("stopped", "steered", True))
        self.assertEqual(self.started, [])

    def test_the_page_shows_the_reply_and_the_resend(self):
        js = (HERE / "static" / "board.js").read_text(encoding="utf-8")
        self.assertIn("m.state===\"steered\" && m.reply", js)
        self.assertIn("${esc(answerBy(t,m))} · replied in its report", js)      # a reply that is the report: its summary
        self.assertIn("stripSummary(m.reply)", js)              # never its closing lines
        self.assertIn("waiting for its reply", js)
        self.assertIn("no reply in the last run: it goes next", js)


if __name__ == "__main__":
    unittest.main()
