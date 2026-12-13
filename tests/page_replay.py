"""Read-only: draw the board's page from a copy of a real state file in a headless browser, with no board behind it,
and report which tab each thread lands in and what its row says. The page's own static/board.js runs as it is; its
connection is a stub that hands it the state once, and every request it makes answers "{}" without leaving the page,
so nothing is sent anywhere and nothing is written.
Usage:  python -I tests\\page_replay.py [state.json] [--shots DIR]
   state.json: default data/state.json of the board this file belongs to (read, never written).
   --shots DIR: also writes screenshots at desktop (1440x900) and phone (390x844) width into DIR.
Prints JSON: {"tabs": {"need": [...], "working": [...], "done": n}, "rows": {tid: {"tab", "line"}}}."""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
BROWSERS = [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", shutil.which("chromium") or "",
            shutil.which("chromium-browser") or "", shutil.which("google-chrome") or ""]
BROWSER = next((b for b in BROWSERS if b and pathlib.Path(b).is_file()), "")
NO_SANDBOX = [] if os.name == "nt" else ["--no-sandbox"]

STUB = """<script>
window.__STATE__=%s;
class EventSource{ constructor(u){ this.readyState=1; setTimeout(()=>{ this.onopen&&this.onopen();
  this.onmessage&&this.onmessage({data:JSON.stringify(Object.assign({full:true},window.__STATE__))}); },0); }
  addEventListener(){} close(){} }
window.EventSource=EventSource;
window.fetch=()=>Promise.resolve(new Response("{}",{status:200,headers:{"Content-Type":"application/json"}}));
navigator.sendBeacon=()=>true;
</script>"""
# after the page drew: every thread's tab (the page's own tabOf) and its row's text, into the title
PROBE = """
const probe=tries=>{ try{ if(!Object.keys(S.threads).length&&tries>0) return setTimeout(()=>probe(tries-1),200);
  render();                                          // draw now: a slow machine may not have drawn the frame yet
  const out={tabs:{need:[],working:[]},done:0,rows:{}};
  for(const t of Object.values(S.threads)){ if(isOrch(t)) continue; const k=tabOf(t);
    if(k==="done"){ out.done++; continue; } (out.tabs[k]=out.tabs[k]||[]).push(t.id);
    const tr=document.querySelector('tr[data-t="'+t.id+'"]');
    out.rows[t.id]={tab:k, line:tr?(tr.innerText||tr.textContent).replace(/\\s+/g," ").trim().slice(0,220):""}; }
  for(const k in out.tabs) out.tabs[k].sort();
  document.title="R"+JSON.stringify(out); }catch(e){ document.title="E"+e; } };
setTimeout(()=>probe(25),%d);
"""


def page_html(state: dict, filt: str = "need") -> str:
    sys.path.insert(0, str(ROOT))
    os.environ.setdefault("BOARD_DATA", tempfile.mkdtemp(prefix="board-page-replay-"))
    from board import payload
    page = payload.page_state(state)
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "static" / "board.js").read_text(encoding="utf-8")
    js = js.replace('filter="need"', f'filter="{filt}"', 1)
    css = (ROOT / "static" / "board.css").as_uri()
    html = html.replace('href="/static/board.css"', f'href="{css}"')
    data = json.dumps(page).replace("</", "<\\/")
    end = js.rstrip().rfind("})();")
    js = js[:end] + PROBE % 1500 + js[end:]       # inside the page's own scope, where S and tabOf live
    return html.replace('<script src="/static/board.js"></script>',
                        STUB % data + "<script>" + js.replace("</script>", "<\\/script>") + "</script>")


def run(state: dict, shots: str = "", filt: str = "need") -> dict:
    if not BROWSER:
        raise SystemExit("no Chrome or Edge on this machine")
    with tempfile.TemporaryDirectory(prefix="board-page-replay-") as d:
        page = pathlib.Path(d) / "page.html"
        page.write_text(page_html(state, filt), encoding="utf-8")
        base = [BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", *NO_SANDBOX,
                f"--user-data-dir={pathlib.Path(d) / 'p'}", "--virtual-time-budget=6000"]
        r = subprocess.run([*base, "--window-size=1440,900", "--dump-dom", page.as_uri()],
                           capture_output=True, text=True, encoding="utf-8", timeout=180)
        if shots:
            out = pathlib.Path(shots).resolve()
            out.mkdir(parents=True, exist_ok=True)
            for w, h in ((1440, 900), (390, 844)):
                subprocess.run([*base, f"--window-size={w},{h}", f"--screenshot={out / f'page-{w}x{h}.png'}", page.as_uri()],
                               capture_output=True, timeout=180)
    import html as _h
    import re
    m = re.search(r"<title>(.*?)</title>", r.stdout, re.S)
    title = _h.unescape(m.group(1)) if m else ""
    if os.name != "nt" and "<html" not in r.stdout:
        return {}                                    # a browser that does not run headless here
    if not title.startswith("R"):
        raise SystemExit("the page did not draw: " + (title or r.stdout[-400:] + r.stderr[-400:]))
    return json.loads(title[1:])


if __name__ == "__main__":
    args = [a for a in sys.argv[1:]]
    shots = ""
    if "--shots" in args:
        i = args.index("--shots")
        shots = args[i + 1]
        del args[i:i + 2]
    path = pathlib.Path(args[0]) if args else ROOT / "data" / "state.json"
    print(json.dumps(run(json.loads(path.read_text(encoding="utf-8")), shots), indent=1))
