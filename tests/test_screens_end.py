"""Past the last card the deck drops back to the orchestrator's chat: no end card in between.

13 Dec: when the cards ran out, the panel showed a last card ("nothing else needs you ... back to the chat") that you
had to press. It should simply go back to the orchestrator. Now a step past the last card (the right arrow, the next
button, the wheel, a choice on the last open card) or a swipe past it opens the orchestrator's chat, its text box
ready; while the board is still loading the deck stays.
The page's own functions run in Chrome or Edge, at a phone's width, with the page's stylesheet.
Run:  python -I tests\test_screens_end.py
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

SWIPE = re.search(r'feed\.addEventListener\("scroll",\(\)=>\{ scrScrollAt=.*?\},\{passive:true\}\);', PAGE, re.S)

HELPERS = "\n".join([
    "const $=id=>document.getElementById(id); const isOrch=t=>!!t&&t.id==='ORCH'; const VIEW_KEY='board.view';",
    "let S={threads:{ORCH:{id:'ORCH'},T1:{id:'T1'},T2:{id:'T2'},T3:{id:'T3'}}}, sel='T1', view='screens', dataAt=1,",
    "  scrList=[{tid:'ORCH'},{tid:'T1'},{tid:'T2'},{tid:'T3'}], scrFresh=false, scrPin=null, convSel=null, scrScrollAt=0, scrHistory=false;",
    "const render=()=>{}, renderPanel=()=>{}, renderTable=()=>{}, markSel=()=>{}, scrPos=()=>{}, scrAlign=()=>{}, scrWatch=()=>{};",
    "function scrRender(){ $('screens').hidden=view!=='screens'; }",
    func("scrIndex"), func("scrFollow"), func("scrGo"), func("setView"), func("scrDrop"),
])

PAGE_HTML = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<link rel="stylesheet" href="%s"></head><body style="width:390px;margin:0"><aside class="panel">
<section class="screens" id="screens"><div class="scr-feed" id="scr-feed" tabindex="0">
<section class="scr"><div class="scr-c">orchestrator</div></section><section class="scr"><div class="scr-c">T1</div></section>
<section class="scr"><div class="scr-c">T2</div></section><section class="scr"><div class="scr-c">T3</div></section>
<section class="scr end"><div class="scr-c">%s</div></section></div></section>
<div class="panel-foot"><textarea id="msg"></textarea></div></aside><script>
%s
const feed=$("scr-feed"), wait=ms=>new Promise(r=>setTimeout(r,ms)); let settle=null;
%s
const look=()=>({view, sel, focus:document.activeElement&&document.activeElement.id||"", hidden:$("screens").hidden});
const back=()=>{ view="screens"; sel="T1"; $("screens").hidden=false; feed.scrollLeft=0; document.activeElement.blur(); };
(async()=>{ const out={}; await wait(50);
  out.width=feed.clientWidth;
  scrGo(2,false); await wait(400); out.middle=look();                           // inside the deck: the card's thread
  scrGo(4,false); out.step=look(); back(); await wait(400);                     // a step past the last card
  feed.scrollLeft=feed.children[4].offsetLeft; feed.dispatchEvent(new Event("scroll")); await wait(600); out.at=feed.scrollLeft; out.swipe=look(); back(); await wait(400);   // a swipe past it
  dataAt=0; scrGo(4,false); await wait(400); out.loading=look(); dataAt=1; back(); await wait(400);
  delete S.threads.ORCH; scrGo(4,false); out.noOrch=look();
  document.title=JSON.stringify(out); })();
</script></body></html>"""


@unittest.skipUnless(NODE and BROWSER and SWIPE, "needs node and Chrome or Edge")
class ScreensEndDropToOrch(unittest.TestCase):
    def test_past_the_last_card_is_the_orchestrators_chat(self):
        end = const("scrEndHtml").split("=", 1)[1]
        with tempfile.TemporaryDirectory(prefix="board-screens-end-") as d:
            page = pathlib.Path(d) / "deck.html"
            page.write_text(PAGE_HTML % ((ROOT / "static" / "board.css").as_uri(), "orchestrator →", HELPERS, SWIPE.group(0)),
                            encoding="utf-8")
            r = subprocess.run([BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", *NO_SANDBOX,
                                f"--user-data-dir={pathlib.Path(d) / 'p'}", "--window-size=390,800",
                                "--virtual-time-budget=15000", "--dump-dom", page.as_uri()],
                               capture_output=True, text=True, encoding="utf-8", timeout=90)
        if os.name != "nt" and "<html" not in r.stdout:
            self.skipTest("the browser on this machine gave no page at all: it does not run headless here")
        m = re.search(r"<title>(.*?)</title>", r.stdout, re.S)
        self.assertTrue(m, r.stdout[-500:] + r.stderr[-500:])
        got = json.loads(m.group(1).replace("&quot;", '"').replace("&amp;", "&"))
        self.assertLessEqual(got["width"], 400, got)                                  # a phone's width
        self.assertEqual(got["middle"], {"view": "screens", "sel": "T2", "focus": "", "hidden": False}, got)
        self.assertEqual(got["step"], {"view": "chat", "sel": "ORCH", "focus": "msg", "hidden": True}, got)
        self.assertEqual(got["swipe"], {"view": "chat", "sel": "ORCH", "focus": "msg", "hidden": True}, got)
        self.assertEqual(got["loading"]["view"], "screens", got)                      # still loading: the deck stays
        self.assertEqual(got["noOrch"]["view"], "chat", got)                          # no orchestrator: the chat anyway
        self.assertIn("orchestrator", end)


if __name__ == "__main__":
    unittest.main()
