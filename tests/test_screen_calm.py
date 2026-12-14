"""The deck holds still while it is read.

13 Dec, the user, in screens mode: "I cannot see anything. I cannot scroll through the non-answered screens, and the
orchestrator just keeps changing before I finish reading." Replayed on a copy of the live state with the board
changing under the page: a card read for 24 s moved from place 3 to place 14 (the order re-sorted by newest request on
every update) and the count went from 51 to 48 as cards that stopped needing the user were dropped.
Now: the order is set when the deck opens and only grows at the end; a card that stops needing you stays, gray, in its
place; the card in view never changes under you: what is new about it waits behind a "new answer · show it" note.
The page's own scrRender runs in Chrome or Edge at a phone's width, with the page's stylesheet; the board's data is
a scripted feed.
Run:  python -I tests\\test_screen_calm.py
"""
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_index_ui import NODE, PAGE, ROOT, func, const
from test_open_questions import BROWSER, NO_SANDBOX

HELPERS = "\n".join([
    "const $=id=>document.getElementById(id); const isOrch=t=>!!t&&t.id==='ORCH';",
    "let S={threads:{}}, sel='ORCH', view='screens', dataAt=1, scrList=[], scrTimer=null, scrScrollAt=0, scrFresh=false, scrPin=null, dropped=0;",
    "const scrDone=new Map(), scrSeen=new Map(), scrErr=new Map(), openFull=new Set(), scrSnoozedAway=new Set();",
    "let scrOrder=[], scrResort=true, scrTouch=false, scrHistory=false; const scrShown=new Map();",
    "let FEED=[];                                              // the cards the board says exist now (scrFeed's answer)",
    "const scrFeed=()=>FEED.map(c=>({...c}));",
    "const scrMine=()=>[]; const scrOrchCards=()=>({open:[],past:[]}); const scrAlign=()=>{}; const scrEndHtml=loaded=>`<div class=\"scr-end\"><p>${loaded?'orchestrator':'loading'}</p></div>`;",
    "const scrHtml=(s)=>`<div class=\"scr-top\"><button class=\"scr-id\">${s.tid}</button></div><h2 class=\"scr-h\">${s.title}</h2><div class=\"scr-acts\"><button class=\"scr-b\" data-scr-act=\"0\">${s.acts[0].label}</button></div>`;",
    "const scrDrop=()=>{ dropped++; }; const bulkDraw=()=>{};",
    "function scrGo(i){ const f=$('scr-feed'); f.scrollTo({left:f.children[i].offsetLeft,behavior:'auto'}); }",
    func("scrIndex"), const("scrNext"), const("scrStart"), const("scrReadAt"), func("scrKeepPlace"), func("scrSetHtml"), const("scrSig"),
    const("scrPosText"), func("scrPos"), func("scrRender"),
])

SCENARIO = r"""
const card=(tid,title,key,state)=>({tid,key:key||tid+'|m:1',title,state:state||'open',kind:'ask',head:tid==='ORCH',lines:[],acts:[{label:'go'}],tag:''});
const order=()=>[...$('scr-feed').children].filter(x=>x.dataset.tid).map(x=>x.dataset.tid);
const titles=()=>Object.fromEntries([...$('scr-feed').children].filter(x=>x.dataset.tid).map(x=>[x.dataset.tid,(x.querySelector('.scr-h')||{}).textContent]));
const at=()=>{ scrPos(); const i=scrIndex(); return {i, tid:(scrList[i]||{}).tid, pos:$('scr-pos').textContent.split(' · ')[0]}; };
const note=tid=>{ const el=[...$('scr-feed').children].find(x=>x.dataset.tid===tid); const n=el&&el.querySelector('.scr-newer'); return n?n.textContent:null; };
const cls=tid=>([...$('scr-feed').children].find(x=>x.dataset.tid===tid)||{}).className;
(async()=>{ const out={};
  FEED=[card('ORCH','orchestrator 1'),card('T1','one'),card('T2','two'),card('T3','three'),card('T4','four'),card('T5','five')];
  scrRender(true); out.open=order(); scrGo(2); out.reading=at();
  FEED=[card('ORCH','orchestrator 2','ORCH|m:2'),card('T5','five'),card('T4','four'),card('T3','three'),card('T2','two'),card('T1','one')];
  scrRender(); out.resorted={order:order(), at:at(), orchTitle:titles().ORCH};
  FEED=[card('ORCH','orchestrator 2','ORCH|m:2'),card('T1','one'),card('T2','two, answered again','T2|m:2'),card('T3','three'),card('T4','four, changed','T4|m:2'),card('T5','five')];
  scrRender(); out.held={title:titles().T2, note:note('T2'), other:titles().T4, otherNote:note('T4'), act:scrList[2].key, at:at()};
  scrRender(); out.heldAgain={title:titles().T2, note:note('T2')};
  scrShown.delete('T2'); scrRender(true); out.shown={title:titles().T2, note:note('T2'), act:scrList[2].key};
  FEED=[...FEED.map(c=>c.tid==='T3'?{...c,state:'gone'}:c),card('T6','six')]; scrRender();
  out.grown={order:order(), at:at(), t3:cls('T3'), count:$('scr-feed').children.length-1};
  FEED=FEED.map(c=>c.tid==='T1'?{...c,state:'answered',chosen:0}:c); scrRender();
  out.answered={order:order(), at:at()};
  scrResort=true; FEED=[card('ORCH','orchestrator 3','ORCH|m:3'),card('T6','six'),card('T5','five')]; scrRender(true); out.resort=order();
  FEED=[card('ORCH','o'),card('T1','a'),card('T2','b'),card('T3','c'),card('T4','d'),card('T5','e'),card('T6','f'),card('T7','g')]; scrResort=true; scrRender(true); scrGo(0);
  const walk=[]; for(let k=0;k<8;k++){ scrGo(k); await new Promise(r=>setTimeout(r,20)); FEED=[...FEED.slice(1),FEED[0]].map(c=>({...c,key:c.key+'x'})); scrRender(); walk.push(at().tid+'@'+at().pos); }
  out.walk=walk; out.dropped=dropped;
  document.title=JSON.stringify(out); })().catch(e=>{ document.title='ERR '+e.stack; });
"""

PAGE_HTML = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<link rel="stylesheet" href="%s"></head><body style="width:390px;margin:0"><aside class="panel">
<section class="screens" id="screens"><div class="scr-feed" id="scr-feed" tabindex="0"></div>
<div class="scr-nav"><span class="scr-pos" id="scr-pos"></span></div></section>
<div class="panel-foot"><button id="panel-view"></button></div></aside><script>
%s
%s
</script></body></html>"""


@unittest.skipUnless(NODE and BROWSER, "needs node and Chrome or Edge")
class TheDeckHoldsStill(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory(prefix="board-screens-calm-") as d:
            page = pathlib.Path(d) / "deck.html"
            page.write_text(PAGE_HTML % ((ROOT / "static" / "board.css").as_uri(), HELPERS, SCENARIO), encoding="utf-8")
            r = subprocess.run([BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", *NO_SANDBOX,
                                f"--user-data-dir={pathlib.Path(d) / 'p'}", "--window-size=390,800",
                                "--virtual-time-budget=15000", "--dump-dom", page.as_uri()],
                               capture_output=True, text=True, encoding="utf-8", timeout=90)
        if os.name != "nt" and "<html" not in r.stdout:
            raise unittest.SkipTest("the browser on this machine gave no page at all: it does not run headless here")
        m = re.search(r"<title>(.*?)</title>", r.stdout, re.S)
        assert m, r.stdout[-500:] + r.stderr[-500:]
        cls.got = json.loads(m.group(1).replace("&quot;", '"').replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">"))

    def test_the_order_does_not_re_sort_under_the_reader(self):
        g = self.got
        self.assertEqual(g["open"], ["ORCH", "T1", "T2", "T3", "T4", "T5"])
        self.assertEqual(g["reading"], {"i": 2, "tid": "T2", "pos": "3 / 6"})
        self.assertEqual(g["resorted"]["order"], g["open"], "a newer request elsewhere moves nothing")
        self.assertEqual(g["resorted"]["at"], g["reading"], "the position stays 3 / 6")

    def test_the_card_in_view_never_changes_under_the_reader(self):
        g = self.got
        self.assertEqual(g["held"]["title"], "two", "still the text that was being read")
        self.assertEqual(g["held"]["note"], "new answer · show it")
        self.assertEqual(g["held"]["act"], "T2|m:1", "its buttons are the ones on screen: a tap sends what was read")
        self.assertEqual(g["held"]["at"], g["reading"])
        self.assertEqual(g["heldAgain"], {"title": "two", "note": "new answer · show it"}, "and it stays so on every update")
        self.assertEqual(g["held"]["other"], "four, changed", "a card out of view is brought up to date quietly")
        self.assertIsNone(g["held"]["otherNote"])

    def test_the_note_shows_the_new_answer_when_tapped(self):
        self.assertEqual(self.got["shown"], {"title": "two, answered again", "note": None, "act": "T2|m:2"})

    def test_new_requests_come_at_the_end_and_closed_cards_stay_in_place(self):
        g = self.got["grown"]
        self.assertEqual(g["order"], ["ORCH", "T1", "T2", "T3", "T4", "T5", "T6"])
        self.assertEqual(g["at"]["tid"], "T2")
        self.assertIn("gone", g["t3"], "no longer needs you: gray, where it was")
        self.assertEqual(g["count"], 7)

    def test_an_answered_card_leaves_once_you_looked_away(self):
        g = self.got["answered"]
        self.assertEqual(g["order"], ["ORCH", "T2", "T3", "T4", "T5", "T6"])
        self.assertEqual(g["at"]["tid"], "T2", "the card in view is still the one in view")

    def test_opening_the_deck_again_sorts_it_afresh(self):
        self.assertEqual(self.got["resort"], ["ORCH", "T6", "T5"])

    def test_every_card_can_be_reached_while_the_board_changes(self):
        walk = self.got["walk"]
        self.assertEqual([w.split("@")[0] for w in walk], ["ORCH", "T1", "T2", "T3", "T4", "T5", "T6", "T7"])
        self.assertEqual([w.split("@")[1] for w in walk], [f"{k} / 8" for k in range(1, 9)], "the count stays 8")
        self.assertEqual(self.got["dropped"], 0)


class TheFilesAreClean(unittest.TestCase):
    def test_no_garbled_characters(self):
        # a character written through the wrong code page shows as two odd ones instead of "·" or "…" on the page (13 Dec)
        for name in ("static/board.js", "static/board.css", "static/index.html"):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertNotIn("Â·", text, name)
            self.assertNotIn("â€", text, name)
        self.assertIn("new answer · show it", PAGE)


if __name__ == "__main__":
    unittest.main()
