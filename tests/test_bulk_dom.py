"""The bulk bar and its dialog, drawn by the page's own code (static/board.js) on a small stand-in for the DOM: the bar over
the needs-you list and over the deck, the dialog's list and counts, the confirm and what the page sends and shows after it.
Only the page's helpers that are not part of the bar (the tab a thread is in, the page's request function) are stood in.
Run:  python -I tests\\test_bulk_dom.py
"""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGE = (ROOT / "static" / "board.js").read_text(encoding="utf-8")
NODE = shutil.which("node")


def block() -> str:
    """The page's bulk code, from `const bulkOf` to the dialog's close button, as it is."""
    m = re.search(r"^  const bulkOf=.*?(?=^  \{ const x=\$\(\"bulk-x\"\))", PAGE, re.S | re.M)
    assert m, "board.js has no bulk bar code"
    return m.group(0)


def helper(name: str) -> str:
    m = re.search(r"^  const " + name + r"=.*?(?=^  (?:const|function|//)|^\s*$)", PAGE, re.S | re.M)
    assert m, name
    return m.group(0)


HARNESS = r"""
const els={}; const el=id=>els[id]||(els[id]={id,innerHTML:"",textContent:"",hidden:false,disabled:false,className:"",open:false,
  showModal(){this.open=true;}, close(){this.open=false;}, onclick:null});
["bulk-bar","scr-bulk","bulk","bulk-body","bulk-foot","bulk-go","bulk-h","bulk-x"].forEach(el);
const $=id=>els[id]||null;
let filter="need", view="chat", S={threads:{}}, handler=null, sent=[], reply={};
const document={addEventListener:(t,f)=>{ handler=f; }};
const isOrch=t=>!!t&&t.id==="ORCH", tabOf=t=>t.status==="need"?"need":"done", scrNeeds=t=>!t.complete&&!!t.needs, SLOW_WAIT=1;
const post=async(path,body)=>{ sent.push([path,body.threads]); return reply[path]||{}; };
""" + helper("snoozed") + helper("esc") + "\n" + block() + r"""
const th=(id,x)=>({id,title:"title "+id,status:"need",run:"idle",...x});
const click=k=>handler({target:{closest:()=>({dataset:{bulk:k}})},stopPropagation(){}});
const tick=()=>new Promise(r=>setTimeout(r,5));
const out={};
(async()=>{
  S.threads={ORCH:th("ORCH",{}),A:th("A",{acceptReady:true,complete:true}),B:th("B",{acceptReady:true,complete:true}),
    M:th("M",{mergeStep:{repo:"acme/widget",pr:7}}),Q:th("Q",{needs:"pick one"})};
  bulkDraw(); out.chat={bar:els["bulk-bar"].innerHTML,barHidden:els["bulk-bar"].hidden,deckHidden:els["scr-bulk"].hidden};
  view="screens"; filter="done"; bulkDraw(); out.deck={bar:els["bulk-bar"].hidden,deck:els["scr-bulk"].innerHTML,deckHidden:els["scr-bulk"].hidden};
  filter="need"; view="chat"; S.threads={ORCH:th("ORCH",{}),Q:th("Q",{needs:"pick one"})}; bulkDraw(); out.none={barHidden:els["bulk-bar"].hidden,html:els["bulk-bar"].innerHTML};
  S.threads={ORCH:th("ORCH",{}),A:th("A",{acceptReady:true,complete:true}),B:th("B",{acceptReady:true,complete:true}),
    M:th("M",{mergeStep:{repo:"acme/widget",pr:7}}),N:th("N",{mergeStep:{repo:"acme/widget",pr:8}}),Q:th("Q",{needs:"pick one"})};
  // accept: the dialog lists both, one confirm sends both, the answer is shown
  reply["/api/bulk/accept"]={closed:["A"],skipped:[{id:"B",why:"it changed"}]};
  await click("accept"); await tick();
  out.acceptDlg={open:els.bulk.open,head:els["bulk-h"].textContent,body:els["bulk-body"].innerHTML,go:els["bulk-go"].textContent,
    goOff:els["bulk-go"].disabled,foot:els["bulk-foot"].textContent,cancel:els["bulk-x"].textContent};
  await els["bulk-go"].onclick(); await tick();
  out.acceptDone={sent:sent.slice(),body:els["bulk-body"].innerHTML,foot:els["bulk-foot"].textContent,footClass:els["bulk-foot"].className,
    goHidden:els["bulk-go"].hidden,cancel:els["bulk-x"].textContent};
  // merge: GitHub says M is green and N is not: only M is sent
  sent.length=0;
  reply["/api/bulk/merge-preview"]={checked:[{id:"M",ok:true},{id:"N",ok:false,why:"#8: a check failed"}]};
  reply["/api/bulk/merge"]={merged:[{id:"M",pr:7}],skipped:[]};
  await click("merge"); await tick();
  out.mergeDlg={head:els["bulk-h"].textContent,body:els["bulk-body"].innerHTML,go:els["bulk-go"].textContent,foot:els["bulk-foot"].textContent};
  await els["bulk-go"].onclick(); await tick();
  out.mergeDone={sent:sent.slice(),foot:els["bulk-foot"].textContent};
  console.log(JSON.stringify(out));
})();
"""


@unittest.skipUnless(NODE, "node is not installed")
class TheBarAndItsDialog(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        r = subprocess.run([NODE, "-"], input=HARNESS, capture_output=True, text=True, encoding="utf-8", timeout=30)
        if r.returncode:
            raise AssertionError(r.stderr)
        cls.out = json.loads(r.stdout)

    def test_the_bar_counts_decisions_apart_and_shows_over_the_list_or_the_deck(self):
        chat = self.out["chat"]
        self.assertIn("<b>1</b> needs a decision of yours", chat["bar"])      # Q only; the ready ones are not decisions
        self.assertIn("<b>2</b> only need accept as done", chat["bar"])
        self.assertIn("<b>1</b> only need a merge", chat["bar"])
        self.assertIn('data-bulk="accept"', chat["bar"])
        self.assertIn("accept 2 as done…", chat["bar"])
        self.assertIn('data-bulk="merge"', chat["bar"])
        self.assertIn("merge green PRs (1)…", chat["bar"])
        self.assertFalse(chat["barHidden"])
        self.assertTrue(chat["deckHidden"])                                    # the deck's bar only while the deck shows
        deck = self.out["deck"]
        self.assertTrue(deck["bar"])
        self.assertFalse(deck["deckHidden"])
        self.assertIn("accept 2 as done…", deck["deck"])

    def test_no_bar_when_nothing_only_waits_for_a_click(self):
        self.assertTrue(self.out["none"]["barHidden"])
        self.assertEqual(self.out["none"]["html"], "")

    def test_the_accept_dialog_lists_the_titles_and_the_count_and_one_confirm_sends_them(self):
        d = self.out["acceptDlg"]
        self.assertTrue(d["open"])
        self.assertEqual(d["head"], "accept as done")
        self.assertIn("<b>A</b> <span>title A</span>", d["body"])
        self.assertIn("<b>B</b> <span>title B</span>", d["body"])
        self.assertNotIn("title Q", d["body"])                                 # a thread that needs a decision is never in it
        self.assertNotIn("title M", d["body"])
        self.assertEqual(d["go"], "accept 2 as done")
        self.assertFalse(d["goOff"])
        self.assertEqual(d["foot"], "2 threads move to done. you can reopen any of them.")
        done = self.out["acceptDone"]
        self.assertEqual(done["sent"], [["/api/bulk/accept", ["A", "B"]]])
        self.assertIn("it changed", done["body"])                              # the one the server skipped says why
        self.assertEqual(done["foot"], "1 moved to done · 1 left as they were")
        self.assertIn("err", done["footClass"])
        self.assertTrue(done["goHidden"])
        self.assertEqual(done["cancel"], "close")

    def test_the_merge_dialog_sends_only_the_pull_requests_github_called_green(self):
        d = self.out["mergeDlg"]
        self.assertEqual(d["head"], "merge green pull requests")
        self.assertIn("#7 in acme/widget", d["body"])
        self.assertIn("green · will merge", d["body"])
        self.assertIn("#8: a check failed", d["body"])
        self.assertEqual(d["go"], "merge 1 green")
        self.assertIn("1 of 2 may merge now", d["foot"])
        self.assertEqual(self.out["mergeDone"]["sent"], [["/api/bulk/merge-preview", ["M", "N"]], ["/api/bulk/merge", ["M"]]])
        self.assertEqual(self.out["mergeDone"]["foot"], "1 merged")


if __name__ == "__main__":
    unittest.main()
