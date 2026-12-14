"""After you send on a screen, the screen leaves and the next one that needs you shows; a waiting message says what really happens.

13 Dec, the user, with a screenshot (a cloud thread, screen 3 of 45): they typed "Tenant purge. What is that?" and sent it.
The screen grayed out with "no longer needs you" and "you · 06:53 pm ... waits for the current run", "accept as done" was
disabled, the sent text was still in the composer, and the screen stayed. In fact the message was queued at 17:53:08Z and went to
the cloud session at 17:53:25Z, and the thread had no current run.
Why: the board took 17 s to answer the send (it was slow), the page gave up waiting and put the words back (since fixed by the
outbox: a send repeated by its id is no second message), the card stayed grayed by design, and the waiting line said "the current
run" whatever the thread did.
Now: the composer empties and the screen leaves the deck the moment you send (it comes back when the answer arrives); with no other
screen that needs you it stays; a refusal opens it again. A message that waits says "waits for the current run" only while a run
goes; otherwise "sending to the cloud session..." (cloud thread) or "starting...".
Run:  python -I tests\\test_screen_after_send.py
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
from test_index_ui import NODE, PAGE, const, func, run


class WhatTheWaitingMessageSays(unittest.TestCase):
    HELP = const("scrMineSt")

    def says(self, thread, state="queued", extra=None):
        t = {"id": "T9", **thread}
        m = {"id": "m1", "thread": "T9", "state": state, **(extra or {})}
        return run(self.HELP + f"S.threads={json.dumps({'T9': t})}; console.log(JSON.stringify(scrMineSt({json.dumps(m)})));")

    @unittest.skipUnless(NODE, "node is not installed")
    def test_only_a_run_that_goes_is_waited_for(self):
        self.assertEqual(self.says({"run": "running"}), "waits for the current run")
        self.assertEqual(self.says({"run": "idle", "cloud": True}), "sending to the cloud session…")
        self.assertEqual(self.says({"run": "idle"}), "starting…")
        self.assertEqual(self.says({"run": "idle", "slotWait": {"msg": "m1", "text": "waits for a free place to run"}}), "waits for a free place to run")
        self.assertEqual(self.says({"run": "running"}, "running"), "running now")

    def test_the_chat_says_the_same(self):
        self.assertIn('t.run==="running" ? "waiting for the current run to finish" : t.cloud ? "sending to the cloud session', PAGE)


class WritingOnAScreen(unittest.TestCase):
    @unittest.skipUnless(NODE, "node is not installed")
    def test_it_goes_on_when_another_screen_needs_you_and_stays_when_none_does(self):
        js = (func("scrWritten") + "\nlet view='screens'; const calls=[]; const scrMark=(s,k,t,stay)=>calls.push([s.key,k,t,stay]); const scrNext=(l,i)=>l.slice(i+1).findIndex(x=>x.state==='open'&&!x.head)<0?-1:1;"
              "let scrList=[{key:'a',tid:'T1',kind:'ask',state:'open'},{key:'b',tid:'T2',kind:'ask',state:'open'}];"
              "scrWritten('T1','hello'); scrList=[{key:'a',tid:'T1',kind:'ask',state:'open'}]; scrWritten('T1','alone'); console.log(JSON.stringify(calls));")
        self.assertEqual(run(js), [["a", -1, "hello", False], ["a", -1, "alone", True]])

    def test_the_send_does_it_at_once_and_a_refusal_undoes_it(self):
        send = func("send")
        self.assertIn('if(view==="screens"&&fromBox) scrWritten(tid,text,card);', send)
        self.assertLess(send.index("scrWritten(tid,text,card)"), send.index("outSend(tid,text"), "before the board has answered")
        self.assertIn("scrUnwritten(tid,card)", send)
        self.assertIn("scrActive(tid)", send, "bound to the screen in view when it was sent")
        self.assertNotIn("scrLeave(tid,true)", send)


# the real page: four threads that need you; the second card's thread gets an answer typed into the composer and sent
PROBE = """
setTimeout(async()=>{ try{
  const calls=[]; const rf=window.fetch; window.fetch=(u,o)=>{ calls.push([String(u),o&&o.body||""]);
    if(/\\/api\\/send/.test(u)) return Promise.resolve(new Response(JSON.stringify({ok:true,queued:true}),{status:200,headers:{"Content-Type":"application/json"}})); return rf(u,o); };
  const sleep=ms=>new Promise(r=>setTimeout(r,ms));
  const look=()=>{ const f=document.getElementById('scr-feed'), i=Math.round(f.scrollLeft/f.clientWidth), c=f.children[i];
    return {i, n:f.children.length-1, pos:document.getElementById('scr-pos').textContent, tid:(c&&c.dataset.tid)||'', msg:document.getElementById('msg').value, ph:document.getElementById('msg').placeholder}; };
  const out={start:look()};
  document.querySelector('[data-scr-step="1"]').click(); await sleep(500); out.onCard=look();
  const ta=document.getElementById('msg'); ta.value='Tenant purge. What is that?'; ta.dispatchEvent(new Event('input',{bubbles:true}));
  document.getElementById('orb').click(); await sleep(1500); out.afterSend=look(); out.calls=calls.filter(c=>/api\\/send/.test(c[0])).map(c=>JSON.parse(c[1]).text);
  document.title='S'+JSON.stringify(out);
}catch(e){ document.title='E'+e+e.stack; } },4000);
"""


def at(m):
    return f"2026-12-13T17:{m:02d}:00Z"


def deck_after_send():
    if not page_replay.BROWSER:
        return None
    threads = {"ORCH": {"id": "ORCH", "title": "orchestrator", "status": "need", "driver": "board", "updated": at(30), "run": "idle", "options": [], "needs": ""}}
    msgs = [{"id": "mo", "thread": "ORCH", "text": "q", "at": at(9), "answeredAt": at(9), "state": "answered", "answer": "orch", "title": "Orch", "summary": "s"}]
    for i in (1, 2, 3, 4):
        threads[f"T{i}"] = {"id": f"T{i}", "title": f"T{i} work", "status": "need", "driver": "board", "updated": at(30), "run": "idle", "cloud": i == 4,
                            "options": [{"label": "go", "text": "go on"}], "needs": "pick"}
        msgs.append({"id": f"m{i}", "thread": f"T{i}", "text": "q", "at": at(10 + i), "answeredAt": at(10 + i), "state": "answered", "answer": f"Answer {i}",
                     "title": f"Title {i}", "summary": f"summary {i}"})
    os.environ.setdefault("BOARD_DATA", tempfile.mkdtemp(prefix="board-after-send-"))
    from board import payload
    st = {"threads": threads, "messages": msgs, "permissions": [], "alwaysAllowed": {}}
    root = HERE.parent
    html = (root / "static" / "index.html").read_text(encoding="utf-8")
    js = (root / "static" / "board.js").read_text(encoding="utf-8")
    html = html.replace('href="/static/board.css"', f'href="{(root / "static" / "board.css").as_uri()}"')
    data = json.dumps(payload.page_state(st)).replace("</", "<\\/")
    end = js.rstrip().rfind("})();")
    js = js[:end] + PROBE + js[end:]
    html = html.replace('<script src="/static/board.js"></script>', page_replay.STUB % data + "<script>try{localStorage.setItem('board.view','screens');}catch(e){}</script><script>"
                        + js.replace("</script>", "<\\/script>") + "</script>")
    with tempfile.TemporaryDirectory(prefix="board-after-send-run-") as d:
        f = pathlib.Path(d) / "page.html"
        f.write_text(html, encoding="utf-8")
        r = subprocess.run([page_replay.BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", "--force-prefers-reduced-motion", *page_replay.NO_SANDBOX,
                            "--allow-file-access-from-files", f"--user-data-dir={pathlib.Path(d) / 'p'}", "--virtual-time-budget=15000", "--window-size=600,900",
                            "--dump-dom", f.as_uri()], capture_output=True, text=True, encoding="utf-8", timeout=180)
    m = re.search(r"<title>(.*?)</title>", r.stdout, re.S)
    title = _html.unescape(m.group(1)) if m else ""
    if os.name != "nt" and "<html" not in r.stdout:
        return None
    assert title.startswith("S"), title or r.stdout[-400:] + r.stderr[-400:]
    return json.loads(title[1:])


class OnTheRealPage(unittest.TestCase):
    def test_the_composer_empties_and_the_next_screen_shows(self):
        got = deck_after_send()
        if got is None:
            self.skipTest("the browser here does not run headless")
        before, after = got["onCard"], got["afterSend"]
        self.assertEqual(before["tid"], "T4")
        self.assertEqual(got["calls"], ["Tenant purge. What is that?"], "sent once")
        self.assertEqual(after["msg"], "", "the composer is empty")
        self.assertEqual(after["tid"], "T3", "the next screen that needs you")
        self.assertEqual(after["n"], before["n"] - 1, "the sent one has left the deck")
        self.assertIn("write to T3", after["ph"], "and the composer writes to the screen in view")


if __name__ == "__main__":
    unittest.main()
