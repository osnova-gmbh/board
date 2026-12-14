"""The row of buttons under an answer: every button keeps its width and wraps to the next line as a whole.

5 Dec: on the orchestrator's row the "not now ✕" button showed as a column of single letters ("not / no / w / ×"). It
carried the class .qb, a 20px icon button, so its text had to wrap inside 20 pixels.
Run:  python -I tests\\test_answer_button_row.py
"""
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
CSS = (ROOT / "static" / "board.css").read_text(encoding="utf-8")
PAGE = (ROOT / "static" / "board.js").read_text(encoding="utf-8")
BROWSERS = [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", shutil.which("chromium") or shutil.which("google-chrome") or ""]
# off Windows the browser is a test runner's Chromium, which has no sandbox it could use for a local test page
NO_SANDBOX = [] if os.name == "nt" else ["--no-sandbox"]


def rule(selector: str) -> str:
    """The declarations of the stylesheet's rule for exactly this selector list."""
    m = re.search(r"(?m)^" + re.escape(selector) + r"\{([^}]*)\}", CSS)
    if not m:
        raise AssertionError(f"board.css has no rule for {selector}")
    return m.group(1)


class ButtonRowCss(unittest.TestCase):
    def test_the_dismiss_button_is_still_a_qb_in_the_row(self):
        # what the fix is for: the page still renders the dismiss button with the icon class inside .quick
        self.assertRegex(PAGE, r'notNow=[^\n]*<button class="qb" data-dismiss=')
        self.assertRegex(PAGE, r'<div class="quick[^"]*"[^>]*>\$\{qBtns\}\$\{notNow\}</div>')
        self.assertIn("width:20px", rule(".qb"))

    def test_the_dismiss_button_in_the_row_is_as_wide_as_its_text(self):
        r = rule(".quick .qb[data-dismiss]")
        self.assertIn("width:auto", r)
        self.assertIn("white-space:nowrap", r)

    def test_no_button_in_the_row_shrinks(self):
        r = rule(".quick>button,.quick>.button")
        self.assertIn("flex:0 0 auto", r)
        self.assertIn("max-width:100%", r)


@unittest.skipUnless(any(b and pathlib.Path(b).is_file() for b in BROWSERS), "no Chrome or Edge on this PC")
class ButtonRowInABrowser(unittest.TestCase):
    """The row as a browser lays it out, in a narrow pane: the dismiss button stays on one line."""

    def test_not_now_keeps_its_width(self):
        browser = next(b for b in BROWSERS if b and pathlib.Path(b).is_file())
        with tempfile.TemporaryDirectory(prefix="board-button-row-") as d:
            page = pathlib.Path(d) / "row.html"
            page.write_text(
                '<!doctype html><html><head><meta charset="utf-8"><link rel="stylesheet" href="'
                + (ROOT / "static" / "board.css").as_uri() + '"></head><body style="width:330px">'
                '<div class="quick flat"><button class="button primary">keep check-ins going</button>'
                '<button class="button">check the architecture</button>'
                '<button class="qb" data-dismiss="m1" id="x">not now ✕</button></div>'
                '<script>const r=document.getElementById("x").getBoundingClientRect();'
                'document.title="W"+Math.round(r.width)+"H"+Math.round(r.height);</script></body></html>',
                encoding="utf-8")
            out = subprocess.run([browser, "--headless=new", "--disable-gpu", *NO_SANDBOX,
                                  f"--user-data-dir={pathlib.Path(d) / 'profile'}", "--dump-dom", page.as_uri()],
                                 capture_output=True, text=True, timeout=60).stdout
        if os.name != "nt" and "<html" not in out:
            self.skipTest("the browser on this machine gave no page at all: it does not run headless here")
        m = re.search(r"<title>W(\d+)H(\d+)</title>", out)
        self.assertTrue(m, out[:300])
        width, height = int(m.group(1)), int(m.group(2))
        self.assertGreater(width, 40, "the button is as wide as its text")
        self.assertLess(height, 30, "one line of text, not a column of letters")


if __name__ == "__main__":
    unittest.main()
