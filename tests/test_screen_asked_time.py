"""Every screen shows when its question was asked, visibly, in its header line next to the status; the header's tooltip says it too.

13 Dec, asked many times by the user: "asked 18:21" (24-hour; with the date when it is not today, "asked 12 Dec 22:40"). A 14 Dec change had
made it hover-only; the decision of 14 Dec (nvbrxbzv) restores the visible line and keeps the tooltip. Nowhere else on a screen does a
time of day show (the orchestrator's "earlier" tag has none).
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
  const cards=[...document.querySelectorAll("#scr-feed section[data-key]:not(.end)")].map(c=>({tid:c.dataset.tid, when:(c.querySelector(".scr-top")||{}).title||"",
    visible:c.innerText.match(/\\b\\d{1,2}:\\d\\d\\b/g)||[], shown:(c.querySelector(".scr-when")||{}).textContent||"", tag:(c.querySelector(".scr-top .scr-n")||{}).textContent||""}));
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
    for tid, when in (("T5", "2026-12-12T12:00:00Z"), ("T7", today)):
        threads[tid] = {"id": tid, "title": tid + " work", "status": "need", "driver": "board", "updated": when, "run": "idle", "complete": tid == "T5",
                        "options": [{"label": "go", "text": "go on"}], "needs": "pick"}
        msgs.append({"id": "m" + tid, "thread": tid, "text": "q", "at": when, "answeredAt": when, "state": "answered", "answer": "Answer " + tid,
                     "title": "Security fix merged; applies at next restart" if tid == "T5" else "Today's", "summary": "summary"})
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
    def test_every_screen_shows_its_time_and_has_it_on_hover(self):
        got = deck()
        if got is None:
            self.skipTest("the browser here does not run headless")
        by = {c["tid"]: c for c in got}
        self.assertEqual(set(by), {"ORCH", "T5", "T7"})
        for tid, c in by.items():
            self.assertEqual(c["shown"], c["when"], f"{tid}: the time is visible in the header and the tooltip says the same: {c}")
            self.assertEqual(len(c["visible"]), 1, f"{tid}: that is the only time of day on the screen: {c}")
            self.assertNotRegex(c["tag"], r"\d\d:\d\d", tid)
        self.assertRegex(by["T5"]["when"], r"^asked 12 Dec( \d{4})? \d\d:\d\d$")
        self.assertRegex(by["T7"]["when"], r"^asked \d\d:\d\d$")
        self.assertRegex(by["ORCH"]["when"], r"^asked \d\d:\d\d$")


class TheMarkup(unittest.TestCase):
    def test_the_time_is_text_and_a_tooltip(self):
        self.assertIn('<span class="scr-when" title="when this question was asked">${esc(askedAt(s.at))}</span>', PAGE)
        self.assertIn('<div class="scr-top"${askedAt(s.at)?` title="${esc(askedAt(s.at))}"`:""}>', PAGE)
        self.assertNotIn('tag:"earlier \\u00b7 "+hm(at)', PAGE)
        self.assertIn('tag:"earlier"', PAGE)


if __name__ == "__main__":
    unittest.main()
