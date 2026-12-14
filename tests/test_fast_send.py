"""Sending a message is answered at once, and the page shows it at once.

13 Dec: a message sent from the page took seconds to show as sent. Measured on a copy of the real data (450 threads,
12 MB state.json), the request spent its time in: the process-table lookup that tells the user's browser from an agent
(0.1-1.2 s, on every send), one to three full writes of state.json under the lock (0.25-1.5 s each), the whole page
state dumped for the open page on every change (0.4 s), ORCH's prompt, the transcript folder walk and the spawn of the
run (1-4 s: start_run ran inside the request), and ORCH's "stop asking about this thread" (another write).
Now: the message is queued and pushed to the open pages by its thread alone, the reply goes out, and the rest (ORCH's
note, the run's start) follows in a thread of its own; state.json is written by its own thread, one write for a burst
of changes, in pieces the other threads can run between; the lookup of who is on the other end of a connection is
remembered for the same process and the same set of agent runs. The page draws the message as "sending…" at the click,
and marks it "not sent: why" when it was refused.
Run:  python -I tests\\test_fast_send.py
"""
import http.client
import json
import os
import pathlib
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-fast-send-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import config, payload, peers, runs, store, web
assert config.DATA == TMP, "tests must never touch the real data folder"

from test_index_ui import NODE, afunc, const, func
from test_open_questions import BROWSER, NO_SANDBOX


def thread(tid="T01", **kw):
    return {"id": tid, "title": tid.lower(), "driver": "board", "status": "need", "run": "idle", "needs": "", "options": [],
            "updated": "2026-12-13T10:00:00Z", "kind": "work", "cwd": str(TMP), **kw}


class AsyncMode(unittest.TestCase):
    """What the running board does (app.main turns these on); the suite's default is the synchronous one."""
    def setUp(self):
        self.saved = (web.SYNC_SEND, store.SYNC_SAVE)
        web.SYNC_SEND, store.SYNC_SAVE = False, False

    def tearDown(self):
        store.flush()
        web.SYNC_SEND, store.SYNC_SAVE = self.saved


class SendAnswersAtOnce(AsyncMode):
    @classmethod
    def setUpClass(cls):
        from http.server import ThreadingHTTPServer
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        super().setUp()
        self.saved_start, self.release = runs.start_run, threading.Event()
        self.started: list[str] = []
        self.running = threading.Event()

        def slow_start(tid, m):                  # a run that takes its time to get ready (the prompt, the spawn)
            self.started.append(m["id"])
            self.running.set()
            self.release.wait(30)
            store.procs[tid] = type("P", (), {"pid": 43409})()    # registered once it is up, as launch() does
        runs.start_run = slow_start
        with store.lock:
            store.state["threads"]["T01"] = thread()
            store.state["messages"] = []

    def tearDown(self):
        self.release.set()
        time.sleep(0.2)
        runs.start_run = self.saved_start
        with store.lock:
            store.procs.pop("T01", None)
            store.state["threads"].pop("T01", None)
            store.state["messages"] = []
        super().tearDown()

    def send(self, text, tid="T01", **extra):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/api/send", body=json.dumps({"thread": tid, "text": text, "by": "you", **extra}),
                  headers={"Host": f"127.0.0.1:{config.PORT}", "Origin": f"http://127.0.0.1:{config.PORT}",
                           "Content-Type": "application/json", "Cookie": f"{web.COOKIE}={config.SESSION}"})
        r = c.getresponse()
        out = (r.status, json.loads(r.read() or b"{}"))
        c.close()
        return out

    def test_the_reply_does_not_wait_for_the_run_to_start(self):
        st, j = self.send("do the next thing")
        self.assertEqual((st, j["ok"]), (200, True))
        self.assertTrue(j["id"] and j["ref"], "the answer names the message: that is what the page shows as delivered")
        self.assertTrue(self.running.wait(5), "the run is started after the reply, in a thread of its own")
        self.assertFalse(self.release.is_set(), "the reply came while the run was still being made ready")
        with store.lock:
            msgs = [m for m in store.state["messages"] if m["thread"] == "T01"]
        self.assertEqual([m["text"] for m in msgs], ["do the next thing"])
        self.assertEqual(self.started, [msgs[0]["id"]])

    def test_the_open_page_has_the_message_before_the_reply(self):
        with store.lock:
            q = payload.feed.subscribe(store.state)
        try:
            q.get(timeout=2)                      # the whole page state, as a page gets it when it connects
            self.send("show me at once")
            pushed = []
            while True:
                try:
                    pushed.append(q.get_nowait())
                except queue.Empty:
                    break
            self.assertTrue(any("show me at once" in p for p in pushed), "the page was sent the message already")
        finally:
            with store.lock:
                payload.feed.unsubscribe(q)

    def test_the_push_of_one_thread_leaves_the_others_alone(self):
        with store.lock:
            store.state["threads"]["T02"] = thread("T02")
            q = payload.feed.subscribe(store.state)
        try:
            q.get(timeout=2)
            with store.lock:
                store.state["threads"]["T02"]["needs"] = "changed behind the push's back"
            self.send("only T01")
            got = ""
            while True:
                try:
                    got += q.get_nowait()
                except queue.Empty:
                    break
            self.assertIn("only T01", got)
            self.assertNotIn("changed behind the push's back", got, "T02 waits for its own save, it is not looked at again")
            with store.lock:
                store.save_and_push()
            self.assertIn("changed behind the push's back", q.get(timeout=2), "and the next full save sends it")
        finally:
            with store.lock:
                payload.feed.unsubscribe(q)
                store.state["threads"].pop("T02", None)

    def test_a_second_send_while_the_run_is_made_ready_does_not_start_another(self):
        self.send("first")
        self.assertTrue(self.running.wait(5))
        st, _ = self.send("second")
        self.assertEqual(st, 200)
        self.release.set()
        deadline = time.time() + 5
        while time.time() < deadline and len(self.started) < 1:
            time.sleep(0.05)
        time.sleep(0.5)
        self.assertEqual(len(self.started), 1, "one run for the thread; the second message waits in its queue")
        with store.lock:
            self.assertEqual([m["state"] for m in store.state["messages"] if m["thread"] == "T01"][1], "queued")

    def test_a_message_the_page_sends_again_is_taken_once(self):
        # the page keeps it in its outbox until the board answered, and sends it again after a lost answer or a reload
        first = self.send("only once", cid="c1abcdef")
        self.assertEqual(first[0], 200)
        self.release.set()
        time.sleep(0.3)
        again = self.send("only once", cid="c1abcdef")
        self.assertEqual((again[0], again[1]["duplicate"], again[1]["id"]), (200, True, first[1]["id"]), "the same message, named by its id")
        self.assertTrue(self.send("only once (edited)", cid="c1abcdef")[1]["duplicate"])
        with store.lock:
            got = [m for m in store.state["messages"] if m["thread"] == "T01"]
        self.assertEqual([(m["text"], m["cid"]) for m in got], [("only once", "c1abcdef")])

    def test_an_id_that_is_not_one_is_ignored(self):
        self.assertEqual(self.send("a", cid="x y")[0], 200)
        with store.lock:
            self.assertNotIn("cid", store.state["messages"][-1])

    def post_raw(self, path, body, cookie=True):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Host": f"127.0.0.1:{config.PORT}", "Origin": f"http://127.0.0.1:{config.PORT}", "Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        c.request("POST", path, body=json.dumps(body), headers=headers)
        r = c.getresponse()
        out = (r.status, json.loads(r.read() or b"{}"))
        c.close()
        return out

    def get_json(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", path, headers={"Host": f"127.0.0.1:{config.PORT}", "Cookie": f"{web.COOKIE}={config.SESSION}"})
        r = c.getresponse()
        out = (r.status, json.loads(r.read() or b"{}"))
        c.close()
        return out

    def test_every_answer_is_traced_accepted_with_the_id_and_refused_with_the_reason(self):
        web.SEND_LOG.clear()
        st, j = self.send("trace me", cid="ctrace001")
        st2, _ = self.send("nobody home", tid="T99", cid="ctrace002")
        self.assertEqual((st, st2), (200, 400))
        ok, bad = list(web.SEND_LOG)[-2:]
        self.assertEqual((ok["decision"], ok["status"], ok["id"], ok["cid"], ok["who"]), ("send-accepted", 200, j["id"], "ctrace001", "page"))
        self.assertEqual((bad["decision"], bad["status"], bad["cid"]), ("send-refused", 400, "ctrace002"))
        self.assertIn("type a message first", bad["reason"])
        logged = [d for d in store.recent_decisions("T01", 20) if d.get("cid") == "ctrace001"]
        self.assertEqual([d["decision"] for d in logged], ["send-accepted"], "in the decisions log too")
        self.assertEqual(self.get_json("/api/send-log")[1]["sends"][-1]["cid"], "ctrace002")

    def test_an_agents_send_is_traced_as_a_caller_not_the_page(self):
        web.SEND_LOG.clear()
        self.assertEqual(self.post_raw("/api/send", {"thread": "T01", "text": "x"}, cookie=False)[0], 200)
        self.assertEqual(web.SEND_LOG[-1]["who"], "caller")

    def test_a_send_that_breaks_halfway_is_answered_and_traced_not_dropped(self):
        web.SEND_LOG.clear()
        real = payload.repeat

        def boom(*a):
            raise RuntimeError("disk full")
        payload.repeat = boom
        try:
            st, j = self.send("it breaks", cid="cbreak001")
        finally:
            payload.repeat = real
        self.assertEqual(st, 500)
        self.assertIn("kept and sent again", j["error"])
        self.assertIn("RuntimeError", j["error"])
        self.assertEqual((web.SEND_LOG[-1]["decision"], web.SEND_LOG[-1]["status"]), ("send-refused", 500))
        self.assertEqual(self.send("it breaks", cid="cbreak001")[0], 200, "sent again by the page: taken")

    def test_what_the_page_reports_goes_into_the_log_and_only_the_page_may(self):
        web.SEND_LOG.clear()
        st, j = self.post_raw("/api/send-trace", {"entries": [{"ev": "timeout", "id": "cabc123456", "tid": "T01", "n": 1,
                                                                "why": "the board didn't answer in time", "at": "2026-12-14T00:00:00Z"}]})
        self.assertEqual((st, j["n"]), (200, 1))
        self.assertEqual((web.SEND_LOG[-1]["decision"], web.SEND_LOG[-1]["event"], web.SEND_LOG[-1]["cid"]), ("send-client", "timeout", "cabc123456"))
        self.assertEqual(self.post_raw("/api/send-trace", {"entries": []}, cookie=False)[0], 403)
        self.assertEqual(self.post_raw("/api/send-trace", {"entries": "x"})[0], 400)

    def test_a_click_is_answered_at_once_and_traced_like_a_message(self):
        web.SEND_LOG.clear()
        st, j = self.post_raw("/api/status", {"thread": "T01", "status": "done", "by": "you", "cid": "cclick0001"})
        self.assertEqual((st, j), (200, {"ok": True}))
        self.assertEqual(self.post_raw("/api/status", {"thread": "T99", "status": "done", "by": "you", "cid": "cclick0002"})[0], 400)
        ok, bad = list(web.SEND_LOG)[-2:]
        self.assertEqual((ok["decision"], ok["status"], ok["cid"], ok["thread"]), ("status-accepted", 200, "cclick0001", "T01"))
        self.assertEqual((bad["decision"], bad["status"]), ("status-refused", 400))
        self.assertIn("unknown thread", bad["reason"])
        with store.lock:
            self.assertEqual(store.state["threads"]["T01"]["status"], "done")

    def test_a_click_that_starts_a_run_does_not_wait_for_it(self):
        web.SEND_LOG.clear()
        st, j = self.post_raw("/api/continue", {"thread": "T01", "cid": "ccont00001"})
        self.assertEqual((st, j), (200, {"ok": True}))
        self.assertTrue(self.running.wait(5), "the run is made ready after the answer")
        self.assertFalse(self.release.is_set())
        self.assertEqual((web.SEND_LOG[-1]["decision"], web.SEND_LOG[-1]["thread"]), ("continue-accepted", "T01"))

    def test_the_same_words_twice_from_the_page_are_two_messages_but_a_repeat_without_its_id_is_not(self):
        self.release.set()
        a = self.send("continue", cid="ctwice0001", via="typed")
        b = self.send("continue", cid="ctwice0002", via="typed")
        self.assertEqual((a[0], b[0]), (200, 200), "meant twice: the second is never refused")
        with store.lock:
            self.assertEqual([m["text"] for m in store.state["messages"] if m["thread"] == "T01"], ["continue", "continue"])
        self.assertEqual(self.post_raw("/api/send", {"thread": "T01", "text": "continue", "by": "you"})[0], 409, "a repeat without the page's id is still held")

    def create(self, **kw):
        body = {"title": "slow board", "goal": "make one thread", "cwd": str(TMP), "first_message": "do the work", "size": "small", **kw}
        return self.post_raw("/api/threads/new", body)

    def made(self):
        with store.lock:
            return [k for k, t in store.state["threads"].items() if t.get("title") == "slow board"]

    def test_a_new_thread_is_answered_before_its_run_is_ready(self):
        with store.lock:
            for k in self.made():
                store.state["threads"].pop(k)
        st, j = self.create()
        self.assertEqual(st, 200, j)
        self.assertTrue(j["thread"] and not j.get("duplicate"))
        self.assertTrue(self.running.wait(5), "its first run is made ready after the answer")
        self.assertFalse(self.release.is_set(), "the answer came while the run was still being made ready")
        self.assertEqual(self.made(), [j["thread"]])
        self.assertEqual((web.SEND_LOG[-1]["decision"], web.SEND_LOG[-1]["thread"]), ("thread-new-accepted", j["thread"]), "traced like a send")

    def test_the_same_request_again_is_the_same_thread_not_a_new_one(self):
        with store.lock:
            for k in self.made():
                store.state["threads"].pop(k)
        first = self.create()[1]["thread"]
        again = self.create()
        self.assertEqual((again[0], again[1]["thread"], again[1]["duplicate"]), (200, first, True))
        self.assertEqual(self.made(), [first], "three retries, one thread")
        self.assertEqual(self.create(first_message="another task")[1]["thread"] != first, True, "other words: another thread")
        self.assertEqual(self.create(cwd=str(TMP / "sub"))[0], 400)

    def test_an_idempotency_key_names_the_request(self):
        with store.lock:
            for k in self.made():
                store.state["threads"].pop(k)
        a = self.create(idempotency_key="req-0001-abc")[1]["thread"]
        b = self.create(idempotency_key="req-0001-abc", first_message="retried with other words")[1]
        self.assertEqual((b["thread"], b["duplicate"]), (a, True))
        c = self.create(idempotency_key="req-0002-abc")[1]
        self.assertNotEqual(c["thread"], a, "another key: another request")

    def test_a_request_long_after_the_first_is_a_new_thread(self):
        with store.lock:
            for k in self.made():
                store.state["threads"].pop(k)
        first = self.create()[1]["thread"]
        with store.lock:
            store.state["threads"][first]["created"] = store.now()[:-1].replace(store.now()[:4], "2020", 1) + "Z"
        self.assertNotEqual(self.create()[1]["thread"], first)

    def test_requests_that_arrive_together_make_one_thread(self):
        with store.lock:
            for k in self.made():
                store.state["threads"].pop(k)
        out = []
        ths = [threading.Thread(target=lambda: out.append(self.create()[1]["thread"])) for _ in range(6)]
        for t in ths:
            t.start()
        for t in ths:
            t.join(15)
        self.assertEqual(len(set(out)), 1, out)
        self.assertEqual(len(self.made()), 1)

    def test_a_refusal_is_still_the_reply(self):
        self.assertEqual(self.send("x", tid="T99")[0], 400)                    # no such thread
        self.assertEqual(self.send("again")[0], 200)
        self.assertEqual(self.send("again")[0], 409)                           # the same words twice: refused, as before
        self.assertEqual(len(self.started) <= 1, True)


class StateWriter(AsyncMode):
    def setUp(self):
        super().setUp()
        self.calls = 0
        self.real = store.write_state

        def slow(snap=None):
            self.calls += 1
            time.sleep(0.15)
            return self.real(snap)
        store.write_state = slow

    def tearDown(self):
        store.write_state = self.real
        super().tearDown()

    def wait_written(self):
        end = time.time() + 10
        while time.time() < end and (store._dirty.is_set() or store._write_lock.locked()):
            time.sleep(0.05)

    def test_a_save_does_not_wait_for_the_file_and_a_burst_is_one_or_two_writes(self):
        with store.lock:
            store.state["threads"]["TW"] = thread("TW", needs="written")
        t0 = time.monotonic()
        for _ in range(30):
            store.save_and_push()
        self.assertLess(time.monotonic() - t0, 0.12, "30 saves took less than one slow write")
        self.wait_written()
        self.assertLessEqual(self.calls, 4)
        self.assertEqual(json.loads(config.STATE_FILE.read_text(encoding="utf-8"))["threads"]["TW"]["needs"], "written")
        with store.lock:
            store.state["threads"].pop("TW")

    def test_flush_writes_what_is_waiting_and_what_is_written_is_the_state(self):
        with store.lock:
            store.state["threads"]["TF"] = thread("TF", needs="before exit")
            store.state["messages"] = [{"id": f"m{i}", "thread": "TF", "text": "é" * 3 + str(i), "at": "x", "state": "answered"}
                                       for i in range(300)]
        store.write_state = self.real
        store.persist()
        store.flush()
        on_disk = json.loads(config.STATE_FILE.read_text(encoding="utf-8"))
        with store.lock:
            self.assertEqual(on_disk, json.loads(json.dumps(store.state)))
            store.state["threads"].pop("TF")
            store.state["messages"] = []

    def test_a_dump_in_pieces_is_the_same_text_as_one_dump(self):
        for obj in ({"a": list(range(200)), "b": {"x": [1, {"y": "z"}], "w": 1.5}, "c": None, "d": "é"}, list(range(130)),
                    [{"k": i} for i in range(65)], {}, [], 7, "s"):
            self.assertEqual(json.loads(store._dump_chunked(obj)), obj)


class WhoAsksIsRemembered(unittest.TestCase):
    def setUp(self):
        self.saved = (peers.owner, peers.ancestry, peers.started, peers.marked, peers.SUPPORTED)
        peers._seen.clear()
        self.calls = {"ancestry": 0}
        self.start = {500: 111}
        peers.SUPPORTED = True
        peers.owner = lambda c, s: 500
        peers.started = lambda pid: self.start.get(pid)

        def ancestry(pid):
            self.calls["ancestry"] += 1
            return [pid, 400, 300]
        peers.ancestry = ancestry
        peers.marked = lambda pid: ""

    def tearDown(self):
        peers.owner, peers.ancestry, peers.started, peers.marked, peers.SUPPORTED = self.saved
        peers._seen.clear()

    def test_the_same_process_and_the_same_runs_are_looked_up_once(self):
        roots = {300: "T07"}
        self.assertEqual([peers.agent_of(5000 + i, 7820, roots) for i in range(4)], ["T07"] * 4)
        self.assertEqual(self.calls["ancestry"], 1)

    def test_a_browser_is_remembered_as_none_too(self):
        self.assertEqual([peers.agent_of(5000 + i, 7820, {}) for i in range(3)], [""] * 3)
        self.assertEqual(self.calls["ancestry"], 1)

    def test_a_new_set_of_runs_asks_again(self):
        self.assertEqual(peers.agent_of(5000, 7820, {}), "")
        self.assertEqual(peers.agent_of(5001, 7820, {300: "T07"}), "T07")     # a run started, the same process is its child
        self.assertEqual(self.calls["ancestry"], 2)

    def test_a_process_that_took_over_the_number_asks_again(self):
        peers.agent_of(5000, 7820, {})
        self.start[500] = 222                                                  # the same pid, another process
        peers.agent_of(5001, 7820, {})
        self.assertEqual(self.calls["ancestry"], 2)

    def test_what_the_system_cannot_say_is_never_remembered(self):
        peers.owner = lambda c, s: None
        self.assertIsNone(peers.agent_of(5000, 7820, {}))
        self.assertEqual(peers._seen, {})

    def test_an_answer_is_kept_for_a_while_only(self):
        peers.agent_of(5000, 7820, {})
        key = next(iter(peers._seen))
        peers._seen[key] = (peers._seen[key][0] - peers.SEEN_FOR - 1, peers._seen[key][1])
        peers.agent_of(5001, 7820, {})
        self.assertEqual(self.calls["ancestry"], 2)


class FeedPartialUpdate(unittest.TestCase):
    """update_threads: the same updates for the threads named as the full update gives, at the cost of those threads."""
    @staticmethod
    def replay(updates, first):
        """A page's view: the first (full) state, then each update applied as static/board.js applyPush does."""
        view = {"threads": dict(first["threads"]), "messages": {m["id"]: m for m in first["messages"]},
                "order": [m["id"] for m in first["messages"]]}
        for u in updates:
            u = json.loads(u)
            for k, v in (u.get("threads", {}).get("set") or {}).items():
                view["threads"][k] = v
            for m in (u.get("messages", {}).get("set") or []):
                view["messages"][m["id"]] = m
                if m["id"] not in view["order"]:
                    view["order"].append(m["id"])
            if "order" in (u.get("messages") or {}):
                view["order"] = u["messages"]["order"]
                view["messages"] = {i: view["messages"][i] for i in view["order"]}
        return view

    def test_only_the_named_threads_are_dumped_again(self):
        feed = payload.Feed()
        state = {"threads": {"A": thread("A"), "B": thread("B")},
                 "messages": [{"id": "a1", "thread": "A", "text": "one", "at": "t", "state": "queued"},
                              {"id": "b1", "thread": "B", "text": "two", "at": "t", "state": "queued"}],
                 "permissions": []}
        feed.update(state)
        state["messages"][1]["text"] = "B changed"
        state["messages"].append({"id": "a2", "thread": "A", "text": "new in A", "at": "t", "state": "queued"})
        state["threads"]["B"]["needs"] = "B's line"
        part = feed.update_threads(state, {"A"})
        self.assertIn("new in A", part)
        self.assertNotIn("B changed", part)
        self.assertNotIn("B's line", part)
        full = feed.update(state)
        self.assertIn("B changed", full)
        self.assertIn("B's line", full)
        self.assertNotIn("new in A", full, "what the pages have is not sent twice")

    def test_the_pages_end_up_as_a_full_update_would_leave_them(self):
        # ORCH keeps its last 20 messages on the page: a send pushes the oldest of them out of its order
        feed = payload.Feed()
        msgs = [{"id": f"o{i}", "thread": "ORCH", "text": f"m{i}", "at": "t", "state": "answered"} for i in range(25)]
        msgs.insert(10, {"id": "t1", "thread": "T01", "text": "other", "at": "t", "state": "answered", "answer": "a"})
        state = {"threads": {"ORCH": thread("ORCH"), "T01": thread("T01")}, "messages": msgs, "permissions": []}
        feed.update(state)
        first = json.loads(feed.full())
        state["messages"].append({"id": "o25", "thread": "ORCH", "text": "just sent", "at": "t", "state": "queued"})
        part = feed.update_threads(state, {"ORCH"})
        self.assertIn('"order"', part, "an entry went: the order is sent")
        got = self.replay([part], first)
        want = payload.Feed()
        want.update(state)
        self.assertEqual(got["order"], [m["id"] for m in json.loads(want.full())["messages"]])
        self.assertEqual(feed.update(state), "", "nothing is left for the next full update to send")

    def test_a_push_for_a_thread_whose_message_changed_sends_the_change(self):
        feed = payload.Feed()
        state = {"threads": {"A": thread("A")}, "messages": [{"id": "a1", "thread": "A", "text": "one", "at": "t", "state": "queued"}],
                 "permissions": []}
        feed.update(state)
        self.assertEqual(feed.update_threads(state, {"A"}), "")
        state["messages"][0]["state"] = "running"
        self.assertIn("running", feed.update_threads(state, {"A"}))

    def test_partial_thread_views_keep_all_full_page_metadata(self):
        for card in (None, "waiting", "deciding"):
            with self.subTest(card=card):
                state = {"threads": {
                    "A": thread("A", complete=True, left="nothing", needs="the goal looks reached: accept as done"),
                    "ORCH": thread("ORCH"), "B": thread("B", waitingReview="R"),
                    "R": thread("R", kind="review", status="working")},
                    "messages": [{"id": "a0", "thread": "A", "state": "answered", "answer": "old", "at": "t"},
                                 {"id": "a1", "thread": "A", "state": "answered", "answer": "done", "at": "t"}],
                    "permissions": [{"id": "p1", "thread": "A", "state": "allowed", "auto": True}],
                    "orchRounds": {"on": False, "every_min": 30}}
                if card:
                    state["permissions"].append({"id": "p2", "thread": "A", "state": card})
                want = payload.page_state(state)["threads"]
                self.assertEqual(want["A"]["olderCount"], 1)
                self.assertEqual(want["A"]["autoAllowed"], 1)
                self.assertEqual(bool(want["A"].get("acceptReady")), card is None)
                self.assertEqual(want["B"]["effective"]["kind"], "expired:review")
                feed = payload.Feed()
                feed.update(state)
                self.assertEqual(feed.update_threads(state, {"A", "B", "ORCH"}), "")
                state["messages"].append({"id": "a2", "thread": "A", "state": "queued", "text": "next", "at": "t"})
                feed.update_threads(state, {"A"})
                self.assertEqual(json.loads(feed.threads["A"]), payload.page_state(state)["threads"]["A"])
                self.assertEqual(feed.update(state), "", "partial and full updates leave the same page")

    def test_partial_messages_drop_finished_live_text_like_the_full_page(self):
        state = {"threads": {"A": thread("A")},
                 "messages": [{"id": "a1", "thread": "A", "state": "answered", "answer": "done",
                               "summary": "done", "live": "old live text", "at": "t"}]}
        feed = payload.Feed()
        feed.update(state)
        self.assertEqual(feed.update_threads(state, {"A"}), "")
        state["messages"][0]["answer"] = "updated"
        feed.update_threads(state, {"A"})
        self.assertEqual(feed.update(state), "", "the full update must not repair a partial message")


# the page: what a click on send draws and what becomes of it
HAS = "\n".join(["let S={threads:{},messages:[],permissions:[]};", const("sameText"), const("outHas")])


@unittest.skipUnless(NODE, "node is not installed")
class PageMatchesItsMessage(unittest.TestCase):
    has = staticmethod(lambda o, messages: _has(o, messages))

    def test_the_boards_copy_replaces_it(self):
        o = {"id": "c1abc", "tid": "T01", "text": "hello", "at": "2026-12-13T10:00:05.000Z", "state": "sent"}
        self.assertTrue(self.has(o, [{"thread": "T01", "text": "hello ", "at": "2026-12-13T10:00:06Z"}]))
        self.assertFalse(self.has(o, [{"thread": "T01", "text": "hello", "at": "2026-12-13T09:00:00Z"}]), "an older one is another")
        self.assertFalse(self.has(o, [{"thread": "T02", "text": "hello", "at": "2026-12-13T10:00:06Z"}]))

    def test_the_boards_copy_is_known_by_its_id(self):
        o = {"id": "c1abc", "tid": "T01", "text": "hello", "at": "2026-12-13T10:00:05.000Z", "state": "queued"}
        self.assertTrue(self.has(o, [{"thread": "T01", "text": "changed by the board", "at": "2026-12-13T09:00:00Z", "cid": "c1abc"}]))
        self.assertFalse(self.has(o, [{"thread": "T01", "text": "hello", "at": "2026-12-13T10:00:06Z", "cid": "other"}]))


def _has(o, messages):
    r = subprocess.run([NODE, "-"], input=HAS + f"\nS.messages={json.dumps(messages)}; const o={json.dumps(o)};"
                       "console.log(JSON.stringify(outHas(o)));", capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


# in the page's own scope: pick T01, type, click send, and look at the thread's chat at the click and later
SCENARIO = """
(()=>{ const wait=ms=>new Promise(r=>setTimeout(r,ms)); const out={};
  (async()=>{ try{
    for(let i=0;i<60&&!S.threads.T01;i++) await wait(100);
    setView("chat");                                   // the chat view: the page opens on its cards otherwise
    for(let i=0;i<60&&!document.querySelector('tr[data-t="T01"]');i++){ render(); await wait(100); }
    document.querySelector('tr[data-t="T01"]').click(); await wait(300);
    const ta=$("msg"), conv=()=>$("conv").innerText;
    ta.value="hello there"; ta.dispatchEvent(new Event("input"));
    $("orb").click();
    out.atClick={shown:conv().includes("hello there"), sending:conv().includes("sending…"), box:ta.value};
    await wait(1000); out.during={sending:conv().includes("sending…"), thread:sel};
    await wait(3000); out.afterAckSelection=sel;
    // A successful reply to "needs you" intentionally returns to ORCH. Inspect the sent chat, not ORCH's conversation.
    if(sel!=="T01"){ filter="all"; render(); document.querySelector('tr[data-t="T01"]').click(); }
    out.after={text:conv().includes("hello there"), sending:conv().includes("sending…"),
      failed:conv().includes("not sent:"), why:/not sent: ([^\\n]*)/.test(conv())?conv().match(/not sent: ([^\\n]*)/)[1]:"", box:ta.value, failRow:$("out-fail").innerText};
    await wait(6000); out.later={text:conv().includes("hello there")};
    document.title="R"+JSON.stringify(out);
  }catch(e){ document.title="E"+e+" "+JSON.stringify(out); } })(); })();
"""
# two threads: send in the first, switch, send in the second; what the page shows and keeps meanwhile
SCENARIO_TWO = """
(()=>{ const wait=ms=>new Promise(r=>setTimeout(r,ms)); const out={}; const stored=()=>JSON.parse(localStorage.getItem("board.outbox")||"[]");
  (async()=>{ try{
    localStorage.removeItem("board.outbox");
    for(let i=0;i<60&&!(S.threads.T01&&S.threads.T02);i++) await wait(100);
    setView("chat");
    filter="all";                                       // an answered thread leaves "needs you" at once: look in all
    for(let i=0;i<60&&!document.querySelector('tr[data-t="T02"]');i++){ render(); await wait(100); }
    const row=t=>document.querySelector('tr[data-t="'+t+'"]'), conv=()=>$("conv").innerText;
    await wait(1000);                                   // the page settles on the orchestrator first
    row("T01").click(); await wait(300); out.sel1=sel;
    $("msg").value="first one"; $("orb").click();
    row("T02").click(); await wait(300);
    $("msg").value="second one"; $("orb").click();
    await wait(200);
    out.stored=stored().map(o=>o.tid+":"+o.text);
    out.t2=conv().includes("second one")&&conv().includes("sending…");
    out.blocked=document.body.innerText.includes("still sending");
    out.ind=$("out-ind").innerText; out.indShown=!$("out-ind").hidden;
    row("T01").click(); await wait(300);
    out.firstStillThere=conv().includes("first one");
    await wait(4500);
    out.maxInflight=window.__max; out.storedAfter=stored().filter(o=>o.state!=="sent").length; out.keptSent=stored().filter(o=>o.state==="sent").length;
    document.title="R"+JSON.stringify(out);
  }catch(e){ document.title="E"+e+" "+JSON.stringify(out); } })(); })();
"""
# the board never answers the first try: what the page shows, keeps and reports, and that the second try delivers it
SCENARIO_HANG = """
(()=>{ const wait=ms=>new Promise(r=>setTimeout(r,ms)); const out={}; const stored=()=>JSON.parse(localStorage.getItem("board.outbox")||"[]");
  (async()=>{ try{
    localStorage.removeItem("board.outbox");
    for(let i=0;i<60&&!S.threads.T01;i++) await wait(100);
    setView("chat");
    for(let i=0;i<60&&!document.querySelector('tr[data-t="T01"]');i++){ render(); await wait(100); }
    await wait(1000);
    document.querySelector('tr[data-t="T01"]').click(); await wait(300);
    const conv=()=>$("conv").innerText;
    $("msg").value="did this get lost"; $("orb").click();
    await wait(16500);
    out.afterTimeout={fail:$("out-fail").innerText, failShown:!$("out-fail").hidden, bubble:conv(), stored:stored().map(o=>o.state+"|"+o.n+"|"+o.why)};
    await wait(6000);
    out.afterRetry={bubble:conv(), failHidden:$("out-fail").hidden, stored:stored().map(o=>o.state+"|"+o.mid)};
    out.log=sendLog.map(e=>e.ev).join(",");
    await wait(2500);
    out.trace=(window.__trace||[]).flatMap(b=>b.entries.map(e=>e.ev+":"+e.id));
    out.sent=(window.__sent||[]).map(b=>b.cid);
    document.title="R"+JSON.stringify(out);
  }catch(e){ document.title="E"+e+" "+JSON.stringify(out); } })(); })();
"""
SCENARIO_DONE = """
(()=>{ const wait=ms=>new Promise(r=>setTimeout(r,ms)); const out={};
  (async()=>{ try{
    localStorage.removeItem("board.outbox");
    for(let i=0;i<60&&!S.threads.T01;i++) await wait(100);
    setView("chat");
    for(let i=0;i<60&&!document.querySelector('tr[data-t="T01"]');i++){ render(); await wait(100); }
    await wait(1000);
    const row=()=>document.querySelector('tr[data-t="T01"]'), btn=()=>document.querySelector('tr[data-t="T01"] [data-act-status="done"]');
    out.rowBefore=!!row(); out.hasButton=!!btn();
    btn().click();
    await wait(50);                                    // a tiny delay: the next frame
    out.rowAtClick=!!row(); out.bar=$("undo-bar").innerText; out.barShown=!$("undo-bar").hidden;
    await wait(3600);                                  // the board's answer has come
    out.rowAfter=!!row(); out.barAfter=$("undo-bar").innerText;
    out.fail=[...document.querySelectorAll('.optim-fail')].map(e=>e.innerText).join("|");
    out.failBox=$("out-fail").innerText;
    if(window.__MODE__!=="refused"){ const u=document.querySelector("[data-out-undo]"); if(u){ u.click(); await wait(3600); } }
    out.rowEnd=!!row();
    out.bodies=(window.__sent||[]).map(b=>b.status+":"+b.thread);
    out.log=sendLog.map(e=>e.ev).join(",");
    document.title="R"+JSON.stringify(out);
  }catch(e){ document.title="E"+e+" "+JSON.stringify(out); } })(); })();
"""

SCENARIO_QUEUE = """
(()=>{ const wait=ms=>new Promise(r=>setTimeout(r,ms)); const out={};
  (async()=>{ try{
    localStorage.removeItem("board.outbox");
    for(let i=0;i<60&&!S.threads.T01;i++) await wait(100);
    setView("chat"); filter="all";
    for(let i=0;i<60&&!document.querySelector('tr[data-t="T01"]');i++){ render(); await wait(100); }
    await wait(1000);
    document.querySelector('tr[data-t="T01"]').click(); await wait(300);
    const conv=()=>$("conv").innerText, ta=$("msg");
    ta.value="first words"; $("orb").click(); out.box1=ta.value;
    ta.value="second words"; $("orb").click(); out.box2=ta.value;
    out.status=$("p-sub").innerText;
    await wait(100);
    out.conv=conv();
    out.refused=document.body.innerText.includes("still sending");
    await wait(7500);
    out.max=window.__max; out.order=(window.__sent||[]).map(b=>b.text);
    out.stored=JSON.parse(localStorage.getItem("board.outbox")||"[]").filter(o=>o.state!=="sent").length;
    out.after=conv();
    document.title="R"+JSON.stringify(out);
  }catch(e){ document.title="E"+e+" "+JSON.stringify(out); } })(); })();
"""
# a message the page kept before it was reloaded
SCENARIO_RELOAD = """
(()=>{ const wait=ms=>new Promise(r=>setTimeout(r,ms)); const out={};
  (async()=>{ try{
    for(let i=0;i<80&&!window.__sent;i++) await wait(100);
    out.sentCids=(window.__sent||[]).map(b=>b.cid);
    await wait(3600);
    out.storedAfter=JSON.parse(localStorage.getItem("board.outbox")||"[]").filter(o=>o.state!=="sent").length;
    document.title="R"+JSON.stringify(out);
  }catch(e){ document.title="E"+e; } })(); })();
"""
# the board's answer to the send comes after 3 s: 200, or the refusal of "mode"
STUB = """<script>
window.__STATE__=%s; window.__MODE__=%s;
if(window.__MODE__==="reload") localStorage.setItem("board.outbox",JSON.stringify([{id:"cold1abc",tid:"T01",text:"kept from before",at:new Date().toISOString(),extra:{by:"you",via:"typed"},state:"sending"}]));
class EventSource{ constructor(u){ this.readyState=1; setTimeout(()=>{ this.onopen&&this.onopen();
  this.onmessage&&this.onmessage({data:JSON.stringify(Object.assign({full:true},window.__STATE__))}); },0); }
  addEventListener(){} close(){} }
window.EventSource=EventSource;
window.fetch=(u,o)=>{ const send=['/api/send','/api/status','/api/continue'].includes(String(u));
  if(send){ try{ (window.__sent=window.__sent||[]).push(JSON.parse(o.body)); }catch(e){} }
  const rs=(code,obj)=>new Response(JSON.stringify(obj),{status:code,headers:{"Content-Type":"application/json"}});
  if(String(u).includes('/api/send-trace')){ try{ (window.__trace=window.__trace||[]).push(JSON.parse(o.body)); }catch(e){} }
  if(!send) return Promise.resolve(rs(200,{}));
  if(window.__MODE__==="hangonce"&&!window.__hung){ window.__hung=true;     // the first send is never answered: only the page's own abort ends it
    return new Promise((res,rej)=>o.signal.addEventListener("abort",()=>rej(new DOMException("aborted","AbortError")))); }
  window.__cur=(window.__cur||0)+1; window.__max=Math.max(window.__max||0,window.__cur);
  return new Promise(res=>setTimeout(()=>{ window.__cur--; res(window.__MODE__==="refused"?rs(409,{error:"this thread was proposed by an agent"}):rs(200,{ok:true,id:"mTest1"})); },window.__MODE__==="hangonce"?100:3000)); };
navigator.sendBeacon=()=>true;
</script>"""


def page_with(state, mode, scenario=None):
    html = (HERE / "static" / "index.html").read_text(encoding="utf-8")
    js = (HERE / "static" / "board.js").read_text(encoding="utf-8")
    end = js.rstrip().rfind("})();")
    js = js[:end] + (scenario or SCENARIO) + js[end:]
    html = html.replace('href="/static/board.css"', f'href="{(HERE / "static" / "board.css").as_uri()}"')
    data = json.dumps(payload.page_state(state)).replace("</", "<\\/")
    return html.replace('<script src="/static/board.js"></script>',
                        STUB % (data, json.dumps(mode)) + "<script>" + js.replace("</script>", "<\\/script>") + "</script>")


@unittest.skipUnless(NODE and BROWSER, "needs node and Chrome or Edge")
class PageShowsASendAtOnce(unittest.TestCase):
    def drawn(self, mode, scenario=None):
        state = {"threads": {"ORCH": thread("ORCH", title="orchestrator"), "T01": thread("T01", needs="your call"),
                             "T02": thread("T02", needs="your call too")},
                 "messages": [{"id": "m1", "thread": "T01", "text": "start", "at": "2026-12-13T09:00:00Z", "state": "answered",
                               "answer": "done. NEEDS YOU: your call", "answeredAt": "2026-12-13T09:05:00Z"}],
                 "permissions": []}
        with tempfile.TemporaryDirectory(prefix="board-fast-page-") as d:
            page = pathlib.Path(d) / "page.html"
            page.write_text(page_with(state, mode, scenario), encoding="utf-8")
            r = subprocess.run([BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", *NO_SANDBOX,
                                "--allow-file-access-from-files", f"--user-data-dir={pathlib.Path(d) / 'p'}",
                                "--virtual-time-budget=45000", "--window-size=1440,900", "--dump-dom", page.as_uri()],
                               capture_output=True, text=True, encoding="utf-8", timeout=180)
        if os.name != "nt" and "<html" not in r.stdout:
            self.skipTest("the browser on this machine gave no page: it does not run headless here")
        import html as _h
        m = re.search(r"<title>(.*?)</title>", r.stdout, re.S)
        title = _h.unescape(m.group(1)) if m else ""
        self.assertTrue(title.startswith("R"), title or r.stdout[-400:] + r.stderr[-400:])
        return json.loads(title[1:])

    def test_another_thread_is_never_blocked_and_the_outbox_is_kept_in_the_browser(self):
        got = self.drawn("ok", SCENARIO_TWO)
        self.assertEqual(sorted(got["stored"]), ["T01:first one", "T02:second one"], f"both are kept in the browser at once: {got}")
        self.assertTrue(got["t2"], "the second shows as sending in its own thread")
        self.assertFalse(got["blocked"], "no 'still sending your last message'")
        self.assertEqual(got["maxInflight"], 2, "both requests were on their way at the same time")
        self.assertIn("sending 2 messages", got["ind"])
        self.assertTrue(got["indShown"])
        self.assertEqual(got["storedAfter"], 0, "the board has both: nothing is waiting")
        self.assertEqual(got["keptSent"], 2, "what it acknowledged is kept for a while: if the board restarts without it, it is sent again")
        self.assertTrue(got["firstStillThere"], "the first one's bubble is back when you return to its thread")

    def test_a_send_the_board_never_answers_is_kept_shown_traced_and_sent_again(self):
        got = self.drawn("hangonce", SCENARIO_HANG)
        t = got["afterTimeout"]
        self.assertTrue(t["failShown"], "the failure is shown where you type, not only in the thread")
        self.assertIn("didn't answer in time", t["fail"])
        self.assertIn("did this get lost", t["fail"])
        self.assertIn("not sent yet", t["bubble"])
        self.assertEqual(len(t["stored"]), 1, "kept in the browser")
        self.assertTrue(t["stored"][0].startswith("queued|1|"), t["stored"])
        r = got["afterRetry"]
        self.assertIn("sent ✓ · mtest1", r["bubble"].lower(), "delivered, with the board's id for it")
        self.assertTrue(r["failHidden"])
        self.assertEqual(got["sent"][0], got["sent"][1], f"the second try is the same message: the same id: {got}")
        self.assertEqual(got["log"], "queued,attempt,timeout,attempt,delivered")
        self.assertEqual([x.split(":")[0] for x in got["trace"]], ["timeout"], "the timeout is reported to the board's log")

    def test_a_click_on_done_takes_the_thread_off_the_list_at_once_with_an_undo(self):
        got = self.drawn("ok", SCENARIO_DONE)
        self.assertTrue(got["rowBefore"] and got["hasButton"])
        self.assertFalse(got["rowAtClick"], f"gone from needs you before the board has answered: {got}")
        self.assertTrue(got["barShown"])
        self.assertIn("moved to done", got["bar"].lower())
        self.assertIn("undo", got["bar"].lower())
        self.assertFalse(got["rowAfter"], "and it stays gone")
        self.assertIn("✓", got["barAfter"])
        self.assertEqual(got["bodies"], ["done:T01", "need:T01"], "undo is the opposite click, sent like any other")
        self.assertTrue(got["rowEnd"], "back on the list after the undo")
        self.assertEqual(got["log"], "queued,attempt,delivered,undo,queued,attempt,delivered")

    def test_a_refused_click_brings_the_thread_back_with_the_reason_never_silently(self):
        got = self.drawn("refused", SCENARIO_DONE)
        self.assertFalse(got["rowAtClick"])
        self.assertTrue(got["rowAfter"], "it comes back")
        self.assertIn("proposed by an agent", got["fail"], "with the reason, on the thread's row")
        self.assertIn("proposed by an agent", got["failBox"], "and under the text box")
        self.assertIn("not moved to done", got["fail"])

    def test_a_second_message_right_after_the_first_is_queued_behind_it_and_sent_after_it(self):
        got = self.drawn("ok", SCENARIO_QUEUE)
        self.assertEqual((got["box1"], got["box2"]), ("", ""), "both are taken from the box at once")
        self.assertFalse(got["refused"], "never 'still sending your last message'")
        conv = got["conv"].lower()
        self.assertIn("first words", conv)
        self.assertIn("second words", conv)
        self.assertIn("sending…", conv, "the first is on its way")
        self.assertIn("queued · goes out after the one before it", conv, "the second is shown as queued behind it")
        self.assertEqual(got["max"], 1, "one at a time in a thread: the second waits for the first")
        self.assertEqual(got["order"], ["first words", "second words"], "delivered in order")
        self.assertEqual(got["stored"], 0)

    def test_a_message_kept_from_before_a_reload_is_sent_when_the_page_opens(self):
        got = self.drawn("reload", SCENARIO_RELOAD)
        self.assertEqual(got["sentCids"], ["cold1abc"], "sent with the id it was kept under")
        self.assertEqual(got["storedAfter"], 0)

    def test_it_is_in_the_thread_as_sending_at_the_click_and_the_box_is_empty(self):
        got = self.drawn("ok")
        self.assertEqual(got["atClick"], {"shown": True, "sending": True, "box": ""})   # before any answer of the board
        self.assertTrue(got["during"]["sending"])
        self.assertEqual(got["during"]["thread"], "T01", "the pending send never changes the selected chat")
        self.assertEqual(got["afterAckSelection"], "ORCH", "a successful needs-you reply returns to the orchestrator")
        self.assertTrue(got["after"]["text"], "still there once the board said yes (its own copy comes by the push)")
        self.assertFalse(got["after"]["sending"])
        self.assertFalse(got["later"]["text"], "never kept for good")

    def test_a_refusal_marks_it_not_sent_with_the_reason_and_gives_the_words_back(self):
        got = self.drawn("refused")
        self.assertEqual(got["during"]["thread"], "T01", "the pending send never changes the selected chat")
        self.assertEqual(got["afterAckSelection"], "T01", "a refusal keeps the chat selected so its words can be restored")
        self.assertTrue(got["after"]["failed"], got)
        self.assertIn("proposed by an agent", got["after"]["why"])
        self.assertIn("proposed by an agent", got["after"]["failRow"], "the reason is shown under the box, where you typed")
        self.assertEqual(got["after"]["box"], "hello there")
        self.assertTrue(got["later"]["text"], "a refused message stays until it is hidden")


class PageCode(unittest.TestCase):
    def test_the_page_draws_before_it_waits(self):
        send = func("send")
        self.assertIn("outSend(", send)
        self.assertNotIn("post(", send, "send puts the message in the outbox; the outbox sends it")
        self.assertNotIn("sending=true", send)
        self.assertNotIn("still sending", send, "one thread's send never blocks another's")
        drain = afunc("drain")
        self.assertLess(drain.index('o.state="sending"'), drain.index('await (o.path?post(o.path'))
        self.assertIn("cid:o.id", drain, "the board knows the message by the page's id: a repeat is no second message")


if __name__ == "__main__":
    unittest.main()
