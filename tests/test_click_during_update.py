"""A live update that comes in while a button is pressed does not swallow the click.

11 Dec: "Approved, merge it" under the orchestrator's chat (and in the table) did nothing, click after click, while the
orchestrator worked with messages queued. Each live update redraws the table and the chat with innerHTML; a button
redrawn between press and release is a new element, and the browser gives the click to no button at all. Now an update
that comes in while a mouse button is down waits until the click is through.
The test presses and releases a real mouse button in Chrome or Edge (DevTools protocol, driven from node) with an update
arriving in between: once drawn at once, as before (the click is lost), once through the page's own guard.
Run:  python -I tests\\test_click_during_update.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import browser_fixture

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_index_ui import NODE, func
from test_open_questions import BROWSER, NO_SANDBOX

# the guard as the page has it, a box redrawn on every update like the chat, and every click on a button counted
PAGE_JS = "\n".join([
    "let pressed=false, heldEvs=[], heldTimer=null, n=0; const clicks=[], drawn=[];",
    func("holdWhilePressed"), func("letGo"), func("pressGuard"),
    "const land=ev=>{ n++; document.getElementById('box').innerHTML=`<button id=\"b\" data-n=\"${n}\">Approved, merge it</button>`;"
    " drawn.push([ev.data, clicks.length]); };",
    "land({data:'first'}); pressGuard(land);",
    "document.addEventListener('click',e=>{ const b=e.target.closest('button'); clicks.push(b?b.dataset.n:'none'); });",
])

# node: start nothing, only talk to the browser over its DevTools socket
DRIVER = r"""
const [port, mode] = process.argv.slice(2);
const sleep = ms => new Promise(r => setTimeout(r, ms));
(async () => {
  let page = null;
  for (let k = 0; k < 100 && !page; k++) {
    try { page = (await (await fetch(`http://127.0.0.1:${port}/json`)).json()).find(x => x.type === "page" && x.url.endsWith("page.html")); } catch (e) {}
    if (!page) await sleep(100);
  }
  if (!page) throw new Error("the test page did not open");
  const ws = new WebSocket(page.webSocketDebuggerUrl); let id = 0; const wait = new Map();
  await new Promise((ok, no) => { ws.onopen = ok; ws.onerror = no; });
  ws.onmessage = m => { const d = JSON.parse(m.data); if (wait.has(d.id)) { wait.get(d.id)(d.result); wait.delete(d.id); } };
  const send = (method, params={}) => new Promise(r => { const i = ++id; wait.set(i, r); ws.send(JSON.stringify({id:i, method, params})); });
  const js = async e => (await send("Runtime.evaluate", {expression:e, returnByValue:true, awaitPromise:true})).result.value;
  let at = null;   // the page has loaded and drawn its button
  for (let k = 0; k < 100 && !at; k++) {
    at = await js("(()=>{ const b=document.readyState==='complete'&&document.getElementById('b'); if(!b) return null; const r=b.getBoundingClientRect(); return [r.x+r.width/2, r.y+r.height/2]; })()");
    if (!at) await sleep(100);
  }
  if (!at) throw new Error("the test page drew no button");
  const mouse = type => send("Input.dispatchMouseEvent", {type, x:at[0], y:at[1], button:"left", buttons:type==="mousePressed"?1:0, clickCount:1});
  await mouse("mousePressed");
  await js(mode === "guarded" ? "holdWhilePressed({data:'update'},land)" : "land({data:'update'})");   // an update arrives
  await mouse("mouseReleased");
  await sleep(100);
  console.log(JSON.stringify(await js("({clicks, drawn})")));
  ws.close(); process.exit(0);
})().catch(e => { console.error(String(e)); process.exit(1); });
"""


@unittest.skipUnless(NODE and BROWSER, "needs node and Chrome or Edge")
class ClickDuringUpdate(unittest.TestCase):
    def press_with_update(self, mode):
        with tempfile.TemporaryDirectory(prefix="board-click-", ignore_cleanup_errors=True) as d:
            page = pathlib.Path(d) / "page.html"
            page.write_text('<!doctype html><html><head><meta charset="utf-8"></head><body><div id="box"></div><script>'
                            + PAGE_JS + "</script></body></html>", encoding="utf-8")
            prof = pathlib.Path(d) / "p"
            url, _ = self.enterContext(browser_fixture.serve(page))
            br = subprocess.Popen([BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", *NO_SANDBOX,
                                   "--remote-debugging-port=0", f"--user-data-dir={prof}", url],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                port_file, end = prof / "DevToolsActivePort", time.time() + 30

                def port_text():
                    # Windows: the browser holds the file open while it writes it; a read then is refused, not empty
                    try:
                        return port_file.read_text().strip() if port_file.is_file() else ""
                    except OSError:
                        return ""
                while not (said := port_text()):
                    if time.time() > end or br.poll() is not None:
                        self.skipTest("the browser gave no DevTools port: it does not run headless here")
                    time.sleep(0.1)
                port = said.split()[0]
                r = subprocess.run([NODE, "-", port, mode], input=DRIVER, capture_output=True, text=True, encoding="utf-8",
                                   timeout=60)
                self.assertEqual(r.returncode, 0, r.stderr)
                return json.loads(r.stdout)
            finally:
                if os.name == "nt":   # the browser's helper processes too, so its profile folder can go
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(br.pid)], capture_output=True, check=False)
                br.kill()
                try:
                    br.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    pass

    def test_an_update_drawn_at_once_loses_the_click(self):
        # what the board did: the button under the mouse is replaced, and no button gets the click (Chrome sends none)
        got = self.press_with_update("unguarded")
        self.assertEqual([c for c in got["clicks"] if c != "none"], [])

    def test_the_guard_keeps_the_click_and_draws_the_update_after_it(self):
        got = self.press_with_update("guarded")
        self.assertEqual(got["clicks"], ["1"])                      # the button that was pressed got the click
        self.assertEqual(got["drawn"], [["first", 0], ["update", 1]])  # the update landed, after the click


if __name__ == "__main__":
    unittest.main()
