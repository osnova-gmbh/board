"""Switching between cards in the screens is cheap, and what waits is shown apart from the answer.

13 Dec, on a phone at the live board's size (440 threads): every step from one card to the next rebuilt the whole table
(all rows, 170 ms on a phone-class processor, plus the browser's layout of them), built the chat that the cards hide,
and waited for a smooth scroll; the page also re-downloaded its three files (240 KB) every 4 s just to know whether it
had changed. The card's own answer could be an older one than the thread's subtitle and buttons (the intake run
answers a later message while an earlier one still runs), and a waiting message sat on the card with no line between
it and the answer.
Run:  python -I tests\\test_screen_switch.py
"""
import json
import pathlib
import re
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_index_ui import NODE, PAGE, CSS, const, func, run


class StepsAreLight(unittest.TestCase):
    def test_moving_to_a_card_redraws_no_table_row_and_no_hidden_chat(self):
        follow = func("scrFollow")
        self.assertIn("markSel()", follow)
        self.assertNotIn("renderTable", follow, "the table's rows are not drawn again for a card switch")
        panel = func("renderPanel")
        self.assertRegex(panel, r'renderTo\(t\);[^\n]*\n(?:\s*//[^\n]*\n)*\s*if\(view==="screens"\) return;',
                         "the hidden chat is not built while the cards show")
        self.assertLess(panel.index('if(view==="screens") return;'), panel.index("const html=[]"))

    def test_the_selected_row_is_no_part_of_the_rows_html(self):
        table = func("renderTable0")
        self.assertNotIn('aria-selected="${', table, "a row's html does not depend on the selection: the table keeps its html")
        self.assertIn("markSel();", table)

    @unittest.skipUnless(NODE, "node is not installed")
    def test_steps_by_key_land_at_once(self):
        got = run("const $=()=>({}), scrIndex=()=>2, scrActions=()=>{}, steps=[];"
                  "const scrList=Array(4), scrGo=(i,smooth)=>steps.push([i,smooth]);" + func("scrStep") +
                  "scrStep(1,'ArrowRight'); scrStep(-1,'ArrowLeft'); scrStep(0,'Home'); scrStep(0,'End'); console.log(JSON.stringify(steps));")
        self.assertEqual(got, [[3, False], [1, False], [0, False], [3, False]])

    @unittest.skipUnless(NODE, "node is not installed")
    def test_markSel_changes_two_rows_only(self):
        got = run("""
const mk=id=>({dataset:{t:id}, attrs:{"aria-selected":"false"}, sets:0, getAttribute(k){return this.attrs[k]}, setAttribute(k,v){ this.attrs[k]=v; this.sets++; }});
const trs=["T1","T2","T3","ORCH"].map(mk); trs[0].attrs["aria-selected"]="true";
const rows={children:trs, querySelectorAll:()=>trs.filter(r=>r.attrs["aria-selected"]==="true")};
const $=id=>id==="rows"?rows:null; let sel="T3";
""" + func("markSel") + """
markSel(); const a=trs.map(r=>r.attrs["aria-selected"]+r.sets); markSel(); const b=trs.map(r=>r.attrs["aria-selected"]+r.sets);
sel=null; markSel();
console.log(JSON.stringify({a,b,none:trs.map(r=>r.attrs["aria-selected"])}));""")
        self.assertEqual(got["a"], ["false1", "false0", "true1", "false0"])
        self.assertEqual(got["b"], got["a"], "a second call changes nothing")
        self.assertEqual(got["none"], ["false", "false", "false", "false"])


class PageCheckIsShort(unittest.TestCase):
    @staticmethod
    def check_fn():
        a = PAGE.index("  async function checkPage(")
        return PAGE[a:PAGE.index("  checkPage();", a)]

    def run_check(self, answers, sig_before="s:a"):
        """The page's own checkPage with fetch answering from `answers` (path -> (status, body))."""
        js = f"""
const log=[]; let reloaded=0, pageSig={json.dumps(sig_before)}, noPageSig=false; const PAGE_FILES=["/","/static/board.js","/static/board.css"];
const answers={json.dumps(answers)};
const fetch=async u=>{{ log.push(u); const a=answers[u]||[404,""]; return {{status:a[0], ok:a[0]<300, json:async()=>JSON.parse(a[1]), text:async()=>a[1]}}; }};
const $=id=>id==="msg"?{{value:""}}:null; const ctx=null, selInConv=()=>false; let sel=null; const history={{replaceState(){{}}}};
location.reload=()=>{{ reloaded++; }};
""" + const("sigOf") + "\n" + self.check_fn() + """
(async()=>{ await checkPage(); await checkPage(); console.log(JSON.stringify({log,reloaded,pageSig,noPageSig})); })();"""
        return run(js)

    def test_it_asks_the_short_signature_not_the_files(self):
        got = self.run_check({"/api/page-sig": [200, '{"sig":"abc"}']})
        self.assertEqual(got["log"], ["/api/page-sig", "/api/page-sig"])
        self.assertGreaterEqual(got["reloaded"], 1, "a changed signature reloads the page")

    def test_an_unchanged_signature_does_nothing(self):
        got = self.run_check({"/api/page-sig": [200, '{"sig":"a"}']}, sig_before="s:a")
        self.assertEqual(got["reloaded"], 0)

    def test_an_older_board_without_it_gets_the_old_check(self):
        got = self.run_check({"/": [200, "a"], "/static/board.js": [200, "b"], "/static/board.css": [200, "c"]}, sig_before=None)
        self.assertTrue(got["noPageSig"])
        self.assertEqual(got["log"][0], "/api/page-sig")
        self.assertIn("/static/board.js", got["log"])
        self.assertEqual(got["reloaded"], 0, "the first look only remembers; the second finds the same")


@unittest.skipUnless(NODE, "node is not installed")
class TheCardAndWhatWaits(unittest.TestCase):
    HELP = "\n".join(["const fetched={};", func("threadMsgs"), func("principalLabel"), const("sender"), const("scrLast"), const("scrMineSt"), const("scrMine"), const("scrMineHtml")])

    def test_the_card_shows_the_newest_answer_by_when_it_was_answered(self):
        # the earlier message (listed first) is answered last: its answer is the newest, not the later-listed one
        got = run(self.HELP + """
S.messages=[{id:"a",thread:"ORCH",state:"answered",answer:"long",title:"the review",answeredAt:"2026-12-13T17:22:20Z",at:"2026-12-13T17:15:54Z"},
 {id:"b",thread:"ORCH",state:"answered",answer:"short",title:"the limits",answeredAt:"2026-12-13T17:21:53Z",at:"2026-12-13T17:21:21Z"},
 {id:"c",thread:"ORCH",state:"queued",at:"2026-12-13T17:25:36Z"}, {id:"d",thread:"T9",state:"answered",answer:"x",answeredAt:"2026-12-13T18:00:00Z"}];
console.log(JSON.stringify([scrLast("ORCH").id, scrLast("T9").id, scrLast("nothing")]));""")
        self.assertEqual(got, ["a", "d", None])

    def mine(self, messages, threads=None):
        return run(self.HELP + f"""
S.threads={json.dumps(threads or {})}; S.messages={json.dumps(messages)};
const ms=scrMine("ORCH"); console.log(JSON.stringify({{ids:ms.map(m=>m.id), html:scrMineHtml(ms)}}));""")

    def test_a_message_the_intake_run_took_is_listed_and_says_so(self):
        got = self.mine([{"principal": "user", "id": "a", "thread": "ORCH", "state": "intake", "text": "what do you mean", "at": "2026-12-13T17:21:21Z"}])
        self.assertEqual(got["ids"], ["a"])
        self.assertIn("a second run is answering it now", got["html"])

    def test_an_answered_message_is_never_listed(self):
        got = self.mine([{"principal": "user", "id": "a", "thread": "ORCH", "state": "answered", "text": "x", "answer": "y", "at": "2026-12-13T17:21:21Z"},
                         {"principal": "user", "id": "b", "thread": "ORCH", "state": "merged", "mergedInto": "a", "text": "z", "at": "2026-12-13T17:21:22Z"},
                         {"principal": "user", "id": "c", "thread": "ORCH", "state": "stopped", "text": "z", "at": "2026-12-13T17:21:22Z"}])
        self.assertEqual((got["ids"], got["html"]), ([], ""))

    def test_a_steered_message_with_no_reply_and_no_run_is_not_waiting_for_good(self):
        old = {"principal": "user", "id": "s", "thread": "T7", "state": "steered", "text": "what is ECB", "at": "2026-12-08T14:29:19Z"}
        run_over = {"T7": {"id": "T7", "run": "idle"}}
        got = run(self.HELP + f"S.threads={json.dumps(run_over)}; S.messages={json.dumps([old])}; console.log(JSON.stringify(scrMine('T7').map(m=>m.id)));")
        self.assertEqual(got, [], "days old, the run is over: no reply is coming")
        running = {"T7": {"id": "T7", "run": "running"}}
        later = [old, {"principal": "user", "id": "r", "thread": "T7", "state": "answered", "answer": "ECB is ...", "answeredAt": "2026-12-08T15:00:00Z", "at": "2026-12-08T14:50:00Z"}]
        got = run(self.HELP + f"S.threads={json.dumps(running)}; S.messages={json.dumps(later)}; console.log(JSON.stringify(scrMine('T7').map(m=>m.id)));")
        self.assertEqual(got, [], "an answer came after it: the thread went on")
        fresh = dict(old, at="2999-01-01T00:00:00Z", steeredAt="2999-01-01T00:00:00Z")
        got = run(self.HELP + f"S.threads={json.dumps(running)}; S.messages={json.dumps([fresh])}; console.log(JSON.stringify(scrMine('T7').map(m=>m.id)));")
        self.assertEqual(got, ["s"], "steered into a running turn a moment ago: still waiting for its reply")

    def test_what_waits_is_a_box_of_its_own_with_a_heading(self):
        got = self.mine([{"principal": "user", "id": "a", "thread": "ORCH", "state": "running", "text": "review all", "at": "2026-12-13T17:15:54Z"},
                         {"principal": "user", "id": "b", "thread": "ORCH", "state": "queued", "text": "what github limits", "at": "2026-12-13T17:21:21Z"}])
        self.assertIn("your 2 messages wait for an answer", got["html"])
        self.assertIn("running now", got["html"])
        self.assertIn("waits for the current run", got["html"])
        one = self.mine([{"principal": "user", "id": "a", "thread": "ORCH", "state": "queued", "text": "x", "at": "2026-12-13T17:21:21Z"}])["html"]
        self.assertIn("your message waits for an answer", one)
        css = re.search(r"\.scr-mine\{[^}]*\}", CSS).group(0)
        self.assertIn("border", css)
        self.assertIn(".scr-mine-h{", CSS)


if __name__ == "__main__":
    unittest.main()
