"""Opening the orchestrator's chat lands at its very bottom, also when content renders after the switch.

11 Dec: after picking other threads and coming back to the orchestrator, its chat stopped a little above the bottom.
It opened at the top of the latest answer (a work thread's place), and what renders after the switch (the waiting
threads' buttons under the answer, images, the "open questions" line under the chat that makes the chat shorter)
moved that place further. Now the orchestrator lands at the very bottom and lands again whenever the chat's size
changes in the first seconds, until you scroll yourself; a work thread still opens at its latest answer.
The helpers are taken from static/board.js as they are and run in Chrome or Edge.
Run:  python -I tests\\test_orch_lands_at_bottom.py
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
from test_index_ui import NODE, const, func
from test_open_questions import BROWSER, NO_SANDBOX

HELPERS = "\n".join([
    "const $=id=>document.getElementById(id); const isOrch=t=>!!t&&t.id==='ORCH';",
    "let S={threads:{ORCH:{id:'ORCH'},T1:{id:'T1'}}}, sel='ORCH', jumpAt=0, userScrollAt=0, lateTimer=0;",
    const("lastAnswer"), func("landAt"), const("toLatest"), const("jumping"), func("followLate"),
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
  jumpAt=Date.now(); toLatest(); followLate(); await wait(50);
  conv.insertAdjacentHTML("beforeend",'<div class="waiting" style="height:240px">waiting threads</div>');
  $("dock").hidden=false; await wait(300); }
(async()=>{ const out={};
  await open("T1"); const a=conv.querySelector('[data-mid="m5"]');
  out.workTop=Math.round(a.getBoundingClientRect().top-conv.getBoundingClientRect().top); out.workOff=off();
  await open("ORCH"); out.orchOff=off();
  await open("T1"); await open("ORCH"); out.againOff=off();
  // your own scrolling ends the following: what renders later no longer moves you
  await open("ORCH"); userScrollAt=Date.now(); conv.scrollTop=100;
  conv.insertAdjacentHTML("beforeend",'<div style="height:200px">later</div>'); await wait(300); out.ownTop=conv.scrollTop;
  document.title=JSON.stringify(out); })();
</script></body></html>"""


@unittest.skipUnless(NODE and BROWSER, "needs node and Chrome or Edge")
class OrchLandsAtBottom(unittest.TestCase):
    def test_landing(self):
        with tempfile.TemporaryDirectory(prefix="board-orch-scroll-") as d:
            page = pathlib.Path(d) / "chat.html"
            page.write_text(PAGE % HELPERS, encoding="utf-8")
            r = subprocess.run([BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", *NO_SANDBOX,
                                f"--user-data-dir={pathlib.Path(d) / 'p'}", "--virtual-time-budget=10000",
                                "--dump-dom", page.as_uri()],
                               capture_output=True, text=True, encoding="utf-8", timeout=90)
        if os.name != "nt" and "<html" not in r.stdout:
            self.skipTest("the browser on this machine gave no page at all: it does not run headless here")
        m = re.search(r"<title>(.*?)</title>", r.stdout, re.S)
        self.assertTrue(m, r.stdout[-500:] + r.stderr[-500:])
        got = json.loads(m.group(1).replace("&quot;", '"').replace("&amp;", "&"))
        self.assertLessEqual(got["orchOff"], 1, got)        # the orchestrator: the very bottom, late content included
        self.assertLessEqual(got["againOff"], 1, got)       # also after going back and forth
        self.assertEqual(got["workTop"], 8, got)            # a work thread: at its latest answer, as before
        self.assertGreater(got["workOff"], 1, got)
        self.assertEqual(got["ownTop"], 100, got)           # once you scroll yourself, nothing moves you


if __name__ == "__main__":
    unittest.main()
