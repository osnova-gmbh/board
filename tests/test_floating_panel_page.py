"""The orchestrator's page of its own (/panel), which can float in a window of its own, and what the board's main window
tells it.

The user talks to the orchestrator by dictation while reading a thread or a card. Picking the orchestrator in the panel
hid what they were reading, so its chat got a page of its own: the panel only, always on the orchestrator, a large text
box that keeps the focus, and one line above it, "looking at T116 · its title": the thread the main window shows, which
goes along with the next message (POST /api/send {looking}). The main window reports that thread (POST /api/looking)
and, while the orchestrator floats (static/detach.js), never shows its chat itself.
Static checks on static/board.js, index.html and board.css; the page's own functions in node; and, with Chrome or Edge,
/panel and / loaded from a small fake board.
Run:  python -I tests\\test_floating_panel_page.py
"""
from typing import ClassVar
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_index_ui import NODE, ROOT, const, func

JS = (ROOT / "static" / "board.js").read_text(encoding="utf-8")
HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "static" / "board.css").read_text(encoding="utf-8")
BROWSERS = [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"]
BROWSER = next((b for b in BROWSERS if pathlib.Path(b).is_file()), None)
NO_SANDBOX = [] if os.name == "nt" else ["--no-sandbox"]


def node(body):
    r = subprocess.run([NODE, "-"], input=body, capture_output=True, text=True, encoding="utf-8", timeout=30)
    if r.returncode:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout)


class Markup(unittest.TestCase):
    def test_the_page_knows_its_own_mode(self):
        self.assertIn('const SOLO=location.pathname==="/panel";', JS)
        self.assertRegex(JS, r'sel=SOLO\?"ORCH":null')
        self.assertIn('if(SOLO) sel="ORCH";', JS)                       # renderPanel: nothing moves it off

    def test_the_detach_key_sits_in_the_panels_bar_before_the_screens_key(self):
        bar = re.search(r'<div class="brand">.*?</div>', HTML, re.S).group(0)
        self.assertIn('<button class="key" id="detach-key" aria-pressed="false" aria-label="detach the orchestrator"', bar)
        self.assertLess(bar.index('id="detach-key"'), bar.index('id="panel-view"'))
        self.assertRegex(bar, r'id="detach-key"[^>]*><svg viewBox="0 0 24 24" aria-hidden="true">')

    def test_detach_js_comes_after_the_page_code(self):
        a, b = HTML.find('<script src="/static/board.js"></script>'), HTML.find('<script src="/static/detach.js"></script>')
        self.assertGreater(a, 0)
        self.assertGreater(b, a)

    def test_the_looking_line_is_above_the_text_box(self):
        self.assertLess(HTML.index('id="looking"'), HTML.index('id="composer"'))
        self.assertIn('<div class="looking" id="looking" hidden', HTML)

    def test_the_solo_layout(self):
        self.assertRegex(CSS, r"body\.solo \.composer textarea\{min-height:max\(30vh,[^}]*\}")
        self.assertIn("body.solo .workspace{display:none}", CSS)
        self.assertRegex(CSS, r"body\.solo #panel-view,body\.solo #cleankey,body\.solo #detach-key\{display:none\}")
        self.assertRegex(CSS, r"body\.solo \.panel\{[^}]*height:100dvh")

    def test_the_solo_page_writes_no_view_or_place_of_the_main_window(self):
        self.assertIn('if(SOLO) view="chat"; else try{ if(localStorage.getItem(VIEW_KEY)', JS)
        self.assertIn('if(!SOLO) window.addEventListener("hashchange",goHash);', JS)
        self.assertEqual(len(re.findall(r'history\.replaceState\(null,"","#"\+sel\)', JS)), 2)
        self.assertEqual(len(re.findall(r'if\(sel&&!SOLO\) history\.replaceState\(null,"","#"\+sel\)', JS)), 2)
        self.assertIn("function renderTable(){ if(SOLO) return;", JS)   # no table drawn

    def test_the_panel_closes_while_it_floats_and_a_row_opens_it_again(self):
        self.assertIn("body.detached:not(.reading):not(.in-screens) .panel{display:none}", CSS)
        self.assertIn("body.detached.in-screens:not(.reading) .workspace{display:none}", CSS)    # the screens take the table's place
        self.assertIn('id="float-view"', HTML)
        self.assertIn("body.detached:not(.reading) .frame{grid-template-columns:minmax(0,1fr)}", CSS)
        self.assertIn('id="read-close"', HTML)
        self.assertIn('else if(!d.error&&S.threads.ORCH) sel="ORCH";', JS)    # closed: back on the orchestrator
        self.assertIn('view==="screens"&&S.threads.ORCH) scrPick("ORCH");', JS)                  # and the deck is on its card
        self.assertIn('if(floats()){ readOpen=true; applyRead(); } render();', JS)   # a click on a thread's row opens it
        self.assertIn('if(floats()&&!readOpen&&view!=="screens") return;', JS)   # a closed panel with no cards reports nothing as read

    def test_the_main_window_reports_what_you_read(self):
        self.assertIn('post("/api/looking",{thread:tid,via})', JS)
        self.assertIn('lookSend(t.id,view==="screens"?"screen":"chat")', JS)

    def test_the_text_box_sends_the_thread_along(self):
        self.assertIn('outSend(tid,text,{by:"you",via:"typed",...extra})', JS)     # the outbox sends it, with these fields
        self.assertEqual(JS.count("sendBox($(\"msg\").value)") + JS.count("sendBox(e.target.value)"), 2)
        self.assertIn("x=lookExtra();", JS)


@unittest.skipUnless(NODE, "node is not installed")
class PageFunctions(unittest.TestCase):
    def test_the_thread_goes_along_only_from_the_solo_page_while_its_line_shows(self):
        f = const("lookExtra")
        cases = []
        for solo, hidden, sel in ((True, False, "ORCH"), (False, False, "ORCH"), (True, True, "ORCH"), (True, False, "T1")):
            cases.append(node(f"const SOLO={str(solo).lower()}, sel='{sel}', S={{looking:{{thread:'T116',title:'x'}}}};"
                              f"const $=()=>({{hidden:{str(hidden).lower()}}});\n{f}\n"
                              "console.log(JSON.stringify(lookExtra()??null));"))
        self.assertEqual(cases, [{"looking": "T116"}, None, None, None])

    def test_send_puts_it_in_the_body_and_nothing_without_it(self):
        base = "\n".join([
            "const el={value:'',dataset:{},textContent:'',placeholder:'',classList:{add(){},remove(){}},focus(){}};",
            "const $=()=>el; let sel='ORCH', connected=true, scrPin=null; const pendingAtt={}; let draftFor=null;",
            "const render=()=>{}, renderPanel=()=>{}, renderTray=()=>{}, status=()=>{}, scrWritten=()=>{}, scrRender=()=>{}, scrLeave=()=>{};",
            "const view='chat', scrNeeds=()=>false, setTimeout=()=>{}; let S={threads:{ORCH:{id:'ORCH'}}}; const bodies=[];",
            "const outSend=(thread,text,extra)=>{ bodies.push({thread,text,...extra}); return Promise.resolve({}); };",
            func("send"),
        ])
        got = node(base + "\n(async()=>{ send('hi',true,{looking:'T116'}); send('again',true);"
                          " console.log(JSON.stringify(bodies)); })();")
        self.assertEqual(got, [{"thread": "ORCH", "text": "hi", "by": "you", "via": "typed", "looking": "T116"},
                               {"thread": "ORCH", "text": "again", "by": "you", "via": "typed"}])

    def test_the_feed_carries_looking_into_the_page_state(self):
        f = func("applyPush")
        got = node(f + "\nlet s=applyPush({},{full:true,threads:{},messages:[],permissions:[],alwaysAllowed:{},"
                       "looking:{thread:'T116',title:'x',via:'chat',at:'a'}}); const a=s.looking;"
                       " s=applyPush(s,{seq:2,threads:{set:{T1:{id:'T1'}}}}); const b=s.looking;"
                       " s=applyPush(s,{seq:3,looking:null}); const c=s.looking;"
                       " s=applyPush(s,{seq:4,looking:{thread:'T1'}});"
                       " console.log(JSON.stringify([a,b,c,s.looking]));")
        self.assertEqual(got, [{"thread": "T116", "title": "x", "via": "chat", "at": "a"},
                               {"thread": "T116", "title": "x", "via": "chat", "at": "a"}, None, {"thread": "T1"}])

    def test_a_message_that_names_a_thread_gets_its_tag(self):
        got = node(const("esc") + const("aboutTag") +
                   "console.log(JSON.stringify([aboutTag({looking:{thread:'T116',title:'x'}}),aboutTag({text:'hi'}),aboutTag({looking:'T7'})]));")
        self.assertIn(">about T116</span>", got[0])
        self.assertIn('class="about"', got[0])
        self.assertEqual(got[1], "")
        self.assertIn(">about T7</span>", got[2])

    def test_reported_once_per_change_after_a_pause(self):
        body = "\n".join([
            "let lookWant='', lookSent='', lookTimer=0, fail=false; const posts=[];",
            "const post=(p,b)=>{ posts.push([p,b]); return fail ? Promise.reject(new TypeError('away')) : Promise.resolve({}); };",
            func("lookSend"),
            "const wait=ms=>new Promise(r=>setTimeout(r,ms));",
            "(async()=>{ lookSend('T1','chat'); lookSend('T1','chat'); await wait(100); lookSend('T1','chat');",
            "  const early=posts.length; await wait(500); const one=posts.length;",
            "  lookSend('T2','screen'); await wait(100); lookSend('T1','chat'); await wait(500);",   # back to T1 within 400 ms: nothing new
            "  fail=true; lookSend('T3','chat'); await wait(500); lookSend('T3','chat'); await wait(500);",   # the board is away: said again
            "  console.log(JSON.stringify({early,one,posts})); })();",
        ])
        got = node(body)
        self.assertEqual(got["early"], 0)
        self.assertEqual(got["one"], 1)
        self.assertEqual(got["posts"], [["/api/looking", {"thread": "T1", "via": "chat"}],
                                        ["/api/looking", {"thread": "T3", "via": "chat"}],
                                        ["/api/looking", {"thread": "T3", "via": "chat"}]])

    def test_while_it_floats_the_main_window_keeps_the_thread_you_read(self):
        def follow(sel, seen, last, view="chat", detached=True, read=True):
            return node("\n".join([
                "const SOLO=false; let focused=0, sent=[], readOpen=" + str(read).lower() + ";",
                "const document={body:{classList:{contains:c=>c==='detached'&&" + str(detached).lower() + "}}};",
                "const window={boardDetach:{focus(){ focused++; }}};",
                "const isOrch=t=>!!t&&t.id==='ORCH', tabOf=t=>t.status;",
                "let S={threads:{ORCH:{id:'ORCH'},T5:{id:'T5',status:'working'},T9:{id:'T9',status:'need'}},looking:null};",
                "let threads=Object.values(S.threads);",
                f"let sel={json.dumps(sel)}, view='{view}', lookSeen={json.dumps(seen)}, lookLast={json.dumps(last)};",
                "const lookSend=(t,v)=>sent.push([t,v]);",
                const("floats"), const("orchAway"), const("focusFloat"), func("lookBack"), func("lookFollow"),
                "lookFollow(); console.log(JSON.stringify({sel,focused,sent,lookSeen}));"]))
        # "back to the orchestrator" after an answer: the panel stays on the thread, the floating window comes forward
        self.assertEqual(follow("ORCH", "T5", "T5"), {"sel": "T5", "focused": 1, "sent": [["T5", "chat"]], "lookSeen": "T5"})
        # the panel is closed while it floats: the first thread that needs you is picked, but nothing is reported as read
        self.assertEqual(follow("ORCH", "T5", "T5", read=False)["sent"], [])
        # it just opened (or the page just loaded): the thread read before, or the first that needs you, no focus
        self.assertEqual(follow("ORCH", None, None)["sel"], "T9")
        self.assertEqual(follow("ORCH", None, None)["focused"], 0)
        # nothing else to show: the orchestrator stays selected, its window is not called again on every redraw
        self.assertEqual(follow("ORCH", "ORCH", None)["focused"], 0)
        # not floating, or in the cards: the orchestrator is selected as before and nothing is sent for it
        self.assertEqual(follow("ORCH", "T5", "T5", detached=False), {"sel": "ORCH", "focused": 0, "sent": [], "lookSeen": "ORCH"})
        self.assertEqual(follow("ORCH", "T5", "T5", view="screens")["sel"], "ORCH")
        # a card's thread in the cards
        self.assertEqual(follow("T9", "screens", None, view="screens", detached=False)["sent"], [["T9", "screen"]])


STATE = {
    "threads": {
        "ORCH": {"id": "ORCH", "title": "orchestrator", "status": "need", "driver": "board", "run": "idle",
                 "engine": "claude", "updated": "2026-12-13T09:00:00Z"},
        "T116": {"id": "T116", "title": "floating panel", "status": "need", "driver": "board", "run": "idle",
                 "engine": "claude", "needs": "pick one", "updated": "2026-12-13T09:30:00Z"},
    },
    "messages": [], "permissions": [], "alwaysAllowed": {},
    "looking": {"thread": "T116", "title": "floating panel", "via": "chat", "at": "2026-12-13T10:00:00Z"},
}

# after the page settled: what the test reads back, in the title (the fake board adds this to the page it serves)
PROBE = """<script>setTimeout(()=>{ const q=s=>document.querySelector(s), cs=s=>q(s)?getComputedStyle(q(s)):{};
  document.title="PROBE"+JSON.stringify({body:document.body.className, workspace:cs(".workspace").display,
    looking:q("#looking").hidden?null:q("#looking").textContent, focus:(document.activeElement||{}).id||"",
    box:parseFloat(cs("#msg").minHeight), vh:innerHeight, detach:cs("#detach-key").display, screens:cs("#panel-view").display,
    rows:document.querySelectorAll("#rows tr[data-t]").length, hash:location.hash, view:localStorage.getItem("board.view"),
    disabled:q("#msg").disabled, panel:cs(".panel").display, wsw:Math.round(q(".workspace").getBoundingClientRect().width),
    sel:(q("tbody tr[aria-selected=true]")||{dataset:{}}).dataset.t||"", closeKey:cs("#read-close").display,
    floatView:cs("#float-view").display, scrW:Math.round(q("#screens")?q("#screens").getBoundingClientRect().width:0),
    s1:window.__s1||null}); },2500);</script>"""

# the page as the main window is while the orchestrator floats (static/detach.js says so with this event), and after it closed
FLOAT = "document.body.classList.add('detached'); window.dispatchEvent(new CustomEvent('board:detach',{detail:{open:true,kind:'pip'}}));"
DETACH = {"read": "<script>setTimeout(()=>{ " + FLOAT + " },900); setTimeout(()=>document.querySelector('tr[data-t=\"T116\"]').click(),1300);"
                  " setTimeout(()=>{ const q=s=>document.querySelector(s); window.__s1={panel:getComputedStyle(q('.panel')).display,"
                  " closeKey:getComputedStyle(q('#read-close')).display}; q('#read-close').click(); },1700);</script>",
          "toscreens": "<script>setTimeout(()=>{ " + FLOAT + " },900); setTimeout(()=>document.getElementById('float-view').click(),1400);</script>",
          "open":"<script>setTimeout(()=>{ document.body.classList.add('detached'); window.dispatchEvent(new CustomEvent('board:detach',{detail:{open:true,kind:'pip'}})); },1200);</script>",
          "closed": "<script>setTimeout(()=>{ document.body.classList.add('detached'); window.dispatchEvent(new CustomEvent('board:detach',{detail:{open:true,kind:'pip'}})); },900); setTimeout(()=>{ document.body.classList.remove('detached'); window.dispatchEvent(new CustomEvent('board:detach',{detail:{open:false}})); },1500);</script>"}


HOLD = 3.0


class FakeBoard(BaseHTTPRequestHandler):
    posts: ClassVar[list] = []

    def log_message(self, *a):
        pass

    def send_body(self, code, body, ctype="application/json"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/panel"):
            extra = next((v for k, v in DETACH.items() if f"detach={k}" in self.path), "")
            page = HTML
            if "view=chat" in self.path:       # the main window as it is for someone who chose the chat view
                page = page.replace('<script src="/static/board.js">', "<script>localStorage.setItem('board.view','chat')</script><script src=\"/static/board.js\">")
            return self.send_body(200, page.replace("</body>", extra + PROBE + "</body>"), "text/html; charset=utf-8")
        if path.startswith("/static/"):
            f = ROOT / "static" / path[len("/static/"):]
            if f.is_file() and f.parent == ROOT / "static":
                kind = {".js": "text/javascript", ".css": "text/css"}.get(f.suffix, "application/octet-stream")
                return self.send_body(200, f.read_bytes(), kind + "; charset=utf-8")
            return self.send_body(404, "{}")
        if path == "/api/state":
            return self.send_body(200, json.dumps(STATE))
        if path == "/api/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            # the whole page state, as a fresh connection gets it; then the stream ends and the page waits long before
            # it opens again (an open stream would hold the browser's virtual clock)
            self.wfile.write(("retry: 600000\ndata: " + json.dumps({"full": True, "seq": 1, **STATE}) + "\n\n").encode())
            self.wfile.flush()
            time.sleep(HOLD)
            return
        self.send_body(404, "{}")

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = None
        FakeBoard.posts.append((self.path, body))
        self.send_body(200, "{}")


@unittest.skipUnless(BROWSER, "no Chrome or Edge on this PC")
class InABrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeBoard)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def load(self, path, width=420):
        FakeBoard.posts = []
        with tempfile.TemporaryDirectory(prefix="board-floating-") as d:
            r = subprocess.run([BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", *NO_SANDBOX,
                                f"--user-data-dir={pathlib.Path(d) / 'p'}", f"--window-size={width},900",
                                "--virtual-time-budget=4000", "--dump-dom", f"http://127.0.0.1:{self.port}{path}"],
                               capture_output=True, text=True, encoding="utf-8", timeout=120)
        if os.name != "nt" and "<html" not in r.stdout:
            self.skipTest("the browser on this machine gave no page at all: it does not run headless here")
        m = re.search(r"<title>PROBE(.*?)</title>", r.stdout, re.S)
        self.assertTrue(m, r.stdout[-800:] + r.stderr[-800:])
        return json.loads(m.group(1).replace("&quot;", '"').replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")), r.stdout

    def test_the_panel_page_is_the_orchestrator_alone(self):
        got, dom = self.load("/panel")
        self.assertIn("solo", got["body"].split(), got)
        self.assertEqual(got["workspace"], "none", got)                  # no table
        self.assertEqual(got["rows"], 0, got)                            # and none drawn
        self.assertEqual((got["detach"], got["screens"]), ("none", "none"), got)
        self.assertIsNotNone(got["looking"], got)
        self.assertIn("looking at T116", got["looking"])
        self.assertIn("floating panel", got["looking"])
        self.assertIn("<b>T116</b>", dom)
        self.assertFalse(got["disabled"], got)
        self.assertEqual(got["focus"], "msg", got)                       # dictation types into the box at once
        self.assertGreaterEqual(got["box"], 0.29 * got["vh"], got)       # a large box: 30vh at least
        self.assertEqual(got["hash"], "", got)
        self.assertIsNone(got["view"], got)                              # the main window's view is left alone
        self.assertNotIn("/api/looking", [p for p, _ in FakeBoard.posts])

    def test_the_main_window_reports_the_thread_it_shows(self):
        got, _ = self.load("/#T116")
        self.assertNotIn("solo", got["body"].split(), got)
        self.assertNotEqual(got["workspace"], "none", got)
        self.assertIsNone(got["looking"], got)                           # the line is the floating page's only
        looked = [b for p, b in FakeBoard.posts if p == "/api/looking"]
        self.assertEqual(len(looked), 1, FakeBoard.posts)
        self.assertEqual(looked[0]["thread"], "T116")
        self.assertIn(looked[0]["via"], ("chat", "screen"))


    def test_while_the_orchestrator_floats_the_panel_is_closed_and_the_table_has_the_width(self):
        got, _ = self.load("/?detach=open&view=chat", 1300)
        self.assertIn("detached", got["body"].split(), got)
        self.assertEqual(got["panel"], "none", got)                      # the board's own panel is hidden
        self.assertGreater(got["wsw"], 1300 - 120, got)                  # the table has the whole width (not 1300 minus the panel)
        self.assertEqual(got["closeKey"], "none", got)                   # nothing to close: the panel is not open
        self.assertNotEqual(got["floatView"], "none", got)               # and a way to the screens is in the table's bar

    def test_while_it_floats_the_screens_take_the_whole_width_instead_of_the_table(self):
        got, _ = self.load("/?detach=open", 1300)                        # the screens are the board's default view
        self.assertIn("in-screens", got["body"].split(), got)
        self.assertEqual(got["workspace"], "none", got)                  # no table
        self.assertNotEqual(got["panel"], "none", got)                   # the cards are there
        self.assertGreater(got["scrW"], 600, got)                        # and have the space, not a 342 px column
        self.assertEqual(got["floatView"], "none", got)                  # the panel's own key switches back to the table

    def test_the_table_hands_over_to_the_screens_with_one_click_while_it_floats(self):
        got, _ = self.load("/?detach=toscreens&view=chat", 1300)
        self.assertIn("in-screens", got["body"].split(), got)
        self.assertEqual(got["workspace"], "none", got)
        self.assertGreater(got["scrW"], 600, got)
        self.assertEqual(got["view"], "screens", got)                    # the choice is kept like any other switch

    def test_a_click_on_a_row_opens_the_panel_and_its_cross_closes_it_again(self):
        got, _ = self.load("/?detach=read&view=chat", 1300)
        self.assertNotEqual(got["s1"]["panel"], "none", got)             # after the click on T116's row: the panel is open
        self.assertEqual(got["s1"]["closeKey"], "grid", got)             # with its cross
        self.assertEqual(got["panel"], "none", got)                      # the cross closed it: the table has the width again
        self.assertEqual(got["closeKey"], "none", got)
        self.assertGreater(got["wsw"], 1300 - 120, got)

    def test_closing_the_floating_window_brings_the_orchestrator_panel_back(self):
        got, _ = self.load("/?detach=closed", 1300)
        self.assertNotIn("detached", got["body"].split(), got)
        self.assertNotEqual(got["panel"], "none", got)                   # the panel is back
        self.assertLess(got["wsw"], 1300 - 300, got)                     # the panel takes its column again
        self.assertEqual(got["sel"], "ORCH", got)                        # on the orchestrator, not the thread read before


if __name__ == "__main__":
    unittest.main()
