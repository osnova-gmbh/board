"""The page gets what it shows, and live updates carry only what changed; buttons say what became of a click.

11 Dec: every change sent the whole state (9.7 MB, 1636 messages) to every open page, and clicks waited for it. The
page now gets per thread its latest answer, what came after it and what waits or runs (the orchestrator's chat: its
last 20 messages); the rest comes from GET /api/messages when the user asks for earlier messages. After the first
whole page state, an update carries only what changed, and the page applies them in order (applyPush).
Also here: a repeat of a text is refused only while the thread hasn't answered it, the row, the chat and the cards mark
a sent button the same way, "stop all agents" holds the stopped threads so their queues don't start, and the line under
the panel's title keeps what a click did through redraws.
Run:  python -I tests\\test_page_payload.py
"""
import copy
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-page-payload-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import config, payload, runs, store, web
assert config.DATA == TMP, "tests must never touch the real data folder"

import test_index_ui as ui           # the page's code, run in node


def msg(i, tid, state="answered", answer=None, text=None, **kw):
    m = {"id": f"m{i}", "thread": tid, "text": text or f"message {i}", "state": state,
         "at": f"2026-12-11T10:{i:02d}:00Z", **kw}
    if answer is not None:
        m["answer"], m["answeredAt"] = answer, f"2026-12-11T10:{i:02d}:30Z"
    return m


def sample():
    msgs = [msg(i, "T1", answer=f"answer {i}") for i in range(1, 6)]            # five answered: only the last is sent
    msgs += [msg(6, "T1", "queued", principal="user"), msg(7, "T2", answer="a"), msg(8, "T2", "deleted"), msg(9, "T2", "running", live="x")]
    msgs += [msg(10 + i, "ORCH", answer="ok") for i in range(25)]                # the orchestrator: its last 20
    msgs += [msg(40, "T3", answer="old", live="old live"), msg(41, "T3", "answered", answer="new", summary="s",
                                                               live="kept 3 minutes")]
    return {"threads": {t: {"id": t, "title": t, "status": "need", "driver": "board"} for t in ("T1", "T2", "T3", "ORCH")},
            "messages": msgs,
            "permissions": [{"id": "p1", "thread": "T1", "state": "waiting", "at": "2026-12-11T10:06:00Z"},
                            {"id": "p2", "thread": "T1", "state": "allowed", "auto": True, "at": "2026-12-11T10:01:00Z"},
                            {"id": "p3", "thread": "T1", "state": "unanswered", "by": "no answer", "at": "2026-12-11T10:01:10Z"},
                            {"id": "p4", "thread": "T1", "state": "unanswered", "by": "no answer", "at": "2026-12-11T10:05:10Z"}],
            "alwaysAllowed": {"tools": []}, "orchEvents": {"pending": []}}


class PageState(unittest.TestCase):
    def test_each_thread_sends_its_latest_answer_what_follows_and_what_waits(self):
        page = payload.page_state(sample())
        ids = [m["id"] for m in page["messages"]]
        self.assertEqual([i for i in ids if i in {f"m{k}" for k in range(1, 7)}], ["m5", "m6"])
        self.assertIn("m9", ids)
        self.assertNotIn("m8", ids)                                       # deleted: never sent
        self.assertEqual(sum(1 for m in page["messages"] if m["thread"] == "ORCH"), payload.ORCH_KEEP)
        self.assertEqual(page["threads"]["T1"]["olderCount"], 4)
        self.assertEqual(page["threads"]["ORCH"]["olderCount"], 25 - payload.ORCH_KEEP)
        self.assertEqual(page["threads"]["T2"]["olderCount"], 0)

    def test_live_text_only_while_it_shows_and_permissions_only_where_they_show(self):
        page = payload.page_state(sample())
        by = {m["id"]: m for m in page["messages"]}
        self.assertEqual(by["m9"]["live"], "x")                           # running
        self.assertNotIn("live", by["m41"])                               # summarized: never shown again
        self.assertEqual(sorted(p["id"] for p in page["permissions"]), ["p1", "p4"])   # waiting; tried under m5
        self.assertEqual(page["threads"]["T1"]["autoAllowed"], 1)
        self.assertNotIn("orchEvents", page)

    def test_the_whole_history_of_one_thread(self):
        st = sample()
        view = payload.thread_view(st, "T1")
        self.assertEqual([m["id"] for m in view["messages"]], [f"m{k}" for k in range(1, 7)])
        self.assertEqual(sorted(p["id"] for p in view["permissions"]), ["p1", "p2", "p3", "p4"])

    def test_much_smaller_than_the_state(self):
        st = sample()
        for m in st["messages"]:
            if m.get("answer") and m["thread"] != "ORCH":
                m["answer"] += "x" * 20000                # T1, T2, T3: 7 long answers, 3 of them sent
        self.assertLess(len(json.dumps(payload.page_state(st))), len(json.dumps(st)) * 0.6)

    def test_done_threads_lazy_load_messages_and_strip_internal_fields(self):
        st = sample()
        st["threads"]["T_DONE"] = {"id": "T_DONE", "title": "finished", "status": "done", "driver": "board",
                                   "updated": "2026-12-11T09:00:00Z", "reviewSeen": {"a": 1}, "reviewFix": {"b": 2},
                                   "reviewRecheck": {}, "reviewOk": {}, "compactions": [1]}
        st["messages"] += [msg(50, "T_DONE", answer="old"), msg(51, "T_DONE", answer="final")]
        page = payload.page_state(st)
        self.assertEqual([m for m in page["messages"] if m["thread"] == "T_DONE"], [])
        td = page["threads"]["T_DONE"]
        self.assertEqual(td["olderCount"], 2)
        self.assertEqual(td["updated"], "2026-12-11T10:51:30Z")
        for k in payload.THREAD_INTERNAL:
            self.assertNotIn(k, td)
        # thread_view still returns full history when opened
        view = payload.thread_view(st, "T_DONE")
        self.assertEqual([m["id"] for m in view["messages"]], ["m50", "m51"])

    def test_thread_compactions_reach_the_state_payload(self):
        st = sample()
        st["threads"]["T1"]["compactions"] = [{"at": "2026-12-11T09:00:00Z", "ok": True, "trigger": "boundary"}]
        st["threads"]["T1"]["lastCompactedAt"] = 123.0
        out = payload.page_state(st)["threads"]["T1"]
        self.assertEqual(out["compactions"][0]["trigger"], "boundary")
        self.assertEqual(out["lastCompactedAt"], 123.0)

    def test_lazy_mode_omits_done_stubs_waiting_and_caps_active_messages(self):
        st = sample()
        st["threads"]["T_DONE"] = {"id": "T_DONE", "title": "closed", "status": "done", "driver": "board", "updated": "2026-12-11T09:00:00Z"}
        st["threads"]["T_WAIT"] = {"id": "T_WAIT", "title": "waiting", "status": "need", "driver": "board",
                                   "waitFor": {"text": "PR #1"}, "goal": "long goal " * 50, "updated": "2026-12-11T09:05:00Z"}
        st["messages"] += [msg(50, "T_DONE", answer="done-a"), msg(51, "T_WAIT", answer="wait-a"),
                           msg(60, "T1", answer="a60"), msg(61, "T1", answer="a61"), msg(62, "T1", answer="a62")]
        lazy = payload.page_state(st, lazy=True)
        self.assertNotIn("T_DONE", lazy["threads"])
        self.assertEqual(lazy["tabCounts"]["done"], 1)
        self.assertEqual(lazy["tabCounts"]["waiting"], 1)
        self.assertTrue(lazy["threads"]["T_WAIT"].get("lazyStub"))
        self.assertNotIn("goal", lazy["threads"]["T_WAIT"])
        self.assertEqual([m for m in lazy["messages"] if m["thread"] == "T_WAIT"], [])
        self.assertEqual(lazy["threads"]["T_WAIT"]["olderCount"], 1)
        t1_ids = [m["id"] for m in lazy["messages"] if m["thread"] == "T1"]
        self.assertEqual(t1_ids, ["m6", "m61", "m62"])
        self.assertEqual(lazy["threads"]["T1"]["olderCount"], 6)

    def test_lazy_waiting_rows_keep_their_question_buttons_and_goal_reached(self):
        st = sample()
        opts = [{"label": "Deploy it", "text": "Deploy to prod now"}, {"label": "Not now", "text": "Leave it for later"}]
        st["threads"]["T_SNOOZED"] = {"id": "T_SNOOZED", "title": "release", "status": "need", "driver": "board",
                                      "needs": "Deploy to prod?", "options": opts, "snoozeUntil": "2099-01-01T00:00:00Z",
                                      "goal": "long goal " * 50, "federationHeld": True}
        st["threads"]["T_REACHED"] = {"id": "T_REACHED", "title": "follow up", "status": "need", "driver": "board",
                                      "complete": True, "waitFor": {"text": "PR #1"}}
        lazy = payload.page_state(st, lazy=True)["threads"]
        snoozed, reached = lazy["T_SNOOZED"], lazy["T_REACHED"]
        self.assertEqual((snoozed["tab"], reached["tab"]), ("waiting", "waiting"))
        self.assertTrue(snoozed["lazyStub"] and reached["lazyStub"])
        self.assertEqual((snoozed["needs"], snoozed["options"]), ("Deploy to prod?", opts))
        self.assertIs(snoozed["federationHeld"], True)        # a message from another board waits for its click
        self.assertNotIn("goal", snoozed)
        # a reached goal waits too: the row offers no "continue" for it
        self.assertIs(reached["complete"], True)

    def test_queued_work_waits_for_dependencies_limits_and_local_approval(self):
        for blocker, tab in (({"waitFor": {"text": "later"}}, "waiting"),
                             ({"limit": {"rest": "budget"}}, "waiting"),
                             ({"limit": {"why": "usage cap"}}, "need"),
                             ({"localWorktreePending": True}, "need"),
                             ({"needs": "Cloud launch interrupted: no session ID"}, "need")):
            state = sample()
            state["permissions"] = []
            state["threads"]["T1"].update(blocker)
            for view in ({}, {"lazy": True}, {"only_tid": "T1"}):
                page = payload.page_state(state, **view)
                row = page["threads"]["T1"]
                self.assertEqual(row["tab"], tab, blocker)
                self.assertNotEqual(row["effective"]["kind"], "activity")
                script = f"S={json.dumps(page)}; console.log(JSON.stringify(tabOf(S.threads.T1)));"
                self.assertEqual(ui.run(script), tab, blocker)

    def test_sqlite_read_recent_messages_and_history_archive_filter(self):
        import tempfile
        from board import threads as bthreads
        from board.db import SqliteBoardStore
        with tempfile.TemporaryDirectory(prefix="board-lazy-db-") as td:
            root = pathlib.Path(td)
            repo = SqliteBoardStore(root / "board.db")
            st = sample()
            repo.write_state(st)
            by_tid, counts = repo.read_recent_messages({"T1": 2, "ORCH": 5}, active_states=payload.ACTIVE)
            self.assertEqual(counts["T1"], 6)
            self.assertEqual([m["id"] for m in by_tid["T1"]], ["m5", "m6"])
            arch = root / "archive-messages"
            arch.mkdir(parents=True)
            (arch / "T99.1.json").write_text("{not valid json", encoding="utf-8")
            (arch / "T1.1.json").write_text(json.dumps([msg(99, "T1", answer="archived")]), encoding="utf-8")
            old_data, old_sf = config.DATA, config.STATE_FILE
            config.DATA, config.STATE_FILE = root, root / "state.json"
            try:
                old_threads = store.state
                with store.lock:
                    store.state = st
                got = bthreads.history_page({"id": "T1", "title": "t1"})
                self.assertTrue(any(m["id"] == "m99" for m in got["messages"]))
            finally:
                with store.lock:
                    store.state = old_threads
                config.DATA, config.STATE_FILE = old_data, old_sf


class Repeats(unittest.TestCase):
    def test_refused_only_while_not_answered(self):
        ms = [msg(1, "T1", answer="a", text="go on")]
        self.assertFalse(payload.repeat(ms, "T1", "go on"))              # answered: a new answer may offer it again
        ms.append(msg(2, "T1", "queued", text="go on"))
        self.assertTrue(payload.repeat(ms, "T1", "go on"))               # waiting: a second click is refused
        self.assertFalse(payload.repeat(ms, "T2", "go on"))
        ms[1]["state"] = "deleted"
        self.assertFalse(payload.repeat(ms, "T1", "go on"))

    def test_the_page_marks_a_button_by_the_same_rule(self):
        js = (ui.const("ACTIVE_ST") + ui.const("sinceAnswer") + ui.const("optSent") + ui.const("optKey") + ui.const("optOnWay")
              + ui.const("optMark") +
              "S.messages=[{id:'a',thread:'T1',text:'go on',state:'answered',answer:'x'}];"
              "const r=[optMark('T1','go on')];"
              "S.messages.push({id:'b',thread:'T1',text:'go on',state:'queued'}); r.push(optMark('T1',' go on '));"
              "S.messages[1].state='running'; r.push(optMark('T1','go on'));"
              "S.messages.push({id:'c',thread:'T1',text:'next',state:'answered',answer:'y'}); r.push(optMark('T1','go on'));"
              "optOnWay.set(optKey('T1','stop'),1); r.push(optMark('T1','stop'));"
              "console.log(JSON.stringify(r));")
        self.assertEqual(ui.run(js), ["", "queued ✓", "running ✓", "running ✓", "sending…"])


class Feed(unittest.TestCase):
    """The page's own applyPush, fed the full state and then every update, ends with exactly the page state."""

    APPLY = ui.func("applyPush")

    def replay(self, states):
        f = payload.Feed()
        q = f.subscribe(states[0])
        pushes = [q.get_nowait()]
        for st in states[1:]:
            f.publish(st)
            while not q.empty():
                pushes.append(q.get_nowait())
        f.unsubscribe(q)
        got = ui.run(self.APPLY + f"let s={{}}; for(const d of {json.dumps([json.loads(p) for p in pushes])}) s=applyPush(s,d);"
                     "console.log(JSON.stringify(s));")
        return got, pushes

    def test_updates_bring_the_page_to_the_same_state(self):
        a = sample()
        b = copy.deepcopy(a)
        b["messages"][5]["state"] = "running"                               # T1's queued message runs
        b["messages"].append(msg(50, "T2", "queued", text="new"))          # a new message
        b["threads"]["T9"] = {"id": "T9", "title": "new thread", "status": "need"}
        c = copy.deepcopy(b)
        c["messages"][5].update(state="answered", answer="done")           # answered: T1's older messages leave
        del c["threads"]["T9"]
        c["messages"] = [m for m in c["messages"] if m["id"] != "m50"]
        c["permissions"][0]["state"] = "allowed"
        got, pushes = self.replay([a, b, c, c])
        want = json.loads(json.dumps(payload.page_state(c)))
        self.assertEqual(got["threads"], want["threads"])
        self.assertEqual([m["id"] for m in got["messages"]], [m["id"] for m in want["messages"]])
        self.assertEqual(got["messages"], want["messages"])
        self.assertEqual(got["permissions"], want["permissions"])
        self.assertTrue(json.loads(pushes[0])["full"])
        self.assertEqual(len(pushes), 3, "an unchanged state sends nothing")
        self.assertLess(len(pushes[1]), len(pushes[0]) / 3)

    def test_lazy_counts_distinguish_new_rows_from_reopened_rows(self):
        state = sample()
        feed = payload.Feed(lazy=True)
        state["threads"]["closed"] = {"id": "closed", "status": "done"}
        listener = feed.subscribe(state)
        self.addCleanup(feed.unsubscribe, listener)
        self.assertEqual(json.loads(listener.get_nowait())["tabCounts"]["done"], 1)
        for tid in ("new", "closed"):
            state["threads"][tid] = {"id": tid, "status": "need"}
            feed.publish_thread(state, tid)
            update = json.loads(listener.get_nowait())
            self.assertEqual(update["tabCounts"], payload.page_state(state, lazy=True)["tabCounts"])
            self.assertEqual(update["tabCounts"]["all"], 5)

    def test_lazy_pages_get_no_page_rebuild_for_done_rows_they_do_not_hold(self):
        state = sample()
        state["threads"]["closed"] = {"id": "closed", "title": "closed", "status": "done", "driver": "board"}
        state["messages"].append(msg(45, "closed", answer="finished"))
        feed = payload.Feed(lazy=True)
        listener = feed.subscribe(state)
        self.addCleanup(feed.unsubscribe, listener)
        self.assertNotIn("closed", json.loads(listener.get_nowait())["threads"])
        # A change elsewhere that isn't published yet: a rebuild of the whole page would carry it along.
        state["threads"]["T2"]["title"] = "renamed, not published yet"
        # A pull request is bound to the closed thread and its summary lands: it stays done, so the lazy page gets nothing.
        state["threads"]["closed"]["prs"] = [{"number": 1424, "state": "merged"}]
        state["messages"][-1]["summary"] = "closed with a summary"
        feed.publish_thread(state, "closed")
        self.assertTrue(listener.empty(), "a done row the lazy page doesn't hold must not rebuild the whole page")
        # A new row and a row reopened from done still reach the page, with totals that match the whole state.
        for tid in ("fresh", "closed"):
            state["threads"][tid] = {**state["threads"].get(tid, {"id": tid, "title": tid}), "status": "need"}
            feed.publish_thread(state, tid)
            update = json.loads(listener.get_nowait())
            self.assertIn(tid, update["threads"]["set"])
            self.assertEqual(update["tabCounts"], payload.page_state(state, lazy=True)["tabCounts"])

    def test_a_page_far_behind_gets_the_whole_state_again(self):
        f = payload.Feed()
        st = sample()
        q = f.subscribe(st)
        for i in range(5):
            st["messages"].append(msg(60 + i, "T2", "queued", text=f"q{i}"))
            f.publish(st)
        f.resync(q)
        self.assertEqual(q.qsize(), 1)
        self.assertEqual(len([m for m in json.loads(q.get_nowait())["messages"] if m["thread"] == "T2"]), 7)

    def test_an_older_board_that_sends_the_whole_state(self):
        got = ui.run(self.APPLY + "console.log(JSON.stringify(applyPush({threads:{A:{}}},{threads:{B:{id:'B'}},messages:[{id:'x'}],permissions:[]})));")
        self.assertEqual(sorted(got["threads"]), ["B"])
        self.assertEqual(got["messages"], [{"id": "x"}])


class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from http.server import ThreadingHTTPServer
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def req(self, method, path, body=None):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, body=json.dumps(body) if body is not None else None,
                  headers={"Host": f"127.0.0.1:{config.PORT}", "Origin": f"http://127.0.0.1:{config.PORT}",
                           "Content-Type": "application/json", "Cookie": f"{web.COOKIE}={config.SESSION}"})
        r = c.getresponse()
        out = (r.status, json.loads(r.read() or b"{}"))
        c.close()
        return out

    def setUp(self):
        with store.lock:
            store.state.clear()
            store.state.update(sample())

    def test_state_and_messages(self):
        st, page = self.req("GET", "/api/state")
        self.assertEqual(st, 200)
        self.assertEqual(page["threads"]["T1"]["olderCount"], 4)
        st, view = self.req("GET", "/api/messages?thread=T1")
        self.assertEqual((st, len(view["messages"])), (200, 6))
        self.assertEqual(self.req("GET", "/api/messages?thread=NOPE")[0], 404)

    def test_tab_requests_and_single_row_preserve_global_counts(self):
        with store.lock:
            store.state["threads"]["T4"] = dict(id="T4", status="done")
            store.state["threads"]["T5"] = dict(id="T5", status="need", hold={"by": "user"})
            store.state["threads"]["T6"] = dict(id="T6", status="need", waitFor={"text": "a review"})
        tabs = {"need": "T1", "working": "T2", "paused": "T5", "waiting": "T6", "done": "T4"}
        expected = self.req("GET", "/api/state?lazy=1")[1]["tabCounts"]
        for tab, tid in tabs.items():
            code, page = self.req("GET", "/api/threads?tab=" + tab)
            self.assertEqual(code, 200)
            self.assertEqual(page["tabCounts"], expected)
            self.assertEqual(len(page["threads"]), expected[tab])
            self.assertEqual(page["threads"][tid]["tab"], tab)
        code, row = self.req("GET", "/api/threads?thread=T6")
        self.assertEqual(code, 200)
        self.assertNotIn("tabCounts", row)

    def test_tab_actions_recheck_waits_and_leave_unselected_holds_alone(self):
        with store.lock:
            threads = store.state["threads"]
            threads["ORCH"]["hold"] = {"by": "user"}
            threads["T1"]["hold"] = {"by": "board"}
            threads["T3"].update(complete=True, updated="shown", slotWait={"msg": "next"})
        # The permission on T1 takes precedence over its hold. T3 now waits for a slot.
        code, reply = self.req("POST", "/api/resume-held", {"tab": "paused", "threads": ["T1"]})
        self.assertEqual((code, reply["resumed"]), (200, []))
        self.assertIn("hold", threads["ORCH"])
        self.assertIn("hold", threads["T1"])
        code, reply = self.req("POST", "/api/accept-done", {"threads": {"T3": "shown"}})
        self.assertEqual((code, reply["closed"]), (200, []))
        self.assertEqual(threads["T3"]["status"], "need")

    def test_a_repeat_is_refused_only_until_it_is_answered(self):
        saved, started = runs.start_run, []
        runs.start_run = lambda tid, m: started.append(m["id"])
        try:
            self.assertEqual(self.req("POST", "/api/send", {"thread": "T2", "text": "message 7", "by": "you"})[0], 200)
            st, j = self.req("POST", "/api/send", {"thread": "T2", "text": "message 7", "by": "you"})
            self.assertEqual(st, 409)
            self.assertIn("already sent", j["error"])
        finally:
            runs.start_run = saved

    def test_stop_all_holds_what_it_stopped(self):
        saved = runs.stop_run
        runs.stop_run = lambda tid: None
        try:
            with store.lock:
                store.state["threads"]["T1"]["run"] = "running"
            st, j = self.req("POST", "/api/stop-all", {})
            self.assertEqual((st, j["stopped"]), (200, ["T1"]))
            with store.lock:
                h = store.state["threads"]["T1"]["hold"]
                queued = [m["state"] for m in store.state["messages"] if m["id"] == "m6"]
            self.assertTrue(h["stop"])
            self.assertEqual(h["by"], "user")
            self.assertEqual(queued, ["queued"])           # the user's own queued message waits for their next word
            self.assertTrue(runs.stop_held(store.state["threads"]["T1"]))
        finally:
            runs.stop_run = saved

    def test_lazy_api_threads_and_resume_held(self):
        saved_run = runs.start_run
        started = []
        runs.start_run = lambda tid, m: started.append((tid, m["text"]))
        try:
            with store.lock:
                store.state["threads"]["T_DONE"] = {"id": "T_DONE", "title": "done", "status": "done", "driver": "board"}
                store.state["threads"]["T1"]["hold"] = {"by": "board", "why": "paused by the board"}
            st, done_page = self.req("GET", "/api/threads?tab=done")
            self.assertEqual(st, 200)
            self.assertIn("T_DONE", done_page["threads"])
            self.assertNotIn("T1", done_page["threads"])
            st, one = self.req("GET", "/api/threads?thread=T1")
            self.assertEqual(st, 200)
            self.assertIn("T1", one["threads"])
            self.assertFalse(one["threads"]["T1"].get("lazyStub"))
            st, res = self.req("POST", "/api/resume-held", {})
            self.assertEqual(st, 200)
            self.assertIn("T1", res["resumed"])
            self.assertTrue(any(tid == "T1" for tid, _ in started))
        finally:
            runs.start_run = saved_run

    def test_resume_held_also_resumes_system_held_threads(self):
        saved_run = runs.start_run
        started = []
        runs.start_run = lambda tid, m: started.append(tid)
        try:
            with store.lock:
                store.state["threads"]["T1"]["hold"] = {"by": "supervisor:desk", "why": "stopped"}
                store.state["threads"]["T2"]["hold"] = {"by": "orchestrator", "why": "waits for the judge"}
                store.state["threads"]["T3"]["hold"] = {"by": "board", "why": "paused by the board"}
            st, res = self.req("POST", "/api/resume-held", {"threads": ["T1", "T2", "T3"]})
            self.assertEqual(st, 200)
            self.assertEqual(set(res["resumed"]), {"T1", "T2", "T3"})
            with store.lock:
                for tid in ("T1", "T2", "T3"):
                    self.assertNotIn("hold", store.state["threads"][tid], tid)
        finally:
            runs.start_run = saved_run


class PanelLine(unittest.TestCase):
    def test_a_redraw_keeps_what_a_click_did(self):
        js = ("const el={textContent:'',dataset:{},style:{},classList:{toggle(){}}}; const $=()=>el;"
              "let errTimer=null, note=null; const setTimeout=()=>0, clearTimeout=()=>{};"
              + ui.func("status") + ui.func("showNote") +
              "status('T1: queued. it starts when the current run ends.'); showNote('');"
              "const a=el.textContent; note.until=0; showNote(''); console.log(JSON.stringify([a, el.textContent]));")
        self.assertEqual(ui.run(js), ["T1: queued. it starts when the current run ends.", ""])

    def test_earlier_messages_merge_with_the_live_ones(self):
        js = (ui.const("ACTIVE_ST") + "const fetched={};" + ui.func("threadMsgs") +
              "S.messages=[{id:'b',thread:'T1',state:'answered',answer:'new'},{id:'c',thread:'T1',state:'queued'}];"
              "fetched.T1={messages:[{id:'a',thread:'T1',state:'answered'},{id:'b',thread:'T1',state:'running'},"
              "{id:'q',thread:'T1',state:'queued'}]};"
              "console.log(JSON.stringify(threadMsgs('T1').map(m=>m.id+':'+m.state)));")
        # a: fetched only; b: its newest form; q: waited then, not now (removed); c: newer than the fetch
        self.assertEqual(ui.run(js), ["a:answered", "b:answered", "c:queued"])


if __name__ == "__main__":
    unittest.main()
