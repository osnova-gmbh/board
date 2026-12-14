"""Every screen shows when its question was asked, visibly, in its header line next to the status.

13 Dec, the user, who had asked many times: "every screen in screen mode must show, visibly and without hovering, when its
question was asked, e.g. "asked 18:21" (24-hour; add the date if it's not today, "asked 12 Dec 22:40") next to the status
("goal reached"). T142's screen "Security fix merged; applies at next restart" gives no hint of when." The times of single
messages in the chat stay hover-only.
Run:  python -I tests\\test_screen_asked_time.py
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
from test_index_ui import NODE, PAGE, const, run


class TheFormat(unittest.TestCase):
    HELP = const("askedAt")

    def asked(self, ms_ago):
        return run(self.HELP + f"console.log(JSON.stringify(askedAt(new Date(Date.now()-{ms_ago}).toISOString())));")

    @unittest.skipUnless(NODE, "node is not installed")
    def test_today_is_the_time_only_24_hour(self):
        self.assertRegex(self.asked(60_000), r"^asked \d\d:\d\d$")
        self.assertNotRegex(self.asked(60_000), r"(?i)\b[ap]m\b")

    @unittest.skipUnless(NODE, "node is not installed")
    def test_another_day_has_its_date(self):
        self.assertRegex(self.asked(3 * 86_400_000), r"^asked \d{1,2} [A-Z][a-z]{2} \d\d:\d\d$")

    @unittest.skipUnless(NODE, "node is not installed")
    def test_another_year_has_its_year_too(self):
        self.assertRegex(self.asked(400 * 86_400_000), r"^asked \d{1,2} [A-Z][a-z]{2} \d{4} \d\d:\d\d$")

    @unittest.skipUnless(NODE, "node is not installed")
    def test_no_time_no_text(self):
        self.assertEqual(run(self.HELP + "console.log(JSON.stringify([askedAt(''),askedAt(undefined),askedAt('nonsense')]));"), ["", "", ""])


PROBE = """
setTimeout(()=>{ try{
  const cards=[...document.querySelectorAll("#scr-feed section[data-key]:not(.end)")].map(c=>({tid:c.dataset.tid, when:(c.querySelector(".scr-top .scr-when")||{}).textContent||"",
    shown:!!c.querySelector(".scr-top .scr-when")&&c.querySelector(".scr-top .scr-when").getBoundingClientRect().width>0, tag:(c.querySelector(".scr-top .scr-n")||{}).textContent||""}));
  document.title="W"+JSON.stringify(cards);
}catch(e){ document.title="E"+e+e.stack; } },4000);
"""


def deck():
    if not page_replay.BROWSER:
        return None
    now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
    today = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    threads = {"ORCH": {"id": "ORCH", "title": "orchestrator", "status": "need", "driver": "board", "updated": today, "run": "idle", "options": [], "needs": ""}}
    msgs = [{"id": "mo", "thread": "ORCH", "text": "q", "at": today, "answeredAt": today, "state": "answered", "answer": "orch", "title": "Orch", "summary": "s"}]
    for tid, when in (("T142", "2026-12-12T12:00:00Z"), ("T7", today)):
        threads[tid] = {"id": tid, "title": tid + " work", "status": "need", "driver": "board", "updated": when, "run": "idle", "complete": tid == "T142",
                        "options": [{"label": "go", "text": "go on"}], "needs": "pick"}
        msgs.append({"id": "m" + tid, "thread": tid, "text": "q", "at": when, "answeredAt": when, "state": "answered", "answer": "Answer " + tid,
                     "title": "Security fix merged; applies at next restart" if tid == "T142" else "Today's", "summary": "summary"})
    os.environ.setdefault("BOARD_DATA", tempfile.mkdtemp(prefix="board-asked-"))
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
    with tempfile.TemporaryDirectory(prefix="board-asked-run-") as d:
        f = pathlib.Path(d) / "page.html"
        f.write_text(html, encoding="utf-8")
        r = subprocess.run([page_replay.BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", *page_replay.NO_SANDBOX, "--allow-file-access-from-files",
                            f"--user-data-dir={pathlib.Path(d) / 'p'}", "--virtual-time-budget=15000", "--window-size=600,900", "--dump-dom", f.as_uri()],
                           capture_output=True, text=True, encoding="utf-8", timeout=180)
    m = re.search(r"<title>(.*?)</title>", r.stdout, re.S)
    title = _html.unescape(m.group(1)) if m else ""
    if os.name != "nt" and "<html" not in r.stdout:
        return None
    assert title.startswith("W"), title or r.stdout[-400:] + r.stderr[-400:]
    return json.loads(title[1:])


class OnTheRealScreens(unittest.TestCase):
    def test_every_screen_shows_when_it_was_asked_next_to_its_status(self):
        got = deck()
        if got is None:
            self.skipTest("the browser here does not run headless")
        by = {c["tid"]: c for c in got}
        self.assertEqual(set(by), {"ORCH", "T142", "T7"})
        for tid, c in by.items():
            self.assertTrue(c["shown"], f"{tid}: the time is visible in the header line: {c}")
            self.assertTrue(c["tag"], f"{tid}: next to its status")
        self.assertRegex(by["T142"]["when"], r"^asked 12 Dec( \d{4})? \d\d:\d\d$")
        self.assertRegex(by["T7"]["when"], r"^asked \d\d:\d\d$")
        self.assertRegex(by["ORCH"]["when"], r"^asked \d\d:\d\d$")


class TheMarkup(unittest.TestCase):
    def test_the_time_is_text_not_a_tooltip(self):
        self.assertIn('<span class="scr-when" title="when this question was asked">${esc(askedAt(s.at))}</span>', PAGE)


if __name__ == "__main__":
    unittest.main()
