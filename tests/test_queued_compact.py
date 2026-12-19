"""Compaction as a queue item: a message "/compact [instructions]" (and the compact button) is queued like any other
message, for the orchestrator row and for threads; in its turn the engine's own compaction runs instead of the text
going to the agent, and what was queued after it runs afterwards. No agent is ever started: spawn is faked.
Run:  python -I tests\\test_queued_compact.py
"""
import io
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-queued-compact-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import agents, config, intake, peers, runs, steer, store, web
from board.engines import pi as pi_engine
assert config.DATA == TMP, "tests must never touch the real data folder"


class FakeRequest(web.H):
    def _browser(self):
        return True

    def _agent(self):
        return ""

    def __init__(self, path, body, user=True):
        raw = json.dumps({"via": "typed", **body}).encode()
        self.path, self.rfile = path, io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}"}
        if user:
            self.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        self.out = None

    def _json(self, code, obj):
        self.out = (code, obj)


def post(path, body, user=True):
    r = FakeRequest(path, body, user)
    r.do_POST()
    return r.out


class FakeProc:
    """A compaction process: it ends when the test says so, writing what the engine would have logged."""
    pid = 4242

    def __init__(self, log_path, ok_line):
        self.log_path, self.ok_line, self.done = log_path, ok_line, threading.Event()

        self.waiting = threading.Event()

    def wait(self, timeout=None):
        self.worker = threading.current_thread()
        self.waiting.set()
        self.done.wait(10)
        self.log_path.write_text(self.ok_line, encoding="utf-8")
        return 0


class Base(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        config.LOGS.mkdir(parents=True, exist_ok=True)
        self.started, self.spawned = [], []
        real_start = runs.start_run

        def fake_start(tid, msg):               # a compaction goes the real way; an ordinary message is only recorded
            if msg.get("compact"):
                return real_start(tid, msg)
            self.started.append(msg["text"])
            msg["state"] = "running"
            store.procs[tid] = object()

        def fake_spawn(args, cwd, log_path, env, prompt=None):
            eng = store.state["threads"][self.tid]["engine"]
            p = FakeProc(log_path, '{"type": "board.compacted", "ok": true}\n' if eng in ("codex", "pi")
                         else '{"type": "result", "is_error": false}')
            self.spawned.append((args, p))
            return p

        for mod, name, fake in ((runs, "start_run", fake_start), (runs, "spawn", fake_spawn),
                                (peers, "started", lambda pid: None),
                                (agents, "claude_settings", lambda hook=True: "{}"),
                                (agents, "find_codex", lambda: "codex"),
                                (pi_engine, "args", lambda tid, t, run_id: ["pi", "--mode", "rpc"]),
                                (agents, "pi_gate", lambda tid, run_id: {})):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)
        self.addCleanup(self.no_compaction_left)

    def no_compaction_left(self):
        self.assertFalse([p for _, p in self.spawned if not p.done.is_set()], "a compaction was left running")

    def thread(self, tid="T1", engine="claude", **kw):
        self.tid = tid
        sid = {"codex": "codex_sid", "pi": "pi_sid"}.get(engine, "ccid")
        store.state["threads"][tid] = {"id": tid, "title": "t", "cwd": str(TMP), "driver": "board", "engine": engine,
                                       "status": "need", "needs": "", "run": "idle", sid: "sess-1", **kw}
        return store.state["threads"][tid]

    def busy(self, tid="T1"):
        store.procs[tid] = object()           # a run is going: whatever is sent now waits in the queue

    def finish_run(self, tid="T1"):
        """The current ordinary run ends: as read_run does, the next queued message starts."""
        store.procs.pop(tid, None)
        for m in store.state["messages"]:
            if m["thread"] == tid and m["state"] == "running":
                m["state"] = "answered"
        nxt = runs._next_queued(tid)
        if nxt:
            runs.start_run(tid, nxt)

    def end_compaction(self, k=-1):
        # The result is recorded before the next queued message starts. Wait for both.
        proc = self.spawned[k][1]
        proc.done.set()
        self.assertTrue(proc.waiting.wait(5), "compaction worker did not start")
        proc.worker.join(5)
        self.assertFalse(proc.worker.is_alive(), "compaction worker did not finish")

    def msgs(self, tid="T1"):
        return [m for m in store.state["messages"] if m["thread"] == tid]


class QueueOrder(Base):
    def run_order(self, tid):
        if tid == "ORCH":
            # This pins the main lane's queue order (message, /compact, message). A busy ORCH otherwise hands typed
            # messages to its parallel intake lane at once; that path is covered in test_orch_intake.py.
            self.addCleanup(setattr, intake, "enabled", intake.enabled)
            intake.enabled = lambda: False
        self.thread(tid)
        self.busy(tid)
        for text in ("first", "/compact keep the parser decisions", "second"):
            out = post("/api/send", {"thread": tid, "text": text, "by": "you"})
            self.assertEqual(out[0], 200, out)
            self.assertTrue(out[1].get("queued"), out)
        c = next(m for m in self.msgs(tid) if m.get("compact"))
        self.assertEqual(c["state"], "queued")
        self.assertEqual(c["compactWith"], "keep the parser decisions")
        self.finish_run(tid)                                    # the run that was going ends: "first" starts
        self.assertEqual(self.started, ["first"])
        self.finish_run(tid)                                    # "first" ends: the compaction, not "second"
        self.assertEqual(self.started, ["first"])
        self.assertEqual(len(self.spawned), 1)
        args = self.spawned[0][0]
        self.assertEqual(args[1:3], ["-p", args[2]])
        self.assertTrue(args[2].startswith("/compact "), args)
        self.assertIn("keep the parser decisions", args[2])     # the user's instructions go with the board's prompt
        self.assertIn("--resume", args)
        self.assertEqual(c["state"], "running")
        self.assertEqual(store.state["threads"][tid]["run"], "running")
        self.end_compaction()                           # compacted: "second" runs on the compacted conversation
        self.assertEqual(c["state"], "answered")
        self.assertEqual(c["title"], "conversation compacted")
        self.assertIn("compacted", c["answer"])
        self.assertEqual(self.started, ["first", "second"])
        return args[2]

    def test_thread(self):
        prompt = self.run_order("T1")
        self.assertNotIn("orchestrator conversation hard", prompt)

    def test_orchestrator_row(self):
        prompt = self.run_order("ORCH")
        self.assertIn("orchestrator conversation hard", prompt)   # same hard prompt as the button's

    def test_a_message_sent_during_the_compaction_waits_for_it(self):
        self.thread()
        code, body = post("/api/send", {"thread": "T1", "text": "/compact", "by": "you"})
        try:
            self.assertEqual(code, 200, body)
            self.assertTrue(body.get("ok"), body)
            self.assertTrue(body.get("queued"), body)
            self.assertTrue(body.get("compact"), body)
            mid = body.get("id")
            self.assertTrue(mid, body)
            self.assertEqual((body["message"]["id"], body["message"]["thread"]), (mid, "T1"))
            self.assertTrue(body["message"].get("compact"), body)
            self.assertEqual(body["thread"]["id"], "T1")
            self.assertEqual(len(self.spawned), 1)
            code2, body2 = post("/api/send", {"thread": "T1", "text": "go on", "by": "you"})
            self.assertEqual(code2, 200, body2)
            self.assertTrue(body2.get("ok"), body2)
            self.assertTrue(body2.get("queued"), body2)
            self.assertEqual((body2["message"]["id"], body2["message"]["thread"], body2["message"]["text"]),
                             (body2.get("id"), "T1", "go on"))
            self.assertEqual(body2["thread"]["id"], "T1")
            self.assertEqual(self.started, [])
        finally:
            if self.spawned and not self.spawned[-1][1].done.is_set():
                self.end_compaction()
        self.assertEqual(self.started, ["go on"])

    def test_compact_twice_is_not_refused_as_a_repeat(self):
        self.thread()
        self.busy()
        self.assertEqual(post("/api/send", {"thread": "T1", "text": "/compact", "by": "you"})[0], 200)
        self.assertEqual(post("/api/send", {"thread": "T1", "text": "/compact", "by": "you"})[0], 200)

    def test_not_a_compact(self):
        for text in ("/compaction please", "please /compact", "/compacted"):
            self.assertIsNone(runs.COMPACT_RE.match(text), text)
        self.assertEqual(runs.COMPACT_RE.match("  /compact\n focus on tests ").group(1), "focus on tests")


class RemoveAndEdit(Base):
    def test_removed_compact_does_not_run(self):
        self.thread()
        self.busy()
        post("/api/send", {"thread": "T1", "text": "/compact", "by": "you"})
        post("/api/send", {"thread": "T1", "text": "next", "by": "you"})
        c = next(m for m in self.msgs() if m.get("compact"))
        self.assertEqual(post("/api/delete", {"id": c["id"]}), (200, {"ok": True}))
        self.finish_run()
        self.assertEqual(self.spawned, [])
        self.assertEqual(self.started, ["next"])

    def test_edit_into_and_out_of_a_compact(self):
        self.thread()
        self.busy()
        post("/api/send", {"thread": "T1", "text": "hello", "by": "you"})
        m = self.msgs()[0]
        post("/api/edit", {"id": m["id"], "text": "/compact short please"})
        self.assertTrue(m.get("compact"))
        self.assertEqual(m["compactWith"], "short please")
        post("/api/edit", {"id": m["id"], "text": "hello again"})
        self.assertNotIn("compact", m)

    def test_send_now_never_steers_it_as_text(self):
        t = self.thread(runner=True, steerDir=str(TMP), runnerEngine="claude")
        self.busy()
        c = runs.compact_message("T1")
        self.assertTrue(steer.can_steer("T1", t, {"text": "hi"}))
        self.assertFalse(steer.can_steer("T1", t, c))


class Engines(Base):
    def test_codex_uses_its_own_compaction(self):
        self.thread(engine="codex")
        post("/api/send", {"thread": "T1", "text": "/compact keep the API notes", "by": "you"})
        args = self.spawned[0][0]
        self.assertTrue(args[-2].endswith("codex_runner.py"), args)
        cfg = json.loads(pathlib.Path(args[-1]).read_text(encoding="utf-8"))
        self.assertTrue(cfg["compact"])
        self.assertIn("keep the API notes", cfg["compact_prompt"])
        self.assertEqual(cfg["text"], "")                       # never "/compact" as text
        self.end_compaction()
        self.assertEqual(self.msgs()[0]["title"], "conversation compacted")

    def test_pi_uses_its_own_compaction(self):
        self.thread(engine="pi")
        post("/api/send", {"thread": "T1", "text": "/compact", "by": "you"})
        args = self.spawned[0][0]
        self.assertTrue(args[-2].endswith("steer_runner.py"), args)
        cfg = json.loads(pathlib.Path(args[-1]).read_text(encoding="utf-8"))
        self.assertTrue(cfg["compact"])
        self.assertEqual(cfg["text"], "")
        self.end_compaction()
        self.assertEqual(self.msgs()[0]["state"], "answered")

    def test_an_engine_without_compaction_says_so_on_the_item(self):
        self.thread(engine="other")
        self.busy()
        post("/api/send", {"thread": "T1", "text": "/compact", "by": "you"})
        post("/api/send", {"thread": "T1", "text": "after", "by": "you"})
        self.finish_run()
        c = self.msgs()[0]
        self.assertEqual(self.spawned, [])                      # nothing went to the agent
        self.assertEqual(c["state"], "failed")
        self.assertIn("other has no compaction", c["answer"])
        self.assertEqual(self.started, ["after"])               # and the queue goes on

    def test_no_conversation_yet_says_so(self):
        t = self.thread()
        t["ccid"] = ""
        post("/api/send", {"thread": "T1", "text": "/compact", "by": "you"})
        c = self.msgs()[0]
        self.assertEqual(c["state"], "failed")
        self.assertIn("no conversation to compact yet", c["answer"])


class Button(Base):
    def test_idle_compacts_at_once(self):
        self.thread()
        out = post("/api/compact", {"thread": "T1"})
        self.assertEqual(out, (200, {"ok": True, "queued": False}))
        self.assertEqual(len(self.spawned), 1)
        c = self.msgs()[0]
        self.assertTrue(c["compact"])
        self.assertEqual(c["state"], "running")
        self.end_compaction()
        self.assertEqual(c["title"], "conversation compacted")

    def test_busy_queues_the_same_item(self):
        self.thread()
        self.busy()
        out = post("/api/compact", {"thread": "T1"})
        self.assertEqual(out, (200, {"ok": True, "queued": True}))
        out = post("/api/compact", {"thread": "T1"})            # a second click doesn't queue another
        self.assertTrue(out[1].get("already"))
        self.assertEqual(len([m for m in self.msgs() if m.get("compact")]), 1)
        self.finish_run()
        self.assertEqual(len(self.spawned), 1)
        self.end_compaction()

    def test_orchestrator_button(self):
        self.thread("ORCH")
        self.busy("ORCH")
        self.assertTrue(post("/api/compact", {"thread": "ORCH"})[1]["queued"])
        self.finish_run("ORCH")
        self.assertIn("orchestrator conversation hard", self.spawned[0][0][2])
        self.end_compaction()


class Page(unittest.TestCase):
    def test_page_shows_the_chip_and_never_disables_the_button_for_a_run(self):
        js = (HERE / "static" / "board.js").read_text(encoding="utf-8")
        self.assertIn('class="q-chip"', js)
        self.assertIn('cmk.disabled=!connected||!onBoard;', js)
        self.assertIn('name:"compact"', js)                     # "/compact" in the "/" picker


if __name__ == "__main__":
    unittest.main()
