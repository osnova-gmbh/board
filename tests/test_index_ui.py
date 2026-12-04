"""Board page logic: tabs while a thread works, the short "why", bare links, and no "none" buttons.

The helpers are taken from static/board.js as they are and run in node, so the tests follow the page's real code.
Before the split lands (index.html still inlines its <style> and <script>) the same checks read the inline blocks.
BOARD_PAGE=index.next.html points the markup checks at another page file.
"""
import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / os.environ.get("BOARD_PAGE", "index.html")).read_text(encoding="utf-8")
LINKS_STATIC = '<script src="/static/board.js"></script>' in HTML


def _part(static_name, inline_re):
    f = ROOT / "static" / static_name
    if LINKS_STATIC or f.is_file():
        return f.read_text(encoding="utf-8")
    m = re.search(inline_re, HTML, re.S)
    return m.group(1) if m else ""


PAGE = _part("board.js", r"<script>\n(.*?)</script>")    # the page's code
CSS = _part("board.css", r"<style>\n(.*?)</style>")
NODE = shutil.which("node")


def const(name):
    """The one-line `const name=...` from the page (helpers continue on the next indented lines until a blank or `const`)."""
    m = re.search(r"^  const " + re.escape(name) + r"=.*?(?=^  (?:const|function|//)|^\s*$)", PAGE, re.S | re.M)
    if not m:
        raise AssertionError(f"board.js has no const {name}")
    return m.group(0)


def func(name):
    m = re.search(r"^  function " + re.escape(name) + r"\(.*?(?=^  (?:const|function|//))", PAGE, re.S | re.M)
    if not m:
        raise AssertionError(f"board.js has no function {name}")
    return m.group(0)


PRELUDE = "\n".join([
    "const location={origin:'http://127.0.0.1:8765'};",
    "let S={threads:{},messages:[],permissions:[]};",
    "const isOrch=t=>!!t&&t.id==='ORCH';",
    const("snoozed"), const("esc"), const("trimTail"), const("linkBare"), const("md"),
    const("inl"), const("junkOpt"), const("sumWait"), const("summarizing"), const("busy"), const("tabOf"),
    const("openWhy"), const("decKey"), const("shortWhy"), func("decLine"),
])


def run(body):
    """Run `body` after the page's helpers; it must end by printing JSON."""
    r = subprocess.run([NODE, "-e", PRELUDE + "\n" + body], capture_output=True, text=True, encoding="utf-8", timeout=30)
    if r.returncode:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout)


@unittest.skipUnless(NODE, "node is not installed")
class WorkingTab(unittest.TestCase):
    def tab(self, thread, messages=()):
        return run(f"S.messages={json.dumps(list(messages))}; console.log(JSON.stringify(tabOf({json.dumps(thread)})));")

    def test_running_or_deciding_is_working_whatever_the_status(self):
        self.assertEqual(self.tab({"id": "T14", "status": "need", "run": "running"}), "working")
        self.assertEqual(self.tab({"id": "T14", "status": "need", "deciding": True}), "working")
        self.assertEqual(self.tab({"id": "T14", "status": "done", "run": "running"}), "working")

    def test_answer_without_summary_is_working(self):
        msgs = [{"thread": "T14", "state": "answered", "answer": "long raw report"}]
        self.assertEqual(self.tab({"id": "T14", "status": "need"}, msgs), "working")

    def test_summary_done_or_failed_moves_to_needs_you(self):
        done = [{"thread": "T14", "state": "answered", "answer": "x", "summary": "short"}]
        failed = [{"thread": "T14", "state": "answered", "answer": "x", "summaryError": "TimeoutExpired"}]
        self.assertEqual(self.tab({"id": "T14", "status": "need"}, done), "need")
        self.assertEqual(self.tab({"id": "T14", "status": "need"}, failed), "need")

    def test_stopped_or_failed_run_is_not_summarizing(self):
        for st in ("stopped", "failed"):
            msgs = [{"thread": "T14", "state": st, "answer": "x"}]
            self.assertEqual(self.tab({"id": "T14", "status": "need"}, msgs), "need")

    def test_only_the_latest_answer_counts(self):
        msgs = [{"thread": "T14", "state": "answered", "answer": "old"},
                {"thread": "T9", "state": "answered", "answer": "other thread"},
                {"thread": "T14", "state": "answered", "answer": "new", "summary": "s"}]
        self.assertEqual(self.tab({"id": "T14", "status": "need"}, msgs), "need")

    def test_old_answer_without_summary_stops_waiting(self):
        tab = ("S.messages=[{thread:'T14',state:'answered',answer:'x',answeredAt:new Date(Date.now()-%d).toISOString()}];"
               "console.log(JSON.stringify(tabOf({id:'T14',status:'need'})));")
        self.assertEqual(run(tab % (5 * 60000)), "need")       # summary timed out long ago: needs you
        self.assertEqual(run(tab % 60000), "working")          # still within the summary's time

    def test_summarizing_label_follows_the_same_wait(self):
        # while summarizing: only the label, no raw answer, no question and no buttons (the user, 4 Dec)
        self.assertIn(': sumWait(m)', PAGE)
        self.assertIn('<span class="who">agent · summarizing…</span></div>`', PAGE)
        self.assertIn("const qHtml=qBtns&&!t.deciding&&!summarizing(t) ? ", PAGE)
        self.assertIn('summarizing(t) ? `<span class="number">summarizing…</span>`', PAGE)

    def test_counts_and_pill_use_the_same_rule(self):
        self.assertIn("const k=tabOf(t)", PAGE)
        self.assertIn('busy(t)&&!isOrch(t)?`<span class="pill working">working</span>`', PAGE)


@unittest.skipUnless(NODE, "node is not installed")
class RawAnswerButtons(unittest.TestCase):
    def test_buttons_under_an_unsummarized_answer_are_not_sticky(self):
        self.assertRegex(CSS, r"\.quick\.flat\{position:static")
        self.assertIn("ansRaw?qHtml.replace('class=\"quick\"','class=\"quick flat\"')", PAGE)


@unittest.skipUnless(NODE, "node is not installed")
class ShortWhy(unittest.TestCase):
    LONG = ("the thread's goal (0.1.5 wheel, four operations, local fixture, 190 tests) is met. the last answer was "
            "read-only. nothing is left to do here and the owner only needs to confirm. "
            "· the board kept this for you: a release question.")

    def line(self, setup):
        return run("const t={id:'T15',lastDecision:{kind:'complete',words:'done',short:'goal met',reason:"
                   + json.dumps(self.LONG) + ",at:'2026-12-04T10:00:00Z'}};" + setup
                   + "console.log(JSON.stringify(decLine(t)));")

    def test_closed_by_default(self):
        self.assertNotIn("row-dec-why", self.line(""))

    def test_open_shows_at_most_about_120_chars_and_more(self):
        html = self.line("openWhy.set('T15',decKey(t.lastDecision));")
        why = re.search(r'<div class="row-dec-why">(.*?) <button', html).group(1)
        self.assertLessEqual(len(why), 121)
        self.assertTrue(why.endswith("…"))
        self.assertIn('data-why-more="T15"', html)
        self.assertIn(">more<", html)

    def test_more_shows_all(self):
        html = self.line("openWhy.set('T15',decKey(t.lastDecision)); moreWhy.add('T15');")
        self.assertIn("release question", html)
        self.assertIn(">less<", html)

    def test_short_reason_has_no_more(self):
        html = run("const t={id:'T1',lastDecision:{kind:'continue',reason:'next step is clear.',at:'a'}};"
                   "openWhy.set('T1',decKey(t.lastDecision)); console.log(JSON.stringify(decLine(t)));")
        self.assertIn("next step is clear.", html)
        self.assertNotIn("data-why-more", html)

    def test_closes_when_the_decision_changes(self):
        html = self.line("openWhy.set('T15',decKey(t.lastDecision)); t.lastDecision={...t.lastDecision,at:'later'};")
        self.assertNotIn("row-dec-why", html)
        # and it stays closed: the same decision again doesn't reopen it
        again = self.line("openWhy.set('T15','old'); decLine(t);")
        self.assertNotIn("row-dec-why", again)


@unittest.skipUnless(NODE, "node is not installed")
class BareLinks(unittest.TestCase):
    def md(self, s):
        return run(f"console.log(JSON.stringify(md({json.dumps(s)})));")

    def test_bare_url_in_parentheses(self):
        html = self.md("PR #208 (https://github.com/example-org/app/pull/208) is still open.")
        self.assertIn('<a href="https://github.com/example-org/app/pull/208" target="_blank" '
                      'rel="noopener noreferrer">https://github.com/example-org/app/pull/208</a>) is', html)

    def test_trailing_dot_and_comma_stay_outside(self):
        html = self.md("see https://example.com/a. and https://example.com/b, too")
        self.assertIn('href="https://example.com/a"', html)
        self.assertIn('href="https://example.com/b"', html)
        self.assertIn("</a>. and", html)
        self.assertIn("</a>, too", html)

    def test_balanced_parentheses_stay_inside(self):
        html = self.md("https://en.wikipedia.org/wiki/Foo_(bar)")
        self.assertIn('href="https://en.wikipedia.org/wiki/Foo_(bar)"', html)

    def test_query_string_and_no_attribute_break_out(self):
        html = self.md('x https://a.example/?q=1&r=2" onmouseover="alert(1)')
        self.assertIn('href="https://a.example/?q=1&amp;r=2"', html)
        self.assertNotIn('onmouseover="', html)

    def test_markdown_links_are_not_linked_twice(self):
        html = self.md("[the PR](https://example.com/pr/1) and http://127.0.0.1:8765/#T14")
        self.assertEqual(html.count("<a "), 2)
        self.assertIn('data-go="T14"', html)
        self.assertIn(">the PR</a>", html)

    def test_bare_windows_path_uses_the_open_action(self):
        html = self.md(r"written to C:\Users\me\board\index.html.")
        self.assertIn(r'<a href="#" class="loc" data-open="C:\Users\me\board\index.html"', html)
        self.assertIn("</a>.", html)

    def inl(self, s):
        return run(f"console.log(JSON.stringify(inl({json.dumps(s)})));")

    def test_path_in_backticks(self):
        self.assertEqual(self.inl(r"see `C:\x\y.txt` now"),
                         r'see <code class="ic"><a href="#" class="loc" data-open="C:\x\y.txt" '
                         r'title="C:\x\y.txt">C:\x\y.txt</a></code> now')

    def test_url_in_backticks(self):
        self.assertEqual(self.inl("at `https://a.example/c` ok"),
                         'at <code class="ic"><a href="https://a.example/c" target="_blank" '
                         'rel="noopener noreferrer">https://a.example/c</a></code> ok')

    def test_path_with_spaces_is_not_half_linked(self):
        for s in (r"C:\Program Files\x", r"in C:\Program Files (x86)\app\run.exe."):
            self.assertNotIn("<a ", self.md(s), s)

    def test_two_paths_in_one_line_are_both_linked(self):
        self.assertEqual(self.md(r"C:\a.txt and D:\b.txt").count('class="loc"'), 2)

    def test_markdown_path_link_still_works(self):
        html = self.md(r"[the file](C:\x\y.txt)")
        self.assertEqual(html.count("<a "), 1)
        self.assertIn(">the file</a>", html)


@unittest.skipUnless(NODE, "node is not installed")
class NoNoneButtons(unittest.TestCase):
    def junk(self, o):
        return run(f"console.log(JSON.stringify(junkOpt({json.dumps(o)})));")

    def test_none_like_options_are_dropped(self):
        for o in ({"label": "none", "text": "none"}, {"label": "Nothing."}, {"label": "N/A", "text": "x"},
                  {"label": "go", "text": "none"}, {"label": "", "text": ""}, {"label": "empty"}, {"label": "(none)"}):
            self.assertTrue(self.junk(o), o)

    def test_real_options_stay(self):
        for o in ({"label": "close thread", "text": "Close T16."}, {"label": "none of these: ask me", "text": "x"},
                  {"label": "continue"}):
            self.assertFalse(self.junk(o), o)

    def test_row_and_panel_buttons_skip_them(self):
        self.assertIn("(t.options||[]).map((o,i)=>junkOpt(o)?\"\":`<button", PAGE)
        self.assertIn("(t.options||[]).map((o,i)=>{ if(junkOpt(o)) return \"\";", PAGE)


class StillList(unittest.TestCase):
    """The list doesn't move under the mouse (the user, 4 Dec): order holds while hovering, catches up after."""

    def order(self, hover):
        body = (func("lastActivity") + func("render") +
                "let threads=[],listOrder=[],listHover=false;"
                "const renderTable=()=>{},renderPanel=()=>{},renderTray=()=>{},tick=()=>{};"
                "S.threads={ORCH:{id:'ORCH',updated:'2026-12-04T10:00:00Z'},T1:{id:'T1',updated:'2026-12-04T11:00:00Z'},"
                "T2:{id:'T2',updated:'2026-12-04T12:00:00Z'}};render();"
                f"listHover={str(hover).lower()};"
                "S.threads.T1.updated='2026-12-04T13:00:00Z';S.threads.T3={id:'T3',updated:'2026-12-04T14:00:00Z'};render();"
                "console.log(JSON.stringify(threads.map(t=>t.id)));")
        return run(body)

    def test_hover_holds_the_order_and_new_threads_go_last(self):
        self.assertEqual(self.order(True), ["ORCH", "T2", "T1", "T3"])

    def test_without_hover_newest_activity_first(self):
        self.assertEqual(self.order(False), ["ORCH", "T3", "T1", "T2"])


class Layout(unittest.TestCase):
    """The page is markup only and links its style and code; the open tab reloads when any of the three changes."""

    def test_page_links_style_and_code_and_inlines_neither(self):
        if not LINKS_STATIC:
            self.skipTest("this page still inlines its style and code (index.next.html not swapped in yet)")
        self.assertIn('<link rel="stylesheet" href="/static/board.css">', HTML)
        self.assertNotIn("<style>", HTML)
        self.assertNotIn("<script>", HTML)
        self.assertTrue((ROOT / "static" / "board.css").is_file())
        self.assertIn(":root{", CSS)

    def test_reload_watches_the_page_and_both_static_files(self):
        if not (ROOT / "static" / "board.js").is_file():
            self.skipTest("no static/board.js yet")
        self.assertIn('const PAGE_FILES=["/","/static/board.js","/static/board.css"];', PAGE)
        self.assertIn("checkPage(); setInterval(checkPage,4000);", PAGE)
        self.assertIn("""document.querySelector('meta[name="board-token"]')""", PAGE)


if __name__ == "__main__":
    unittest.main()
