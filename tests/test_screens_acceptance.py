"""Screen mode, accepted as a whole in one real browser run.

One scripted board (a screen per orchestrator question, a thread with a later queued message, a thread with a very long title) is
drawn by the page's own code in Chrome or Edge; the checks below are the user's acceptance of the screens built on 13-14 Dec:
  - every screen shows when its question was asked, in its header, and that time is the displayed answer's (not a later queued
    message's);
  - an answer typed on an older question of the orchestrator belongs to that screen: it is that screen that leaves, the newest
    stays; and when the board refuses the answer, that same screen comes back;
  - the composer empties and the next screen that needs you shows;
  - a header that is cut off shows its whole text on hover;
  - a strip that was knocked off its place by a few pixels is put back.
Run:  python -I tests\\test_screens_acceptance.py
"""
import html as _html
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import page_replay

LONG = "a very long title that goes on and on and on and on and on and on and on and on and on and on and on and on and on and on"

PROBE = """
setTimeout(async()=>{ try{
  const sends=[]; const rf=window.fetch;
  window.fetch=(u,o)=>{ if(/\\/api\\/send/.test(u)){ sends.push(JSON.parse(o.body).text);
      return Promise.resolve(new Response(JSON.stringify(%s),{status:%s,headers:{"Content-Type":"application/json"}})); } return rf(u,o); };
  const sleep=ms=>new Promise(r=>setTimeout(r,ms));
  const feed=document.getElementById('scr-feed');
  const cards=()=>[...feed.querySelectorAll('section[data-key]:not(.end)')];
  const info=c=>({slot:c.dataset.tid, key:c.dataset.key, cls:c.className, title:(c.querySelector('.scr-h')||{}).textContent||'', when:(c.querySelector('.scr-when')||{}).textContent||'', tip:(c.querySelector('.scr-top')||{}).title||'', whenShown:!!c.querySelector('.scr-when')&&c.querySelector('.scr-when').getBoundingClientRect().width>0, name:c.querySelector('.scr-name')});
  const out={cards:cards().map(c=>{ const i=info(c); i.nameTitleBefore=i.name&&i.name.getAttribute('title'); delete i.name; return i; })};
  // a header that is cut off: hover it
  const longCard=cards().find(c=>(c.querySelector('.scr-name')||{}).textContent==='%s');
  if(longCard){ const n=longCard.querySelector('.scr-name'); n.removeAttribute('title'); n.dispatchEvent(new MouseEvent('mouseover',{bubbles:true})); out.hoverTitle=n.getAttribute('title'); out.cut=n.scrollWidth>n.clientWidth; }
  // the strip knocked off its place
  feed.style.scrollSnapType='none'; const older=cards().find(c=>c.dataset.tid==='ORCH#a1'); feed.scrollTo({left:older.offsetLeft,behavior:'auto'}); await sleep(300);
  feed.scrollLeft+=5; await sleep(1500); out.shift=Math.round((older.getBoundingClientRect().left-feed.getBoundingClientRect().left)*10)/10; feed.style.scrollSnapType='';
  // an answer typed on the OLDER question of the orchestrator
  feed.scrollTo({left:older.offsetLeft,behavior:'auto'}); await sleep(700);
  const ta=document.getElementById('msg'); ta.value='which one is it?'; ta.dispatchEvent(new Event('input',{bubbles:true}));
  document.getElementById('orb').click(); await sleep(2500);
  out.sends=sends; out.composer=ta.value; out.after=cards().map(info).map(i=>({slot:i.slot,cls:i.cls})); delete out.after.name;
  const at=Math.round(feed.scrollLeft/feed.clientWidth); out.inView=(cards()[at]||{dataset:{}}).dataset.tid;
  document.title='A'+JSON.stringify(out);
}catch(e){ document.title='E'+e+e.stack; } },4000);
"""


def at(m):
    return f"2026-12-13T{9 + m // 60:02d}:{m % 60:02d}:00Z"


def build(answer_status=200, answer_body='{"ok":true,"queued":true}'):
    threads = {"ORCH": {"id": "ORCH", "title": "orchestrator", "status": "need", "driver": "board", "updated": at(30), "run": "idle", "needs": "pick",
                        "options": [{"label": "Go on", "text": "Go on with it."}]},
               "T1": {"id": "T1", "title": LONG, "status": "need", "driver": "board", "updated": at(31), "run": "idle", "needs": "pick", "options": [{"label": "go", "text": "go on"}]},
               "T2": {"id": "T2", "title": "queued later", "status": "need", "driver": "board", "updated": at(32), "run": "idle", "needs": "pick", "options": [{"label": "go", "text": "go on"}]}}
    msgs = [
        {"id": "a1", "thread": "ORCH", "text": "q", "at": at(5), "answeredAt": at(6), "state": "answered", "answer": "Old", "title": "The older question", "summary": "s1",
         "options": [{"label": "Keep it", "text": "Keep the limit."}, {"label": "Drop it", "text": "Drop the limit."}]},
        {"id": "a2", "thread": "ORCH", "text": "q", "at": at(20), "answeredAt": at(21), "state": "answered", "answer": "New", "title": "The newest question", "summary": "s2",
         "options": [{"label": "Go on", "text": "Go on with it."}]},
        {"id": "m1", "thread": "T1", "text": "q", "at": at(10), "answeredAt": at(11), "state": "answered", "answer": "A1", "title": "Thread one", "summary": "one"},
        # answered at 10:20; a message of the user came in later (10:40) and still waits: the question was asked at 10:20
        {"id": "m2", "thread": "T2", "text": "q", "at": at(12), "answeredAt": at(13), "state": "answered", "answer": "A2", "title": "Thread two", "summary": "two"},
        {"id": "m3", "thread": "T2", "text": "a later message", "at": at(40), "state": "queued"},
    ]
    os.environ.setdefault("BOARD_DATA", tempfile.mkdtemp(prefix="board-acceptance-"))
    from board import payload
    st = {"threads": threads, "messages": msgs, "permissions": [], "alwaysAllowed": {}}
    root = HERE.parent
    html = (root / "static" / "index.html").read_text(encoding="utf-8")
    js = (root / "static" / "board.js").read_text(encoding="utf-8")
    html = html.replace('href="/static/board.css"', f'href="{(root / "static" / "board.css").as_uri()}"')
    data = json.dumps(payload.page_state(st)).replace("</", "<\\/")
    end = js.rstrip().rfind("})();")
    js = js[:end] + PROBE % (answer_body, answer_status, LONG) + js[end:]
    return html.replace('<script src="/static/board.js"></script>', page_replay.STUB % data + "<script>try{localStorage.setItem('board.view','screens');}catch(e){}</script><script>"
                        + js.replace("</script>", "<\\/script>") + "</script>")


def run_page(**kw):
    if not page_replay.BROWSER:
        return None
    with tempfile.TemporaryDirectory(prefix="board-acceptance-run-") as d:
        f = pathlib.Path(d) / "page.html"
        f.write_text(build(**kw), encoding="utf-8")
        r = subprocess.run([page_replay.BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", "--force-prefers-reduced-motion", *page_replay.NO_SANDBOX,
                            "--allow-file-access-from-files", f"--user-data-dir={pathlib.Path(d) / 'p'}", "--virtual-time-budget=30000", "--window-size=600,900",
                            "--dump-dom", f.as_uri()], capture_output=True, text=True, encoding="utf-8", timeout=240)
    m = re.search(r"<title>(.*?)</title>", r.stdout, re.S)
    title = _html.unescape(m.group(1)) if m else ""
    if os.name != "nt" and "<html" not in r.stdout:
        return None
    assert title.startswith("A"), title or r.stdout[-400:] + r.stderr[-400:]
    return json.loads(title[1:])


def expected(minute):
    """What the page writes for a question asked at at(minute), in this machine's time zone."""
    import datetime
    d = datetime.datetime.strptime(at(minute), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.UTC).astimezone()
    now = datetime.datetime.now().astimezone()
    day = "" if d.date() == now.date() else f"{d.day} {d:%b} " + (f"{d.year} " if d.year != now.year else "")
    return f"asked {day}{d:%H:%M}"


class ScreensAcceptance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ok = run_page()
        cls.refused = run_page(answer_status=400, answer_body='{"error":"the board said no"}')
        if cls.ok is None:
            raise unittest.SkipTest("the browser here does not run headless")

    def by_slot(self, cards):
        return {c["slot"]: c for c in cards}

    def test_every_screen_shows_when_its_question_was_asked(self):
        cards = self.ok["cards"]
        self.assertTrue(cards)
        for c in cards:
            self.assertTrue(c["whenShown"], f"{c['slot']}: the time is visible without hovering: {c}")
            self.assertRegex(c["when"], r"^asked (\d{1,2} [A-Z][a-z]{2} (\d{4} )?)?\d\d:\d\d$", c["slot"])
            self.assertEqual(c["tip"], c["when"], f"{c['slot']}: and the header's tooltip says it too")

    def test_the_time_is_the_displayed_answers_not_a_later_messages(self):
        # the thread's answer came at minute 13; the user's later message waits since minute 40: "asked" is the answer's time
        c = self.by_slot(self.ok["cards"])
        self.assertEqual(c["T2"]["when"], expected(13), "not the later queued message's time")
        self.assertEqual(c["ORCH#a1"]["when"], expected(6))

    def test_an_answer_belongs_to_the_screen_it_was_typed_on(self):
        out = self.ok
        self.assertEqual(out["sends"], ["which one is it?"])
        self.assertEqual(out["composer"], "", "the composer is empty")
        after = self.by_slot(out["after"])
        self.assertNotIn("ORCH#a1", after, "the older question's screen is the one that left the deck")
        self.assertIn("open", after["ORCH"]["cls"], "the newest question stays open, with its buttons")
        self.assertNotIn("answered", after["ORCH"]["cls"])
        self.assertIn(self.ok["inView"], after, "and a screen that needs you shows")
        self.assertNotEqual(self.ok["inView"], "ORCH#a1")

    def test_a_refused_answer_opens_the_same_screen_again(self):
        after = self.by_slot(self.refused["after"])
        self.assertIn("open", after["ORCH#a1"]["cls"], "the screen the answer was typed on comes back")
        self.assertIn("open", after["ORCH"]["cls"])
        self.assertNotIn("answered", after["ORCH"]["cls"])

    def test_a_cut_header_shows_its_whole_title_on_hover(self):
        self.assertTrue(self.ok.get("cut"), "the header is cut off")
        self.assertEqual(self.ok["hoverTitle"], LONG)

    def test_a_screen_knocked_off_its_place_is_put_back(self):
        self.assertLessEqual(abs(self.ok["shift"]), 0.5, self.ok["shift"])


if __name__ == "__main__":
    unittest.main()
