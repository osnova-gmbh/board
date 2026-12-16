"""A message to a busy thread is answered at once, and the page never keeps its send button disabled for good.

11 Dec, right after a restart: the user could not send a follow-up to the orchestrator. The text box took their words,
but the send button stayed disabled: the page disables it while a send is in flight, and the request had no time
limit, so one the board never answered kept it disabled until the page was reloaded.

Covered here: POST /api/send for a thread whose run is going is queued and answered at once (it never waits for a
run to start); the page's post() gives up after its time limit with a plain note; the send button and the text box
depend on nothing but the thread being run from the board and a send being in flight.
Run:  python -I tests\\test_send_never_hangs.py
"""
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-send-never-hangs-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import config, intake, runs, store, web
assert config.DATA == TMP, "tests must never touch the real data folder"

import test_index_ui as ui           # the page's code, run in node


class BusyThreadSend(unittest.TestCase):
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
        from unittest.mock import patch
        self.enterContext(patch.dict(os.environ, BOARD_MOBILE_BEARER_TOKEN=config.SESSION))
        self.addCleanup(setattr, intake.agents, "engine_missing", intake.agents.engine_missing)
        intake.agents.engine_missing = lambda engine: ""
        self.saved_start, self.release = runs.start_run, threading.Event()
        self.saved_offer, self.offered = intake.offer, []
        intake.offer = lambda: self.offered.append(1)    # no real intake run from a test
        self.started = []

        def stuck_start(tid, m):                 # a run start that never comes back on its own
            self.started.append(m["id"])
            self.release.wait(30)
        runs.start_run = stuck_start
        with store.lock:
            store.state["threads"]["ORCH"] = {"id": "ORCH", "title": "orchestrator", "driver": "board",
                                              "status": "working", "run": "running", "pid": 43408}
            store.procs["ORCH"] = type("P", (), {"pid": 43408})()

    def tearDown(self):
        self.release.set()
        runs.start_run = self.saved_start
        intake.offer = self.saved_offer
        with store.lock:
            store.procs.pop("ORCH", None)
            store.state["threads"].pop("ORCH", None)
            store.state["messages"] = [m for m in store.state["messages"] if m["thread"] != "ORCH"]

    def send(self, text, tid="ORCH", request_id=""):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("POST", "/api/send", body=json.dumps({"thread": tid, "text": text, "via": "typed", "by": "you", "request_id": request_id}),
                  headers={"Host": f"127.0.0.1:{config.PORT}", "Origin": f"http://127.0.0.1:{config.PORT}",
                           "Content-Type": "application/json", "Authorization": f"Bearer {config.SESSION}"})
        r = c.getresponse()
        self.retry_after = r.getheader("Retry-After")
        out = (r.status, json.loads(r.read() or b"{}"))
        c.close()
        return out

    def test_replay_precedes_capacity_and_conflicting_reuse_never_dispatches(self):
        from unittest.mock import patch

        first = self.send("durable admission", request_id="stable")
        self.assertEqual(first[0], 200)
        with patch.object(web, "SENDER_LIMIT", 0):
            self.assertEqual(self.send("durable admission", request_id="stable"), first)
            self.assertEqual(self.send("other", request_id="stable"), (409, {"error": "idempotency_conflict"}))
            self.assertEqual(self.send("new"), (429, {"error": "backend_overloaded"}))
            self.assertEqual(self.retry_after, "1")
        with patch.object(web, "GLOBAL_LIMIT", 0):
            self.assertEqual(self.send("new"), (503, {"error": "capacity_unavailable"}))
            self.assertEqual(self.retry_after, "1")
        self.assertEqual(self.offered, [1])

    def test_replay_does_not_hold_state_while_writing_http(self):
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch

        first = self.send("only once", request_id="lost")
        blocked = threading.Event()
        end_headers = web.H.end_headers

        def slow_client(handler):
            blocked.set()
            self.release.wait(5)
            end_headers(handler)

        with patch.object(web.H, "end_headers", slow_client), ThreadPoolExecutor(1) as pool:
            replay = pool.submit(self.send, "only once", request_id="lost")
            try:
                self.assertTrue(blocked.wait(2))
                self.assertTrue(store.lock.acquire(timeout=1), "HTTP replay blocks the whole board")
                store.lock.release()
            finally:
                self.release.set()
            self.assertEqual(replay.result()[1]["id"], first[1]["id"])
            self.assertEqual(len(self.offered), 1)

    def test_blocked_launcher(self):
        self.exercise_send(False)

    def test_blocked_snapshot(self):
        self.exercise_send(True)

    def exercise_send(self, block_snapshot):
        from unittest.mock import patch
        payload = web.payload
        tid = "T624" if block_snapshot else "T625"
        store.state["threads"][tid] = {"id": tid, "driver": "board", "status": "need"}
        store.flush()
        self.addCleanup(store.state["threads"].pop, tid)
        self.addCleanup(store.procs.pop, tid, None)
        self.addCleanup(lambda: store.state["messages"].clear())
        q = payload.feed.subscribe(store.state)
        self.addCleanup(payload.feed.unsubscribe, q)
        q.get(timeout=1)
        blocked = threading.Event()
        write = store._write_snapshot

        def snapshot(snap):
            blocked.set()
            self.release.wait(10)
            return write(snap)

        def launch(thread, msg):
            self.started.append(msg["id"])
            if not block_snapshot:
                blocked.set()
                self.release.wait(10)
            store.procs[thread] = object()

        with patch.object(store, "background", True), patch.object(runs, "start_run", launch), \
                patch.object(store, "_write_snapshot", snapshot if block_snapshot else write), \
                patch.object(web.orch, "user_answered", wraps=web.orch.user_answered) as notify:
            writer = threading.Thread(target=store.flush)
            try:
                if block_snapshot:
                    writer.start()
                    self.assertTrue(blocked.wait(2))
                status, first = self.send("first", tid, "one")
                self.assertEqual(status, 200)
                self.assertTrue(first["queued"])
                self.assertTrue(blocked.wait(2))
                update = json.loads(q.get(timeout=1))
                self.assertEqual(list(update["threads"]["set"]), [tid])
                self.assertEqual(update["messages"]["set"][0]["id"], first["id"])
                self.assertEqual(self.send("first", tid, "one")[1]["id"], first["id"])
                self.assertEqual(self.send("first", tid)[0], 409)
                second = self.send("second", tid, "two")[1]
                self.assertEqual([m["id"] for m in store.load()["messages"] if m["thread"] == tid],
                                 [first["id"], second["id"]])
                with patch.object(store, "record_send", side_effect=OSError):
                    self.assertEqual(self.send("third", tid)[0], 503)
                self.assertFalse(self.release.is_set())
            finally:
                self.release.set()
                if writer.ident:
                    writer.join(3)
                for th in threading.enumerate():
                    if th.name == "after-send-" + tid:
                        th.join(3)
            self.assertEqual(self.started, [first["id"]])
            self.assertEqual([c.args[1] for c in notify.call_args_list], ["first", "second"])
            store.flush()
            self.assertEqual(len([m for m in store.load()["messages"] if m["thread"] == tid]), 2)

    def test_a_follow_up_to_a_running_orchestrator_is_queued_at_once(self):
        t0 = time.monotonic()
        st, j = self.send("I can't send a follow-up")
        self.assertLess(time.monotonic() - t0, 2, "the answer must not wait for the run")
        mid = j.pop("id")
        msg_snap = j.pop("message")
        th_snap = j.pop("thread")
        self.assertTrue(mid)
        self.assertEqual((msg_snap["id"], msg_snap["text"], msg_snap["state"]), (mid, "I can't send a follow-up", "queued"))
        self.assertEqual(th_snap["id"], "ORCH")
        self.assertEqual((st, j), (200, {"ok": True, "queued": True, "intake": True, "settle_s": intake.SETTLE}))   # its intake lane takes it
        self.assertEqual(self.started, [], "a busy thread's message waits in its queue; no run is started for it")
        queued = [m for m in store.state["messages"] if m["thread"] == "ORCH" and m["state"] == "queued"]
        self.assertEqual([m["text"] for m in queued], ["I can't send a follow-up"])

    def test_a_second_follow_up_is_queued_too(self):
        self.assertEqual(self.send("first")[0], 200)
        t0 = time.monotonic()
        st, j = self.send("second")
        mid = j.pop("id")
        msg_snap = j.pop("message")
        th_snap = j.pop("thread")
        self.assertTrue(mid)
        self.assertEqual((msg_snap["id"], msg_snap["text"], msg_snap["state"]), (mid, "second", "queued"))
        self.assertEqual(th_snap["id"], "ORCH")
        self.assertEqual((st, j), (200, {"ok": True, "queued": True, "intake": True, "settle_s": intake.SETTLE}))
        self.assertEqual(len(self.offered), 2)
        self.assertLess(time.monotonic() - t0, 2)


@unittest.skipUnless(ui.NODE, "node is not installed")
class PageNeverStuck(unittest.TestCase):
    POST = "\n".join(['const BOARD_TOKEN="";', ui.const("SIGNED_OUT"), ui.const("POST_WAIT"), ui.const("NO_ANSWER"),
                      ui.afunc("post")])

    def test_a_request_the_board_never_answers_gives_up(self):
        # fetch that never answers: only the page's own abort ends it
        got = ui.run(self.POST + "\n"
                     "const fetch=(p,o)=>new Promise((_,no)=>o.signal.addEventListener('abort',()=>no(new Error('aborted'))));"
                     "const t0=Date.now();"
                     "post('/api/send',{thread:'ORCH',text:'x'},200).then(()=>console.log(JSON.stringify({ok:true})),"
                     " e=>console.log(JSON.stringify({timeout:!!e.timeout,msg:e.message,ms:Date.now()-t0})));")
        self.assertTrue(got["timeout"])
        self.assertLess(got["ms"], 5000)
        self.assertIn("didn't answer", got["msg"])

    def test_the_default_wait_says_how_long_and_what_to_do(self):
        got = ui.run(self.POST + "\n"
                     "const fetch=(p,o)=>new Promise((_,no)=>o.signal.addEventListener('abort',()=>no(new Error('aborted'))));"
                     "const realST=setTimeout; globalThis.setTimeout=(f,ms)=>realST(f,ms===POST_WAIT?50:ms);"
                     "post('/api/send',{}).catch(e=>console.log(JSON.stringify({msg:e.message,wait:POST_WAIT})));")
        self.assertEqual(got["wait"], 15000)
        self.assertIn("within 15 s", got["msg"])
        self.assertIn("look at the thread", got["msg"])

    def test_an_answer_in_time_is_returned_and_a_network_failure_stays_one(self):
        got = ui.run(self.POST + "\n"
                     "let calls=0; const fetch=()=>{ calls++; return calls===1"
                     " ? Promise.resolve({ok:true,status:200,json:async()=>({ok:true,queued:true})})"
                     " : Promise.reject(new TypeError('Failed to fetch')); };"
                     "(async()=>{ const a=await post('/api/send',{}); let b;"
                     " try{ await post('/api/send',{}); }catch(e){ b=e instanceof TypeError; }"
                     " console.log(JSON.stringify({a,b})); })();")
        self.assertEqual(got, {"a": {"ok": True, "queued": True}, "b": True})

    def test_send_button_and_box_never_depend_on_a_running_thread(self):
        got = ui.page_run("""
          t.run="running"; renderPanel(); $("msg").value="next";
          const snapshot=()=>[$("msg").disabled,$("orb").disabled,$("msg").value];
          let release,request;
          post=(path,body)=>new Promise((resolve,reject)=>{request=[path,body]; release=reject});
          const before=snapshot(), pending=send("next",true), during=snapshot();
          release(new Error("timeout")); await pending; const failed=snapshot();
          post=async()=>({queued:true}); await send("next",true);
          console.log(JSON.stringify([request,before,during,failed,snapshot()]));
        """)
        self.assertRegex(got[0][1].pop("request_id"), r"^\d+(-\d+){3}$")
        self.assertEqual(got, [["/api/send", {"thread": "T1", "text": "next", "by": "you", "via": "typed"}],
                               [False, False, "next"], [False, True, "next"], [False, False, "next"], [False, False, ""]])


@unittest.skipUnless(ui.NODE, "node is not installed")
class OtherRequestsGiveUp(unittest.TestCase):
    """The attachment upload and the restart check have time limits of their own."""
    HANG = ("const fetch=(p,o)=>new Promise((_,no)=>o.signal&&o.signal.addEventListener('abort',()=>no(new Error('aborted'))));"
            "const realST=setTimeout; globalThis.setTimeout=(f,ms)=>realST(f,ms>=1000?40:ms);")   # time runs fast

    def test_fetch_within_gives_up_and_says_it_was_no_answer(self):
        got = ui.run(self.HANG + ui.afunc("fetchWithin") +
                     "fetchWithin('/api/state',{},3000).then(()=>console.log('null'),"
                     " e=>console.log(JSON.stringify({timeout:!!e.timeout})));")
        self.assertEqual(got, {"timeout": True})

    def test_a_hung_upload_frees_the_send(self):
        # send() refuses while an attachment is busy: a hung upload must end, drop the attachment and say so
        got = ui.run(self.HANG + 'const BOARD_TOKEN="";' + ui.const("POST_WAIT") + ui.afunc("fetchWithin") +
                     "let sel='T1', connected=true; const pendingAtt={}; S.threads={T1:{id:'T1'}};"
                     "const notes=[]; const status=(m,bad)=>notes.push([m,!!bad]); const renderTray=()=>{};"
                     "const document={addEventListener(){}}; const $=()=>({focus(){}}); const URL={createObjectURL:()=>'blob:'};\n" + ui.afunc("uploadFiles") +
                     "uploadFiles([{name:'a.txt',type:'text/plain'}]).then(()=>"
                     " console.log(JSON.stringify({left:pendingAtt.T1.length,notes})));")
        self.assertEqual(got["left"], 0)
        self.assertEqual(len(got["notes"]), 1)
        self.assertIn("didn't answer", got["notes"][0][0])
        self.assertTrue(got["notes"][0][1])

    def test_the_restart_check_never_waits_on_one_request(self):
        attempts, reloaded = ui.page_run("""
          const attempts=[]; let reloaded=false;
          post=async()=>({}); setTimeout=fn=>fn();
          globalThis.history={replaceState:noop}; location.reload=()=>{reloaded=true};
          fetchWithin=async(path,options,wait)=>{
            attempts.push([path,wait]);
            if(attempts.length===1) throw new Error("timeout");
            return {status:401};
          };
          await clickMenu("restart");
          console.log(JSON.stringify([attempts,reloaded]));
        """)
        self.assertTrue(reloaded)
        self.assertEqual(len(attempts), 2)
        for path, wait in attempts:
            self.assertEqual(path, "/api/state")
            self.assertTrue(0 < wait <= 5000)


if __name__ == "__main__":
    unittest.main()
