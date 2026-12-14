"""The detach key: the orchestrator's chat opens as a floating window (Document Picture-in-Picture, or a popup).

static/detach.js opens /panel always on top where the browser can, falls back to a popup, and keeps the main page's
"detached" state right across reloads through a BroadcastChannel heartbeat from the floating page.
Run:  python -I tests\\test_detach.py
"""
import http.server
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import threading
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
JS = (ROOT / "static" / "detach.js").read_text(encoding="utf-8")
BROWSERS = [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", shutil.which("chromium") or shutil.which("google-chrome") or ""]
# off Windows the browser is a test runner's Chromium, which has no sandbox it could use for a local test page
NO_SANDBOX = [] if os.name == "nt" else ["--no-sandbox"]


class DetachScript(unittest.TestCase):
    def test_picture_in_picture_window_is_tall_and_narrow(self):
        self.assertRegex(JS, r"requestWindow\(\{width:WIDTH,height\}\)")
        self.assertIn("WIDTH=420", JS)
        self.assertIn("Math.min(screen.availHeight-40,980)", JS)
        self.assertIn('"/panel?floating=pip"', JS)

    def test_popup_fallback(self):
        self.assertIn('window.open("/panel?floating=popup","board-orchestrator",`popup,width=${WIDTH},height=${height},', JS)
        self.assertRegex(JS, r"win\.closed\) dock\(\); \},1000\)")
        self.assertIn("error:", JS)

    def test_close_is_heard(self):
        self.assertIn('w.addEventListener("pagehide"', JS)
        self.assertIn('new BroadcastChannel(CHANNEL)', JS)
        self.assertIn('CHANNEL="board-floating-panel"', JS)
        self.assertIn("setInterval(alive,2000)", JS)
        self.assertIn("Date.now()-lastAlive>6000", JS)

    def test_state_event_and_api(self):
        self.assertIn('new CustomEvent("board:detach"', JS)
        self.assertIn('classList.add("detached")', JS)
        self.assertIn('classList.add("floating")', JS)
        self.assertIn('closest("#detach-key,[data-detach]")', JS)
        self.assertIn("window.boardDetach={open,close,focus,isOpen:", JS)

    def test_no_browser_api_is_assumed(self):
        # without BroadcastChannel or PiP the script must still load
        self.assertRegex(JS, r"try\{ channel=new BroadcastChannel")
        self.assertIn('typeof pip.requestWindow==="function"', JS)


# the main page: no PiP in this browser, a key, and a log of what happened sent back to the test server;
# the /hold frame keeps the page loading until the log is in, so --dump-dom (and the browser) end only then
MAIN = """<!doctype html><html><head><meta charset="utf-8"><title>main</title></head><body>
<button id="detach-key">detach</button>
<iframe src="/hold" hidden></iframe>
<script>
// the browser's own API is a getter on the prototype: an own property hides it
const stub=v=>Object.defineProperty(window,"documentPictureInPicture",{value:v,configurable:true,writable:true});
stub(undefined);
</script>
<script src="/static/detach.js"></script>
<script>
const log={events:[],sent:[]}, key=document.getElementById("detach-key");
// wait until the condition holds (channel messages take a moment), at most two seconds
const until=async(ok,ms=2000)=>{ for(const t0=Date.now(); !ok()&&Date.now()-t0<ms;) await new Promise(r=>setTimeout(r,20)); };
const wait=ms=>new Promise(r=>setTimeout(r,ms)), isOpen=()=>boardDetach.isOpen();
const state=()=>({detached:document.body.classList.contains("detached"),pressed:key.getAttribute("aria-pressed"),
  title:key.title,kind:boardDetach.kind()});
window.addEventListener("board:detach",e=>log.events.push(e.detail));
const ch=new BroadcastChannel("board-floating-panel");
ch.onmessage=e=>log.sent.push(e.data);
(async()=>{
  try{
    log.start=state();
    ch.postMessage({type:"alive",kind:"pip"}); await wait(300);
    log.otherPip=state();
    ch.postMessage({type:"alive",kind:"popup"}); await until(isOpen);
    log.adopted=state();
    ch.postMessage({type:"bye",kind:"popup"}); await until(()=>!isOpen());
    log.bye=state();
    ch.postMessage({type:"alive",kind:"popup"}); await until(isOpen);
    boardDetach.close(); await until(()=>log.sent.length);
    log.closed=state();
    // the key with a popup: the browser runs with popup blocking off, so it opens (or, if blocked anyway, says so)
    log.events.length=0;
    key.click(); await until(()=>log.events.length);
    log.clicked=state(); log.clickEvents=[...log.events];
    if(isOpen()){ key.click(); await until(()=>!isOpen()); log.reclicked=state(); }
    // a blocked popup
    const realOpen=window.open; window.open=()=>null; log.events.length=0;
    key.click(); await until(()=>log.events.length);
    log.blocked=state(); log.blockedEvents=[...log.events]; window.open=realOpen;
    // Picture-in-Picture, with a frame standing in for the always-on-top window
    let stand=null;
    stub({requestWindow:async size=>{ log.pipSize=size;
      stand=document.createElement("iframe"); document.body.appendChild(stand); return stand.contentWindow; }});
    log.events.length=0;
    key.click(); await until(isOpen);
    log.pip=state();
    const inner=stand.contentDocument.querySelector("iframe");
    log.pipFrame={src:inner&&inner.getAttribute("src")||inner&&inner.src, title:stand.contentDocument.title};
    stand.remove(); await until(()=>!isOpen());   // closing the window fires its pagehide
    log.pipClosed=state(); log.pipEvents=[...log.events];
  }catch(e){ log.error=String(e); }
  fetch("/done",{method:"POST",body:JSON.stringify(log)});
})();
</script></body></html>"""
# a phone's width, no PiP: the key must not be offered; and a desktop popup that never shows the page must dock again,
# with a reason. each runs in an iframe of its own (the detach script reads its own window's width)
NARROW = """<!doctype html><html><body><script>
const inner=(w,extra)=>new Promise(res=>{ const f=document.createElement("iframe"); f.style.cssText="border:0;width:"+w+"px;height:300px"; document.body.appendChild(f);
  f.srcdoc='<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"></head><body><button id="detach-key">detach</button>'
    +'<script>Object.defineProperty(window,"documentPictureInPicture",{value:undefined,configurable:true,writable:true});<\\/script>'
    +'<script src="/static/detach.js"><\\/script><script>'+extra+'<\\/script></body></html>';
  window.addEventListener("message",function h(e){ if(e.source===f.contentWindow){ window.removeEventListener("message",h); res(e.data); } }); });
(async()=>{ const log={};
  log.phone=await inner(360,`(async()=>{ const ev=[]; addEventListener("board:detach",e=>ev.push(e.detail));
    const r=await boardDetach.open(); parent.postMessage({cls:document.body.className,opened:r,events:ev,w:innerWidth,isOpen:boardDetach.isOpen()},"*"); })()`);
  log.wide=await inner(800,`parent.postMessage({cls:document.body.className,w:innerWidth},"*")`);
  // a popup that opens but never shows the page: no heartbeat, so the verify timer docks it
  log.ghost=await inner(800,`(async()=>{ const ev=[]; addEventListener("board:detach",e=>ev.push(e.detail));
    window.open=()=>({closed:false,close(){},focus(){}}); const r=await boardDetach.open(); const during=document.body.className;
    await new Promise(r=>setTimeout(r,4600)); parent.postMessage({opened:r,during,after:document.body.className,events:ev,isOpen:boardDetach.isOpen()},"*"); })()`);
  fetch("/done",{method:"POST",body:JSON.stringify(log)});
})();
</script><iframe src="/hold" hidden></iframe></body></html>"""
PANEL = "<!doctype html><html><body><textarea id=msg></textarea></body></html>"


class _Pages(http.server.BaseHTTPRequestHandler):
    result: dict = {}  # noqa: RUF012 - one test server at a time; the page's log arrives here
    done = threading.Event()

    def do_GET(self):
        if self.path == "/hold":
            _Pages.done.wait(30)
        body, kind = {"/": (MAIN, "text/html"), "/narrow": (NARROW, "text/html"), "/panel": (PANEL, "text/html"),
                      "/static/detach.js": (JS, "text/javascript"), "/hold": ("", "text/html")}.get(self.path.split("?")[0], ("", ""))
        self.send_response(200 if kind else 404)
        self.send_header("Content-Type", (kind or "text/plain") + "; charset=utf-8")
        self.end_headers()
        try:
            self.wfile.write(body.encode("utf-8"))
        except ConnectionError:
            pass   # the browser went away (the popup's page at exit)

    def do_POST(self):
        _Pages.result.update(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.send_response(204)
        self.end_headers()
        _Pages.done.set()

    def log_message(self, *args):
        pass


@unittest.skipUnless(any(b and pathlib.Path(b).is_file() for b in BROWSERS), "no Chrome or Edge on this PC")
class DetachInABrowser(unittest.TestCase):
    """The key in a real browser: a popup where there is no Picture-in-Picture, the blocked case, and PiP itself."""

    def run_page(self, path="") -> dict:
        browser = next(b for b in BROWSERS if b and pathlib.Path(b).is_file())
        _Pages.result.clear()
        _Pages.done.clear()
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Pages)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory(prefix="board-detach-", ignore_cleanup_errors=True) as d:
                out = subprocess.run([browser, "--headless=new", "--disable-gpu", *NO_SANDBOX, "--no-first-run", "--disable-popup-blocking",
                                      f"--user-data-dir={pathlib.Path(d) / 'profile'}",
                                      "--dump-dom", f"http://127.0.0.1:{server.server_address[1]}/{path}"],
                                     capture_output=True, text=True, timeout=90).stdout
        finally:
            server.shutdown()
            server.server_close()
        if os.name != "nt" and "<html" not in out:
            self.skipTest("the browser on this machine gave no page at all: it does not run headless here")
        self.assertTrue(_Pages.done.is_set(), "the page never reported: " + out[:300])
        return dict(_Pages.result)

    def test_detach_key(self):
        log = self.run_page()
        self.assertNotIn("error", log)
        self.assertEqual(log["start"], {"detached": False, "pressed": "false",
                                        "title": "detach the orchestrator into a floating window", "kind": None})
        # another tab's PiP window is not ours
        self.assertFalse(log["otherPip"]["detached"])
        # a popup that outlived a reload: its heartbeat marks the page detached
        self.assertEqual(log["adopted"], {"detached": True, "pressed": "true",
                                          "title": "dock the orchestrator back into the panel", "kind": "popup"})
        self.assertFalse(log["bye"]["detached"])
        # closing a popup without a handle asks it over the channel
        self.assertIn({"type": "close"}, log["sent"])
        self.assertFalse(log["closed"]["detached"])
        # the click: a popup opens (popup blocking is off), a second click docks it back
        clicked = log["clicked"]
        if clicked["detached"]:
            self.assertEqual(clicked["kind"], "popup")
            self.assertEqual(clicked["pressed"], "true")
            self.assertEqual(log["clickEvents"], [{"open": True, "kind": "popup"}])
            self.assertFalse(log["reclicked"]["detached"])
        else:   # this browser blocks popups even so: then it must have said so
            self.assertIn("blocked", log["clickEvents"][-1]["error"])
        # a blocked popup: no state change, an event with the reason
        self.assertFalse(log["blocked"]["detached"])
        self.assertEqual(len(log["blockedEvents"]), 1)
        self.assertFalse(log["blockedEvents"][0]["open"])
        self.assertIn("blocked", log["blockedEvents"][0]["error"])
        # Picture-in-Picture: tall and narrow, the panel inside, docked when the window goes away
        self.assertEqual(log["pipSize"]["width"], 420)
        self.assertLessEqual(log["pipSize"]["height"], 980)
        self.assertEqual(log["pip"]["kind"], "pip")
        self.assertTrue(log["pip"]["detached"])
        self.assertIn("/panel?floating=pip", log["pipFrame"]["src"])
        self.assertTrue(log["pipFrame"]["title"])
        self.assertFalse(log["pipClosed"]["detached"])
        self.assertEqual(log["pipEvents"], [{"open": True, "kind": "pip"}, {"open": False}])
    def test_no_key_where_no_window_can_float(self):
        log = self.run_page("narrow")
        # a phone's width and no PiP: a popup is a tab there, no floating window: no key, and opening says why
        self.assertEqual(log["phone"]["w"], 360)
        self.assertIn("no-detach", log["phone"]["cls"].split())
        self.assertFalse(log["phone"]["opened"])
        self.assertFalse(log["phone"]["isOpen"])
        self.assertEqual(len(log["phone"]["events"]), 1)
        self.assertIn("error", log["phone"]["events"][0])
        # a desktop's width: the key shows
        self.assertNotIn("no-detach", log["wide"]["cls"].split())
        # a popup that never shows the page: it docks again, and says so (never silently nothing)
        ghost = log["ghost"]
        self.assertTrue(ghost["opened"])
        self.assertIn("detached", ghost["during"].split())
        self.assertNotIn("detached", ghost["after"].split())
        self.assertFalse(ghost["isOpen"])
        self.assertEqual(ghost["events"][0], {"open": True, "kind": "popup"})
        self.assertFalse(ghost["events"][-1]["open"])
        self.assertIn("did not open", ghost["events"][-1]["error"])


class DetachIsNeverSilent(unittest.TestCase):
    CSS = (ROOT / "static" / "board.css").read_text(encoding="utf-8")

    def test_error_shows_in_the_screens_too(self):
        # the status line was hidden while the screens show: a refused detach said nothing there (14 Dec)
        self.assertIn("body.in-screens #p-sub:not(.said){display:none}", self.CSS)
        self.assertNotIn("body.in-screens #p-sub{display:none}", self.CSS)

    def test_key_hides_when_nothing_can_float(self):
        self.assertIn("body.no-detach #detach-key{display:none}", self.CSS)
        self.assertIn('classList.toggle("no-detach"', JS)


if __name__ == "__main__":
    unittest.main()
