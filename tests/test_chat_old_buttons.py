"""The chat keeps every open question's buttons where it stands.

13 Dec, the user: "When I enter the chat mode, none of the previous chats have buttons. I can't decide on anything for
them." In the orchestrator's chat every earlier answer was marked "superseded by a newer answer" and lost its buttons; only
the newest one had buttons and the other open questions hid behind "1 open question from the orchestrator". Now a question
is closed only when it was answered (you sent what a button says), when the thread it acts on has moved on, or when a
later answer asks the same again; a newer answer about something else closes nothing. A closed one says what you chose.
The real page (static/board.js, board.css) is drawn in Chrome or Edge from a scripted state, with the chat shown.
Run:  python -I tests\\test_chat_old_buttons.py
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
import page_replay  # noqa: E402

PROBE = """
setTimeout(()=>{ try{ const conv=document.getElementById("conv"), out={msgs:[], dock:(document.getElementById("dock")||{}).textContent||""};
  conv.querySelectorAll(".message[data-mid]").forEach(m=>out.msgs.push({mid:m.dataset.mid,
    buttons:[...m.querySelectorAll(".quick .button")].map(b=>({t:b.textContent.trim(), oi:b.dataset.oi||null, i:b.dataset.i||null, off:b.disabled})),
    gone:[...m.querySelectorAll(".q-gone")].map(x=>x.textContent.trim())}));
  out.questions=conv.querySelectorAll(".message[data-mid] .quick").length;
  document.title="C"+JSON.stringify(out); }catch(e){ document.title="E"+e+e.stack; } },3500);
"""


def at(minute):
    return f"2026-12-13T17:{minute:02d}:00Z"


def answer(mid, minute, options, thread="ORCH", text="q", **kw):
    return {"id": mid, "thread": thread, "text": text, "at": at(minute), "startedAt": at(minute), "answeredAt": at(minute),
            "state": "answered", "answer": "Answer " + mid, "title": "Answer " + mid, "summary": "the summary of " + mid,
            "options": [{"label": lb, "text": tx} for lb, tx in options], **kw}


def user(mid, minute, text, thread="ORCH"):
    return {"id": mid, "thread": thread, "text": text, "at": at(minute), "state": "answered", "answer": None}


def thread(tid, **kw):
    return {"id": tid, "title": tid, "status": "need", "driver": "board", "updated": at(30), "options": [], "run": "idle", **kw}


def state(messages, orch_options, threads=()):
    th = {"ORCH": thread("ORCH", options=[{"label": lb, "text": tx} for lb, tx in orch_options])}
    th.update({t["id"]: t for t in threads})
    return {"threads": th, "messages": messages, "permissions": [], "alwaysAllowed": {}}


def chat(st, sel=""):
    """The orchestrator's chat of this state as the page draws it: {"msgs": [...], "dock", "questions"}; None when the
    browser here does not run headless."""
    if not page_replay.BROWSER:
        return None
    page = page_replay.page_html(st)
    page = page.replace("<script>\nwindow.__STATE__", '<script>try{localStorage.setItem("board.view","chat");}catch(e){}'
                        + ('history.replaceState(null,"","#' + sel + '");' if sel else "") + '</script><script>\nwindow.__STATE__', 1)
    page = page.replace("</body>", "<script>" + PROBE + "</script></body>")
    with tempfile.TemporaryDirectory(prefix="board-chat-buttons-") as d:
        f = pathlib.Path(d) / "page.html"
        f.write_text(page, encoding="utf-8")
        r = subprocess.run([page_replay.BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", *page_replay.NO_SANDBOX,
                            "--allow-file-access-from-files", f"--user-data-dir={pathlib.Path(d) / 'p'}",
                            "--virtual-time-budget=9000", "--window-size=1100,900", "--dump-dom", f.as_uri()],
                           capture_output=True, text=True, encoding="utf-8", timeout=180)
    m = re.search(r"<title>(.*?)</title>", r.stdout, re.S)
    title = _html.unescape(m.group(1)) if m else ""
    if os.name != "nt" and "<html" not in r.stdout:
        return None
    assert title.startswith("C"), title or r.stdout[-400:] + r.stderr[-400:]
    return json.loads(title[1:])


WSL = ("WSL restarted", "I restarted WSL as admin and started Docker Desktop: check the threads.")
ARCH = ("check the architecture", "Independent architecture review.")
MERGE = ("Approved, merge it", "Approved: merge the pull request now.")
T07 = ("T07: go on", "Send T07: Yes, go on with the tests.")
LATEST = ("keep the limit", "keep the limit as it is")


class TheChatKeepsOpenQuestions(unittest.TestCase):
    def labels(self, got, mid):
        m = next(x for x in got["msgs"] if x["mid"] == mid)
        return [b["t"] for b in m["buttons"]]

    def test_earlier_answers_keep_working_buttons_and_the_dock_counts_them(self):
        msgs = [answer("a1", 1, [WSL, ARCH]), answer("a2", 5, [MERGE]), user("u1", 6, "what about the weather"), answer("a3", 9, [LATEST])]
        got = chat(state(msgs, [LATEST]))
        if got is None:
            self.skipTest("the browser here does not run headless")
        self.assertEqual(self.labels(got, "a1"), ["WSL restarted", "check the architecture"], got)
        self.assertEqual(self.labels(got, "a2"), ["Approved, merge it"], got)
        self.assertIn("keep the limit", self.labels(got, "a3"))
        a1 = next(x for x in got["msgs"] if x["mid"] == "a1")
        self.assertTrue(all(b["oi"] is not None and not b["off"] for b in a1["buttons"]), "each one sends its own words")
        self.assertEqual(got["questions"], 3)
        self.assertIn("3 open questions", got["dock"])
        self.assertFalse(any("superseded" in g for x in got["msgs"] for g in x["gone"]), got)

    def test_an_answered_question_says_what_you_chose_and_the_others_stay(self):
        msgs = [answer("a1", 1, [WSL, ARCH]), user("u1", 3, ARCH[1]), answer("a2", 9, [LATEST])]
        got = chat(state(msgs, [LATEST]))
        if got is None:
            self.skipTest("the browser here does not run headless")
        self.assertEqual(self.labels(got, "a1"), ["WSL restarted"], got)
        a1 = next(x for x in got["msgs"] if x["mid"] == "a1")
        self.assertEqual(a1["gone"], ["you chose: check the architecture ✓"])

    def test_a_question_about_a_thread_that_moved_on_is_closed(self):
        msgs = [answer("a1", 1, [T07]), answer("a2", 9, [LATEST]),
                {"id": "t1", "thread": "T07", "text": "go on", "at": at(12), "state": "answered", "answer": None}]
        got = chat(state(msgs, [LATEST], [thread("T07")]))
        if got is None:
            self.skipTest("the browser here does not run headless")
        self.assertEqual(self.labels(got, "a1"), [], got)
        a1 = next(x for x in got["msgs"] if x["mid"] == "a1")
        self.assertEqual(a1["gone"], ["answered in T07 ✓"])

    def test_a_threads_own_chat_says_what_you_chose(self):
        # (the page gets a work thread's latest answer and what came after it: earlier ones come with "earlier messages")
        msgs = [answer("t1", 1, [WSL, ARCH], thread="T09"), user("u1", 3, ARCH[1], thread="T09")]
        got = chat(state(msgs, [LATEST], [thread("T09", options=[{"label": WSL[0], "text": WSL[1]}, {"label": ARCH[0], "text": ARCH[1]}])]), sel="T09")
        if got is None:
            self.skipTest("the browser here does not run headless")
        t1 = next(x for x in got["msgs"] if x["mid"] == "t1")
        self.assertEqual(t1["buttons"], [], got)
        self.assertEqual(t1["gone"], ["you chose: check the architecture ✓"])

if __name__ == "__main__":
    unittest.main()
