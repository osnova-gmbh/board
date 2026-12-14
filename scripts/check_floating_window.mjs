// A real-browser check of the floating orchestrator, against a second board (never the live one).
//
//   1. start a second board on its own port and data folder, with some threads in its state.json:
//        BOARD_PORT=7945 BOARD_DATA=<empty folder> python -I server.py
//   2. start Chrome (or Edge, Brave) with a debugging port and its own profile, and open that board in it:
//        chrome --user-data-dir=<new folder> --remote-debugging-port=9333 --remote-allow-origins=* http://127.0.0.1:7945/
//   3. node scripts/check_floating_window.mjs [board port] [debugging port] [screenshot folder]
//
// It reads a thread in the main window, detaches the orchestrator (a real Document Picture-in-Picture window: the
// click is a real mouse event, which the browser needs as a user gesture), checks the main window gave up its panel,
// reads another thread, writes a message in the floating composer and checks that the board stored the thread you
// were looking at with it, closes the panel with its cross, switches to the screens (which then take the whole
// width), then closes the floating window and checks the orchestrator's panel is back.
// Chrome does not offer the PiP window to the debugger, so the floating page is read from the main page's script;
// the script screenshots the main window at each step, and /panel (the page the floating window shows) at the
// window's size, into the screenshot folder (made if it is missing, default ./floating-shots).
// Needs node 22 (WebSocket built in).
import fs from "node:fs";
const BOARD = process.argv[2] || "7945", DEBUG = process.argv[3] || "9333", OUT = process.argv[4] || "floating-shots";
fs.mkdirSync(OUT, { recursive: true });
const sleep = ms => new Promise(r => setTimeout(r, ms));
const tabs = await (await fetch(`http://127.0.0.1:${DEBUG}/json`)).json();
const tab = tabs.find(t => t.type === "page" && t.url.startsWith(`http://127.0.0.1:${BOARD}`));
if (!tab) throw new Error("no tab on the board: open it in the browser first");
function connect(url) {
  return new Promise((res, rej) => {
    const ws = new WebSocket(url); let id = 0; const pend = new Map();
    ws.onmessage = e => { const m = JSON.parse(e.data); const p = m.id && pend.get(m.id); if (p) { pend.delete(m.id); m.error ? p.no(new Error(JSON.stringify(m.error))) : p.ok(m.result); } };
    ws.onopen = () => res({ send: (method, params = {}) => new Promise((ok, no) => { const i = ++id; pend.set(i, { ok, no }); ws.send(JSON.stringify({ id: i, method, params })); }) });
    ws.onerror = rej;
  });
}
const c = await connect(tab.webSocketDebuggerUrl);
const ev = async expr => { const r = await c.send("Runtime.evaluate", { expression: expr, awaitPromise: true, returnByValue: true }); if (r.exceptionDetails) throw new Error(JSON.stringify(r.exceptionDetails).slice(0, 300)); return r.result.value; };
const shot = async name => { const r = await c.send("Page.captureScreenshot", { format: "png" }); fs.writeFileSync(`${OUT}/${name}.png`, Buffer.from(r.data, "base64")); };
const at = async sel => ev(`(()=>{const e=document.querySelector(${JSON.stringify(sel)}); if(!e) return null; const r=e.getBoundingClientRect(); return {x:r.x+r.width/2,y:r.y+r.height/2}})()`);
const click = async sel => { const p = await at(sel); if (!p) throw new Error("not on the page: " + sel); for (const type of ["mouseMoved", "mousePressed", "mouseReleased"]) await c.send("Input.dispatchMouseEvent", { type, x: p.x, y: p.y, button: "left", clickCount: 1, buttons: type === "mousePressed" ? 1 : 0 }); };
const F = "documentPictureInPicture.window.document.querySelector('iframe').contentDocument";
const checks = []; const check = (name, ok, got) => { checks.push(ok); console.log((ok ? "ok   " : "FAIL ") + name + (ok ? "" : "  got: " + JSON.stringify(got))); };

await c.send("Runtime.enable"); await c.send("Page.enable"); await c.send("Page.bringToFront");
await c.send("Emulation.setDeviceMetricsOverride", { width: 1300, height: 850, deviceScaleFactor: 1, mobile: false });
await c.send("Page.navigate", { url: `http://127.0.0.1:${BOARD}/` }); await sleep(2500);
await ev("localStorage.setItem('board.view','chat')");     // the chat view: threads in a table beside the panel
await c.send("Page.navigate", { url: `http://127.0.0.1:${BOARD}/` }); await sleep(4500);
const rows = await ev("[...document.querySelectorAll('tbody tr[data-t]')].map(r=>r.dataset.t).filter(t=>t!=='ORCH')");
if (rows.length < 2) throw new Error("the board needs two threads besides the orchestrator");
const [A, B] = rows;
await click(`tbody tr[data-t="${A}"]`); await sleep(1200);
check("the panel shows the thread read before detaching", await ev("getComputedStyle(document.querySelector('.panel')).display") !== "none");
await shot("floating-1-before");
await click("#detach-key");
for (let i = 0; i < 40; i++) {      // the floating page loads on its own: wait for its text box (up to 10 s on a slow PC)
  await sleep(250);
  if (await ev(`(()=>{try{return !!${F}.getElementById('msg')}catch(e){return false}})()`)) break;
}
await sleep(1500);
check("a Document Picture-in-Picture window opened", await ev("!!(window.documentPictureInPicture&&documentPictureInPicture.window)"), null);
check("the board's own panel is closed", await ev("getComputedStyle(document.querySelector('.panel')).display") === "none", null);
const w = await ev("Math.round(document.querySelector('.workspace').getBoundingClientRect().width)");
check("the table has the whole width", w > 1300 - 120, w);
check("the floating page is /panel", (await ev(`${F}.location.pathname`)) === "/panel", null);
check("its composer has the focus", (await ev(`(${F}.activeElement||{}).id`)) === "msg", null);
check("it shows the thread looked at", (await ev(`${F}.getElementById('looking').textContent`)).includes(A), await ev(`${F}.getElementById('looking').textContent`));
await shot("floating-2-detached");
await click(`tbody tr[data-t="${B}"]`); await sleep(1500);
check("a click on a row opens the panel for that thread", await ev("getComputedStyle(document.querySelector('.panel')).display") !== "none", null);
check("the floating line follows what is read", (await ev(`${F}.getElementById('looking').textContent`)).includes(B), await ev(`${F}.getElementById('looking').textContent`));
const text = "what does this mean for the schedule?";
await ev(`(()=>{const d=${F}; const ta=d.getElementById('msg'); ta.focus(); d.execCommand('insertText',false,${JSON.stringify(text)}); d.getElementById('msg').dispatchEvent(new d.defaultView.KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true})); })()`);
await sleep(2500);
const msgs = JSON.parse(await ev("fetch('/api/state').then(r=>r.json()).then(s=>JSON.stringify(s.messages.filter(m=>m.thread==='ORCH')))"));
const sent = msgs.find(m => m.text === text);
check("the board stored the message with the thread looked at", !!sent && sent.looking && sent.looking.thread === B, sent);
check("the focus stays in the floating composer", (await ev(`(${F}.activeElement||{}).id`)) === "msg", null);
await shot("floating-3-after-send");
await click("#read-close"); await sleep(600);
check("the cross closes the panel again", await ev("getComputedStyle(document.querySelector('.panel')).display") === "none", null);
check("a way to the screens is in the table's bar", await ev("getComputedStyle(document.getElementById('float-view')).display") !== "none", null);
await click("#float-view"); await sleep(1500);
const deck = await ev("Math.round(document.getElementById('screens').getBoundingClientRect().width)");
check("the screens take the place of the table", await ev("document.body.classList.contains('in-screens')") && await ev("getComputedStyle(document.querySelector('.workspace')).display") === "none", null);
check("and have the width to read", deck > 600, deck);
await shot("floating-4-screens");
await ev("documentPictureInPicture.window.close()"); await sleep(1500);
check("closing the floating window brings the orchestrator's panel back", await ev("getComputedStyle(document.querySelector('.panel')).display") !== "none" && !document_has_detached(await ev("document.body.className")), null);
check("on the orchestrator", await ev("(document.querySelector('tbody tr[aria-selected=true]')||{dataset:{}}).dataset.t") === "ORCH", null);
check("the text box writes to the orchestrator", (await ev("document.getElementById('msg').placeholder")).includes("orchestrator"), await ev("document.getElementById('msg').placeholder"));
await shot("floating-5-docked");
// the page the floating window shows, at the window's size (a new tab, closed again)
const pt = await (await fetch(`http://127.0.0.1:${DEBUG}/json/new?${encodeURIComponent(`http://127.0.0.1:${BOARD}/panel?floating=pip`)}`, { method: "PUT" })).json();
const p = await connect(pt.webSocketDebuggerUrl);
await p.send("Page.enable"); await p.send("Emulation.setDeviceMetricsOverride", { width: 420, height: 900, deviceScaleFactor: 1, mobile: false }); await sleep(4000);
fs.writeFileSync(`${OUT}/floating-6-panel-page.png`, Buffer.from((await p.send("Page.captureScreenshot", { format: "png" })).data, "base64"));
await fetch(`http://127.0.0.1:${DEBUG}/json/close/${pt.id}`);
await ev("localStorage.removeItem('board.view')");
function document_has_detached(cls) { return cls.split(" ").includes("detached"); }
process.exit(checks.every(Boolean) ? 0 : 1);
