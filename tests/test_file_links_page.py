"""File links on the page: paths in an answer become links only when the board says the file is the thread's, and a
tap opens the board's reader, readable at phone width (390 px): markdown drawn (headings, lists, tables, code), other
text as numbered lines with the named line in view, and back returns to the same card. In the screens (cards) and in
the chat. The page is drawn with no board behind it (tests/page_replay.py); its two file requests are answered here.
Run:  python -I tests\\test_file_links_page.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-file-links-page-")
HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
import page_replay


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


MD = ("# Remote boards\n\nHow one place drives the boards on the laptop, VPS and Azure.\n\n## Parts\n\n- the laptop\n"
      "- the VPS\n  - nested item\n1. first\n2. second\n\n| where | how |\n|---|---|\n| Azure | a very long cell "
      + "word " * 40 + "|\n\n```\nsome_code_with_a_very_long_line_" + "x" * 200 + "\n```\n\n> a quote\n")
FILES = {"docs/design/remote-boards.md": {"rel": "docs/design/remote-boards.md", "line": 0, "where": "the thread's folder"},
         "board/drivers.py:3": {"rel": "board/drivers.py", "line": 3, "where": "o/r on main"}}
READS = {"docs/design/remote-boards.md": {"rel": "docs/design/remote-boards.md", "name": "remote-boards.md",
                                          "where": "the thread's folder", "kind": "markdown", "text": MD, "line": 0},
         "board/drivers.py:3": {"rel": "board/drivers.py", "name": "drivers.py", "where": "o/r on main", "kind": "text",
                                "text": "".join(f"line {i} " + "y" * 150 + "\n" for i in range(1, 200)), "line": 3}}
ANSWER = ("The design is in `docs/design/remote-boards.md` and the code in board/drivers.py:3. Not a file: "
          "`missing/nope.md`, nor docs/secret/.env.\n\nDONE: wrote the design\nLEFT: nothing\nNEEDS YOU: read it\n"
          "GOAL REACHED: no\nCHECKPOINT: none\nOPTION: Looks good | Looks good.")

FETCH = """window.fetch=(u,o)=>{ u=String(u); let body={}, st=200;
  const F=%s, R=%s;
  if(u.startsWith("/api/files/check")){ const q=JSON.parse(o.body); window.__CHECKED__=(window.__CHECKED__||[]).concat([q]);
    body={found:Object.fromEntries(q.paths.filter(p=>F[p]).map(p=>[p,F[p]]))}; }
  else if(u.startsWith("/api/file?")){ const p=new URLSearchParams(u.split("?")[1]); window.__READ__=p.get("thread")+"|"+p.get("path");
    body=R[p.get("path")]||{error:"no"}; st=R[p.get("path")]?200:404; }
  return Promise.resolve(new Response(JSON.stringify(body),{status:st,headers:{"Content-Type":"application/json"}})); };"""

# in the page: the links on the card, then the reader opened from the markdown link, then from the code line, then back
PROBE = """
const wait=(f,n=60)=>new Promise((ok,no)=>{ const go=k=>{ const v=f(); if(v) return ok(v); if(k<=0) return no(new Error("timeout")); setTimeout(()=>go(k-1),100); }; go(n); });
const W=()=>document.documentElement.clientWidth;
const box=e=>{ const r=e.getBoundingClientRect(); return [Math.round(r.left),Math.round(r.right)]; };
(async()=>{ const out={W:W()}; try{
  if(%s){ const b=document.querySelector('#panel-view'); }
  const scope=()=>document.querySelector(%s);
  await wait(()=>scope()&&scope().querySelectorAll('.flink').length>=2);
  const sc=scope();
  out.links=[...sc.querySelectorAll('.flink')].map(e=>e.dataset.fpath);
  out.marked=[...sc.querySelectorAll('[data-fpath]')].map(e=>e.dataset.fpath+"="+(e.dataset.fok||""));
  out.checkedThread=(window.__CHECKED__||[]).map(q=>q.thread);
  const mdl=[...sc.querySelectorAll('.flink')].find(e=>e.dataset.fpath==="docs/design/remote-boards.md");
  const beforeScroll=(document.getElementById('scr-feed')||{}).scrollLeft||0;
  mdl.click();
  const dlg=await wait(()=>{ const d=document.getElementById('fv'); return d&&d.open&&d.querySelector('.fv-md')?d:null; });
  out.read=window.__READ__;
  const md=dlg.querySelector('.fv-md');
  out.md={h:[...md.querySelectorAll('h2,h3')].map(e=>e.textContent), li:md.querySelectorAll('li').length,
          nested:md.querySelectorAll('ul ul').length, ol:md.querySelectorAll('ol').length, table:md.querySelectorAll('table td').length,
          pre:md.querySelectorAll('pre').length, quote:md.querySelectorAll('blockquote').length};
  const body=dlg.querySelector('.fv-body');
  out.dialog=box(dlg); out.back=box(document.getElementById('fv-x'));
  out.bodyOverflow=body.scrollWidth-body.clientWidth;
  out.tableWrapOverflowsPage=box(md.querySelector('.md-tw'))[1]>W();
  document.getElementById('fv-x').click();
  await wait(()=>!document.getElementById('fv').open);
  out.closed=true;
  out.sameCard=((document.getElementById('scr-feed')||{}).scrollLeft||0)===beforeScroll&&!!scope();
  const code=[...scope().querySelectorAll('.flink')].find(e=>e.dataset.fpath==="board/drivers.py:3");
  code.click();
  await wait(()=>{ const d=document.getElementById('fv'); return d&&d.open&&d.querySelector('.fv-hit'); });
  const hit=document.querySelector('#fv .fv-hit');
  out.hitLine=hit.dataset.n; out.textOverflow=document.querySelector('#fv .fv-body').scrollWidth-document.querySelector('#fv .fv-body').clientWidth;
  const hb=hit.getBoundingClientRect(), bb=document.querySelector('#fv .fv-body').getBoundingClientRect();
  out.hitInView=hb.top>=bb.top-1&&hb.bottom<=bb.bottom+1;
  document.getElementById('fv-x').click();
  await wait(()=>!document.getElementById('fv').open);
}catch(e){ out.err=String(e&&e.stack||e); }
parent.document.title="F"+JSON.stringify(out); })();
"""


def state():
    folder = os.environ["BOARD_DATA"]
    return {"threads": {"ORCH": {"id": "ORCH", "title": "orchestrator", "status": "need", "run": "idle",
                                 "updated": stamp(600), "needs": "", "options": [], "cwd": folder},
                        "T436": {"id": "T436", "title": "remote boards design", "status": "need", "run": "idle",
                                 "updated": stamp(60), "needs": "read it",
                                 "options": [{"label": "Looks good", "text": "Looks good.", "rec": True}], "cwd": folder}},
            "messages": [{"id": "m1", "thread": "T436", "text": "write the design", "state": "answered",
                          "at": stamp(300), "answeredAt": stamp(60), "answer": ANSWER,
                          "summary": "Task: design how one place drives the boards.\nIt is in docs/design/remote-boards.md.",
                          "title": "Design for running every board from one place",
                          "subtitle": "Read `docs/design/remote-boards.md`: how one place drives the boards."}],
            "permissions": []}


def run(width, chat):
    html = page_replay.page_html(state())
    html = html.replace(html[html.index("window.fetch="):html.index("navigator.sendBeacon")],
                        FETCH % (json.dumps(FILES), json.dumps(READS)) + "\n")
    if chat:
        html = html.replace("<script>\nwindow.__STATE__", "<script>try{localStorage.setItem('board.view','chat')}catch(e){}"
                            "location.hash='#T436';\nwindow.__STATE__", 1)
    scope = "'#conv'" if chat else "'#scr-feed section[data-tid=\"T436\"]'"
    probe = "<script>setTimeout(()=>{" + PROBE % ("false", scope) + "},2500);</script></body>"
    with tempfile.TemporaryDirectory(prefix="board-file-links-page-") as d:
        page = pathlib.Path(d) / "page.html"
        page.write_text(html.replace("</body>", probe), encoding="utf-8")
        frame = page_replay.viewport(d, page, width, 844)
        r = subprocess.run([page_replay.BROWSER, "--headless=new", "--disable-gpu", "--no-first-run",
                            *page_replay.NO_SANDBOX, "--allow-file-access-from-files",
                            f"--user-data-dir={pathlib.Path(d) / 'p'}", "--virtual-time-budget=20000",
                            f"--window-size={max(width, 600)},844", "--dump-dom", frame.as_uri()],
                           capture_output=True, text=True, encoding="utf-8", timeout=180)
    import html as _h
    import re
    m = re.search(r"<title>(.*?)</title>", r.stdout, re.S)
    title = _h.unescape(m.group(1)) if m else ""
    if not title.startswith("F"):
        return {"nopage": (title or r.stdout[-300:] + r.stderr[-300:])}
    return json.loads(title[1:])


@unittest.skipUnless(page_replay.BROWSER, "no Chrome or Edge on this machine")
class FileLinksPage(unittest.TestCase):
    def check(self, width, chat=False):
        got = run(width, chat)
        if "nopage" in got and os.name != "nt":
            self.skipTest("the browser on this machine gave no page: " + got["nopage"][:200])
        self.assertNotIn("err", got, got)
        self.assertIn("docs/design/remote-boards.md", got["links"])
        self.assertIn("board/drivers.py:3", got["links"])
        for p in got["links"]:
            self.assertIn(p, ("docs/design/remote-boards.md", "board/drivers.py:3"), "only files the board knows: " + p)
        self.assertIn("missing/nope.md=0", got["marked"], "a path that is no file stays text")
        self.assertEqual(set(got["checkedThread"]), {"T436"}, "asked about the card's own thread")
        self.assertEqual(got["read"], "T436|docs/design/remote-boards.md")
        md = got["md"]
        self.assertEqual(md["h"], ["Remote boards", "Parts"])
        self.assertGreaterEqual(md["li"], 5)
        self.assertEqual((md["nested"], md["ol"], md["pre"], md["quote"]), (1, 1, 1, 1))
        self.assertEqual(md["table"], 2)
        left, right = got["dialog"]
        self.assertGreaterEqual(left, 0, got)
        self.assertLessEqual(right, got["W"], got)
        self.assertLessEqual(got["back"][1], got["W"], got)
        self.assertLessEqual(got["bodyOverflow"], 1, "no sideways scrolling of the page in the reader")
        self.assertLessEqual(got["textOverflow"], 1, "long code lines wrap")
        self.assertTrue(got["closed"] and got["sameCard"], got)
        self.assertEqual(got["hitLine"], "3")
        self.assertTrue(got["hitInView"], got)

    def test_cards_at_phone_width(self):
        self.check(390)

    def test_cards_at_desktop_width(self):
        self.check(1440)

    def test_chat_at_phone_width(self):
        self.check(390, chat=True)


if __name__ == "__main__":
    unittest.main()
