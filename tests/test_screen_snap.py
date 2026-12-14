"""Each screen always lies exactly in place in the strip.

13 Dec, the user, with a screenshot (phone width, screen 4/46): the current screen was shifted left by a few pixels, the first
letter of every line cut off and a sliver of the next screen (its letters and its green button) at the right edge. It happens
sometimes. A shift of a few pixels at card 4 is what a strip that did not follow its width gives: the offset stays
index x old width, and each redraw of the deck carried the leftover over. Chrome snaps the strip again by itself after a
resize, a phone browser whose address bar moves does not always.
Now the page puts the strip's offset on the card's own left edge after a swipe, a resize (also of the visual viewport), a
fractional width and a card that came or went, and once a second while nothing is being swiped; never while a finger is on it.
The page's own scrAlign and scrWatch run in Chrome or Edge at a phone's width, with the page's stylesheet, in a strip that does NOT
snap by itself (scroll-snap off), so only the page's own code can put it right.
Run:  python -I tests\\test_screen_snap.py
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
from test_index_ui import NODE, PAGE, ROOT, func
from test_open_questions import BROWSER, NO_SANDBOX

HELPERS = "\n".join([
    "const $=id=>document.getElementById(id); let view='screens', scrScrollAt=0, scrTouch=false;",
    func("scrIndex"), func("scrAlign"), func("scrWatch"),
])

SCENARIO = r"""
const f=$('scr-feed'), box=document.querySelector('.panel'), wait=ms=>new Promise(r=>setTimeout(r,ms));
const shift=()=>{ const i=scrIndex(), el=f.children[i]; return {i, w:+f.getBoundingClientRect().width.toFixed(2),
  left:+(el.getBoundingClientRect().left-f.getBoundingClientRect().left).toFixed(2), right:+(el.getBoundingClientRect().right-f.getBoundingClientRect().right).toFixed(2)}; };
const to=i=>{ f.scrollTo({left:f.children[i].getBoundingClientRect().left-f.getBoundingClientRect().left+f.scrollLeft,behavior:'auto'}); };
(async()=>{ const out={}; scrWatch(f); await wait(50);
  to(3); await wait(100); out.start=shift();
  f.scrollLeft+=4; await wait(1300); out.leftover=shift();                       // a leftover offset after a swipe
  box.style.width='357px'; await wait(1300); out.narrower=shift();                // 3 px narrower: the offset was 3 x the old width
  box.style.width='361.5px'; await wait(1300); out.fraction=shift();              // a fractional width
  box.style.width='320px'; await wait(1300); out.rotated=shift();                 // a much narrower one
  box.style.width='360px'; await wait(600);
  scrTouch=true; f.scrollLeft+=4; await wait(1300); out.heldByFinger=shift();    // a finger is on the strip: it is left alone
  scrTouch=false; f.dispatchEvent(new Event('touchend')); await wait(900); out.letGo=shift();
  to(40); await wait(100); f.scrollLeft-=3; await wait(1300); out.farCard=shift(); // card 41 of 46
  document.title=JSON.stringify(out); })().catch(e=>{ document.title='ERR '+e.stack; });
"""

PAGE_HTML = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<link rel="stylesheet" href="%s"><style>.scr-feed{scroll-snap-type:none !important}</style></head><body style="margin:0"><aside class="panel" style="width:360px;height:700px;padding:0">
<section class="screens" id="screens"><div class="scr-feed" id="scr-feed" tabindex="0">%s</div></section></aside><script>
%s
%s
</script></body></html>"""


@unittest.skipUnless(NODE and BROWSER, "needs node and Chrome or Edge")
class EachScreenLiesExactlyInPlace(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cards = "".join(f'<section class="scr"><div class="scr-c"><div class="scr-scroll"><h2 class="scr-h">card {i}: a line of text to read</h2></div></div></section>' for i in range(46))
        with tempfile.TemporaryDirectory(prefix="board-screen-snap-") as d:
            page = pathlib.Path(d) / "deck.html"
            page.write_text(PAGE_HTML % ((ROOT / "static" / "board.css").as_uri(), cards, HELPERS, SCENARIO), encoding="utf-8")
            r = subprocess.run([BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", *NO_SANDBOX,
                                f"--user-data-dir={pathlib.Path(d) / 'p'}", "--window-size=500,800",
                                "--virtual-time-budget=20000", "--dump-dom", page.as_uri()],
                               capture_output=True, text=True, encoding="utf-8", timeout=120)
        if os.name != "nt" and "<html" not in r.stdout:
            raise unittest.SkipTest("the browser on this machine gave no page at all: it does not run headless here")
        m = re.search(r"<title>(.*?)</title>", r.stdout, re.S)
        assert m, r.stdout[-500:] + r.stderr[-500:]
        assert not m.group(1).startswith("ERR"), m.group(1)
        cls.got = json.loads(m.group(1).replace("&quot;", '"').replace("&amp;", "&"))

    def exact(self, name):
        g = self.got[name]
        self.assertLessEqual(abs(g["left"]), 0.5, f"{name}: the card starts {g['left']} px off the strip's left edge: {g}")
        self.assertLessEqual(abs(g["right"]), 0.5, f"{name}: no sliver of the next one at the right: {g}")

    def test_it_starts_in_place(self):
        self.exact("start")
        self.assertEqual(self.got["start"]["i"], 3)

    def test_a_leftover_offset_after_a_swipe_is_put_back(self):
        self.exact("leftover")

    def test_a_narrower_or_fractional_or_much_narrower_strip_follows(self):
        for name in ("narrower", "fraction", "rotated"):
            self.exact(name)
            self.assertEqual(self.got[name]["i"], 3)

    def test_a_finger_on_the_strip_is_not_fought_and_it_settles_when_let_go(self):
        g = self.got["heldByFinger"]
        self.assertGreater(abs(g["left"]), 3, "nothing moves the strip under a finger")
        self.exact("letGo")

    def test_a_far_card_too(self):
        self.exact("farCard")
        self.assertEqual(self.got["farCard"]["i"], 40)


class TheWiring(unittest.TestCase):
    @unittest.skipUnless(NODE, "needs node")
    def test_a_screen_scroll_settle_cannot_change_the_selected_chat_after_leaving_screens(self):
        swipe = re.search(r'feed\.addEventListener\("scroll",\(\)=>\{ scrScrollAt=.*?\},\{passive:true\}\);', PAGE, re.S)
        self.assertIsNotNone(swipe)
        script = """
let pending, listener, settle=null, view='screens', scrScrollAt=0, sel='ORCH';
const dataAt=1, scrList=[{tid:'T02'}], S={threads:{ORCH:{id:'ORCH'},T01:{id:'T01'},T02:{id:'T02'}}};
const setTimeout=fn=>{pending=fn; return 1;}, clearTimeout=()=>{pending=null;};
const scrPos=()=>{}, scrAlign=()=>{}, scrDrop=()=>{}, markSel=()=>{}, renderPanel=()=>{}, scrIndex=()=>0;
const feed={addEventListener(_name,fn){listener=fn;}};
""" + func("scrFollow") + swipe.group(0) + """
listener(); view='chat'; sel='T01'; pending(); console.log(JSON.stringify(sel));
"""
        result = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), "T01", "the chat picked after the screen scroll stays selected")

    @unittest.skipUnless(NODE, "needs node")
    def test_scroll_settle_aligns_after_the_quiet_guard_without_the_watchdog(self):
        # Run the actual scroll listener and aligner with a controlled clock. The periodic watchdog must not
        # disguise a settle callback scheduled before scrAlign's quiet guard allows it to do anything.
        swipe = re.search(r'feed\.addEventListener\("scroll",\(\)=>\{ scrScrollAt=.*?\},\{passive:true\}\);', PAGE, re.S)
        self.assertIsNotNone(swipe)
        script = """
let now=1000, pending, listener, settle=null, view='screens', scrScrollAt=0, scrTouch=false;
const dataAt=1, scrList=[{tid:'a'},{tid:'b'},{tid:'c'}];
Date.now=()=>now;
const setTimeout=(fn,delay)=>{ pending={fn,at:now+delay}; return 1; }, clearTimeout=()=>{pending=null;};
const scrPos=()=>{}, scrFollow=()=>{}, scrDrop=()=>{};
const feed={clientWidth:100,scrollLeft:105, getBoundingClientRect:()=>({left:0}),
  scrollTo({left}){ this.scrollLeft=left; }, addEventListener(_name,fn){listener=fn;}};
feed.children=[0,100,200].map(offset=>({getBoundingClientRect:()=>({left:offset-feed.scrollLeft})}));
const $=()=>feed;
""" + func("scrIndex") + func("scrAlign") + swipe.group(0) + """
listener(); now=pending.at; pending.fn(); console.log(JSON.stringify(feed.scrollLeft));
"""
        result = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLessEqual(abs(json.loads(result.stdout) - 100), 0.5)

    def test_the_page_watches_resizes_the_visual_viewport_touches_and_the_clock(self):
        watch = func("scrWatch")
        for needle in ("ResizeObserver", '"resize"', "orientationchange", "visualViewport", "touchstart", "touchend", "setInterval"):
            self.assertIn(needle, watch)
        self.assertIn("scrWatch(feed);", PAGE)
        render = func("scrRender")
        self.assertIn("scrPos(); scrAlign(); }", render, "a redraw of the deck puts the card in place")
        self.assertIn("keep=(scrTouch||Date.now()-scrScrollAt<500)?aOff:0", render, "a leftover offset is not carried over")


if __name__ == "__main__":
    unittest.main()
