"""All chats follow the bottom through late layout changes until the reader scrolls up."""
import json
import os
import pathlib
import re
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import browser_fixture

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_index_ui import NODE, func
from test_open_questions import BROWSER, NO_SANDBOX

HELPERS = "\n".join([
    "const $=id=>document.getElementById(id); const isOrch=t=>!!t&&t.id==='ORCH';",
    "let S={threads:{ORCH:{id:'ORCH'},T1:{id:'T1'}}}, sel='ORCH', chatTop=0, readingChat=false, view='chat', convSel=sel;",
    func("toLatest"), func("followLate"),
])

PAGE = """<!doctype html><html><head><meta charset="utf-8"><style>
body{margin:0} .panel{height:300px;display:flex;flex-direction:column}
#conv{flex:1;overflow:auto} .message{height:160px;margin:4px 0} #dock{height:60px;flex:none}
</style></head><body><div class="panel"><div id="conv"></div><div id="dock" hidden></div></div><script>
%s
const conv=$("conv"), off=()=>conv.scrollHeight-conv.scrollTop-conv.clientHeight;
const chat=n=>Array.from({length:n},(_,i)=>`<div class="message" data-mid="m${i}">answer ${i}</div>`).join("");
const wait=ms=>new Promise(r=>setTimeout(r,ms));
// what the panel does on a switch: draw, start at the top, land, follow what renders late
async function open(id){ sel=id; conv.innerHTML=chat(6); $("dock").hidden=true; conv.scrollTop=0;
  convSel=id; toLatest(); new ResizeObserver(followLate).observe(conv); await wait(50);
  conv.insertAdjacentHTML("beforeend",'<div class="waiting" style="height:240px">waiting threads</div>');
  $("dock").hidden=false; await wait(300);
  // the observer runs when the browser draws its next frame: a loaded machine draws late, so wait for the landing (bounded)
  for(let i=0;i<100&&off()>1;i++) await wait(50); }
(async()=>{ const out={};
  await open("T1"); out.workOff=off();
  await open("ORCH"); out.orchOff=off();
  await open("T1"); await open("ORCH"); out.againOff=off();
  // your own scrolling ends the following: what renders later no longer moves you
  await open("ORCH"); readingChat=true; conv.scrollTop=100;
  conv.insertAdjacentHTML("beforeend",'<div style="height:200px">later</div>'); await wait(300); out.ownTop=conv.scrollTop;
  document.title=JSON.stringify(out); })();
</script></body></html>"""


@unittest.skipUnless(NODE and BROWSER, "needs node and Chrome or Edge")
class OrchLandsAtBottom(unittest.TestCase):
    def test_landing(self):
        with tempfile.TemporaryDirectory(prefix="board-orch-scroll-") as d:
            page = pathlib.Path(d) / "chat.html"
            page.write_text(PAGE % HELPERS, encoding="utf-8")
            r = browser_fixture.render(page, [BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", *NO_SANDBOX,
                                f"--user-data-dir={pathlib.Path(d) / 'p'}"])
        if os.name != "nt" and "<html" not in r.stdout:
            self.skipTest("the browser on this machine gave no page at all: it does not run headless here")
        m = re.search(r"<title>(.*?)</title>", r.stdout, re.S)
        self.assertTrue(m, r.stdout[-500:] + r.stderr[-500:])
        got = json.loads(m.group(1).replace("&quot;", '"').replace("&amp;", "&"))
        self.assertLessEqual(got["orchOff"], 1, got)        # the orchestrator: the very bottom, late content included
        self.assertLessEqual(got["againOff"], 1, got)       # also after going back and forth
        self.assertLessEqual(got["workOff"], 1, got)
        self.assertEqual(got["ownTop"], 100, got)           # once you scroll yourself, nothing moves you


if __name__ == "__main__":
    unittest.main()
