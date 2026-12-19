"""Remaining JavaScript timeout scenarios pending real-browser replacements.

Real server, capacity, replay/backpressure and intake coverage now lives in
 test_send_capacity_http.py, test_caller_check.py, test_one_run_per_thread.py
 and browser/test_ui_e2e.py. These remaining Node scenarios do not prove HTTP.
"""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_index_ui as ui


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

    def test_send_clears_sending_after_error_so_next_send_works(self):
        # Running threads never disable the composer; a failed send must reset
        # `sending` in finally so the send button re-enables and a retry sends.
        got = ui.page_run("""
          t.run = "running";
          renderPanel();
          const runningState = [$("msg").disabled, $("orb").disabled];
          const calls = [];
          let inFlightOrbDisabled = null;
          post = async (path, body) => {
            calls.push([path, body.text]);
            inFlightOrbDisabled = $("orb").disabled;
            if (calls.length === 1) throw new Error("server refused");
            return {
              ok: true,
              queued: true,
              id: "m2",
              message: {id: "m2", thread: "T1", text: body.text, state: "queued"},
              thread: t,
            };
          };
          $("msg").value = "first";
          await send("first", true);
          const afterFail = [$("msg").disabled, $("orb").disabled, sending];
          $("msg").value = "second";
          await send("second", true);
          const afterRetry = [$("msg").disabled, $("orb").disabled, sending];
          sel = null;
          renderPanel();
          const noThread = [$("msg").disabled, $("orb").disabled];
          sel = "T1";
          t.driver = "manual";
          renderPanel();
          const manualThread = [$("msg").disabled, $("orb").disabled];
          console.log(JSON.stringify({
            runningState, inFlightOrbDisabled, calls, afterFail, afterRetry, noThread, manualThread
          }));
        """)
        self.assertEqual(got["runningState"], [False, False])
        self.assertTrue(got["inFlightOrbDisabled"])
        self.assertEqual(got["afterFail"], [False, False, False])
        self.assertEqual(got["afterRetry"], [False, False, False])
        self.assertEqual(got["calls"], [["/api/send", "first"], ["/api/send", "second"]])
        self.assertEqual(got["noThread"], [True, True])
        self.assertEqual(got["manualThread"], [True, True])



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
