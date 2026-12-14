"""Read-only: draw the board's page from a copy of a real state file in a headless browser, with no board behind it,
and report which tab each thread lands in and what its row says. The page's own static/board.js runs as it is; its
connection is a stub that hands it the state once, and every request it makes answers "{}" without leaving the page,
so nothing is sent anywhere and nothing is written.
Usage:  python -I tests\\page_replay.py [state.json] [--shots DIR]
   state.json: default data/state.json of the board this file belongs to (read, never written).
   --shots DIR: also writes screenshots at desktop (1440x900) and phone (390x844) width into DIR.
Prints JSON: {"tabs": {"need": [...], "working": [...], "done": n}, "rows": {tid: {"tab", "line"}}}."""
import atexit
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
BROWSERS = [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", shutil.which("chromium") or shutil.which("google-chrome") or "",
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
    if not os.environ.get("BOARD_DATA"):
        os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-page-replay-")
        atexit.register(shutil.rmtree, os.environ["BOARD_DATA"], True)        # the folder goes when the script ends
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


SIZES = ((1440, 900), (390, 844))
# Chrome draws no headless window narrower than about 500 px: "--window-size=390,..." lays the page out 500 px wide and
# crops it, so a phone width is drawn in a frame of that width instead (13 Dec: a cropped 500 px layout looked like
# the orchestrator's card running past the edge of a phone)


def viewport(d: str, page: pathlib.Path, w: int, h: int) -> pathlib.Path:
    """A page that shows page in a frame of exactly w x h CSS pixels: the page's own viewport is that size."""
    frame = pathlib.Path(d) / f"frame-{w}.html"
    frame.write_text(f'<!doctype html><html><head><meta charset="utf-8"><title>-</title></head><body style="margin:0">'
                     f'<iframe src="{page.as_uri()}" style="width:{w}px;height:{h}px;border:0;display:block"></iframe>'
                     "</body></html>", encoding="utf-8")
    return frame


# in the page: where the open screen card's title, buttons and card sit, against the page's own width
FIT = """
setTimeout(()=>{ try{ const W=document.documentElement.clientWidth, box=e=>{ const r=e.getBoundingClientRect();
    return [Math.round(r.left), Math.round(r.right)]; };
  const card=document.querySelector(".scr.open")||document.querySelector(".scr");
  const out={W, card:card?box(card):null, title:null, buttons:[]};
  if(card){ const h=card.querySelector(".scr-h"); if(h) out.title=box(h);
    out.buttons=[...card.querySelectorAll("button")].filter(b=>b.offsetParent!==null).map(box); }
  parent.document.title="F"+JSON.stringify(out); }catch(e){ parent.document.title="E"+e; } },%d);
"""


def card_fit(state: dict, width: int, height: int = 844) -> dict:
    """The open screen card (the orchestrator's, on a fresh page) at this viewport width: {"W", "card", "title",
    "buttons"}, each a [left, right] in CSS pixels; {} when the browser here does not run headless."""
    if not BROWSER:
        raise SystemExit("no Chrome or Edge on this machine")
    with tempfile.TemporaryDirectory(prefix="board-page-fit-") as d:
        page = pathlib.Path(d) / "page.html"
        page.write_text(page_html(state).replace("</body>", "<script>" + FIT % 2500 + "</script></body>"), encoding="utf-8")
        frame = viewport(d, page, width, height)
        r = subprocess.run([BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", *NO_SANDBOX,
                            "--allow-file-access-from-files", f"--user-data-dir={pathlib.Path(d) / 'p'}",
                            "--virtual-time-budget=8000", f"--window-size={max(width, 600)},{height}", "--dump-dom",
                            frame.as_uri()], capture_output=True, text=True, encoding="utf-8", timeout=180)
    import html as _h
    import re
    m = re.search(r"<title>(.*?)</title>", r.stdout, re.S)
    title = _h.unescape(m.group(1)) if m else ""
    if os.name != "nt" and ("<html" not in r.stdout or not title.startswith("F")):
        return {}                                    # a test runner's browser that draws no frames headless
    if not title.startswith("F"):
        raise SystemExit("the page did not draw: " + (title or r.stdout[-400:] + r.stderr[-400:]))
    return json.loads(title[1:])


def run(state: dict, shots: str = "", filt: str = "need") -> dict:
    if not BROWSER:
        raise SystemExit("no Chrome or Edge on this machine")
    with tempfile.TemporaryDirectory(prefix="board-page-replay-") as d:
        page = pathlib.Path(d) / "page.html"
        page.write_text(page_html(state, filt), encoding="utf-8")
        base = [BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", *NO_SANDBOX, "--allow-file-access-from-files",
                f"--user-data-dir={pathlib.Path(d) / 'p'}", "--virtual-time-budget=6000"]
        r = subprocess.run([*base, "--window-size=1440,900", "--dump-dom", page.as_uri()],
                           capture_output=True, text=True, encoding="utf-8", timeout=180)
        if shots:
            out = pathlib.Path(shots).resolve()
            out.mkdir(parents=True, exist_ok=True)
            for w, h in SIZES:
                frame = viewport(d, page, w, h)
                subprocess.run([*base, f"--window-size={max(w, 600)},{h}", f"--screenshot={out / f'page-{w}x{h}.png'}",
                                frame.as_uri()], capture_output=True, timeout=180)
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
