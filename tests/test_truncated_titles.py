"""Text that is cut off shows in full on hover, as the buttons do.

13 Dec, the user: in screen mode the thread's title in the header line ("T235  board: orchestrator decision ...") is cut off
with an ellipsis, and hovering it showed nothing. Now every cut-off text (screen headers, thread rows with their line clamps,
queued messages, the skill list, chat headings) gets its whole text as a tooltip when the pointer is over it; text that is not
cut gets none. The screen header and "full answer" line also carry it from the start (a touch screen has no hover).
The page's own cutTitle runs in Chrome or Edge with the page's stylesheet.
Run:  python -I tests\\test_truncated_titles.py
"""
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_index_ui import NODE, PAGE, ROOT, const, func
from test_open_questions import BROWSER, NO_SANDBOX

LONG = "board: orchestrator decision clears a review-limit park and then some more words after it"

PAGE_HTML = """<!doctype html><html><head><meta charset="utf-8"><link rel="stylesheet" href="%s"></head><body style="width:360px;margin:0">
<div class="scr-top" id="top"><button class="scr-id">T235</button><span class="scr-name" id="long">%s</span></div>
<div class="scr-top" style="width:300px"><button class="scr-id">T9</button><span class="scr-name" id="short">short name</span></div>
<div style="width:200px"><div class="clamp" id="clamp">%s</div><div class="clamp" id="clampshort">two words</div></div>
<div style="width:150px"><div class="scr-name" id="own" title="set by the page">%s</div></div>
<script>
%s
document.addEventListener("mouseover",cutTitle);
const over=id=>{ const el=document.getElementById(id); el.dispatchEvent(new MouseEvent("mouseover",{bubbles:true})); return el.getAttribute("title"); };
const out={long:over("long"), short:over("short"), clamp:over("clamp"), clampshort:over("clampshort"), own:over("own")};
const sh=document.getElementById("short"); sh.textContent="%s"; out.grown=over("short");   // a title that was ours goes when the text fits again, comes when it does not
sh.textContent="ok"; out.fits=over("short");
document.title=JSON.stringify(out);
</script></body></html>"""


@unittest.skipUnless(NODE and BROWSER, "needs node and Chrome or Edge")
class CutTextShowsInFullOnHover(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        helpers = const("CUT") + "\n" + func("cutTitle")
        with tempfile.TemporaryDirectory(prefix="board-cut-title-") as d:
            page = pathlib.Path(d) / "t.html"
            page.write_text(PAGE_HTML % ((ROOT / "static" / "board.css").as_uri(), LONG, " ".join(["a long line of text"] * 12), LONG, helpers, LONG), encoding="utf-8")
            r = subprocess.run([BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", *NO_SANDBOX, f"--user-data-dir={pathlib.Path(d) / 'p'}",
                                "--window-size=500,700", "--virtual-time-budget=5000", "--dump-dom", page.as_uri()],
                               capture_output=True, text=True, encoding="utf-8", timeout=90)
        if os.name != "nt" and "<html" not in r.stdout:
            raise unittest.SkipTest("the browser on this machine gave no page at all: it does not run headless here")
        m = re.search(r"<title>(.*?)</title>", r.stdout, re.S)
        assert m, r.stdout[-500:] + r.stderr[-500:]
        cls.got = json.loads(m.group(1).replace("&quot;", '"').replace("&amp;", "&"))

    def test_the_header_that_is_cut_shows_its_whole_title(self):
        self.assertEqual(self.got["long"], LONG)

    def test_a_clamped_text_shows_all_of_it(self):
        self.assertEqual(self.got["clamp"], " ".join(["a long line of text"] * 12))

    def test_text_that_fits_gets_no_tooltip(self):
        self.assertIsNone(self.got["short"])
        self.assertIsNone(self.got["clampshort"])

    def test_a_title_the_page_wrote_is_left_alone(self):
        self.assertEqual(self.got["own"], "set by the page")

    def test_the_tooltip_follows_the_text(self):
        self.assertEqual(self.got["grown"], LONG)
        self.assertIsNone(self.got["fits"])


class WhereTheTitlesAre(unittest.TestCase):
    def test_the_screen_header_and_the_full_answer_line_carry_their_text_from_the_start(self):
        self.assertIn('<span class="scr-name" title="${esc(s.orch?(s.nameText||"every thread"):s.name)}">', PAGE)
        self.assertIn('<summary title="full answer${s.fullHead?": "+esc(s.fullHead):""}">', PAGE)

    def test_every_truncating_rule_is_covered(self):
        css = (ROOT / "static" / "board.css").read_text(encoding="utf-8")
        cut = const("CUT")
        for rule in re.findall(r"([^{}]+)\{[^}]*(?:text-overflow:ellipsis|-webkit-line-clamp)[^}]*\}", css):
            for sel in rule.strip().split(","):
                tail = sel.strip().split(" ")[-1]
                self.assertTrue(any(c in cut for c in (tail, tail.split(">")[-1])), f"{sel.strip()} cuts text but is not in CUT")


if __name__ == "__main__":
    unittest.main()
