"""Open questions in the chat: one "N open questions" link, and buttons that a newer answer or your answer closed.

5 Dec: the line under the chat said "3 open questions above" and "2 open questions below", and two of those asked the
same thing or no longer made sense ("WSL restarted" after WSL was restarted). Now one link counts the distinct open
questions and each click shows the next one, wrapping around; a set of buttons is closed when you clicked one, wrote to
the row after it, every thread it acts on moved on, or a newer answer in the same row replaced it.
The helpers are taken from static/board.js as they are and run in node (and in Chrome or Edge for the chat's markup).
Run:  python -I tests\\test_open_questions.py
"""
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_index_ui import NODE, PAGE, const, func

ROOT = pathlib.Path(__file__).resolve().parent.parent
BROWSERS = [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", shutil.which("chromium") or ""]
BROWSER = next((b for b in BROWSERS if b and pathlib.Path(b).is_file()), None)
# off Windows the browser is a test runner's Chromium, which has no sandbox it could use for a local test page
NO_SANDBOX = [] if os.name == "nt" else ["--no-sandbox"]

HELPERS = "\n".join([
    "let S={threads:{},messages:[],permissions:[]}; let dismissed=new Set();",
    "const isOrch=t=>!!t&&t.id==='ORCH';",
    const("esc"), const("junkOpt"), const("optTargets"), func("orchSettled"), const("askKey"), const("sameAsk"),
    const("ownMsg"), func("qFate"), func("dupOpts"), func("rowHide"), const("qGone"),
    const("qEls"), const("qId"), func("nextQ"), const("dockLine"),
])


def run(body):
    r = subprocess.run([NODE, "-"], input=HELPERS + "\n" + body, capture_output=True, text=True, encoding="utf-8", timeout=30)
    if r.returncode:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout)


def ans(mid, at, opts=(), thread="ORCH", **kw):
    return {"id": mid, "thread": thread, "text": "q", "at": at, "answeredAt": at, "state": "answered", "answer": "a",
            "options": [{"label": lb, "text": t} for lb, t in opts], **kw}


def msg(mid, at, text, thread="ORCH", **kw):
    return {"id": mid, "thread": thread, "text": text, "at": at, "state": "answered", **kw}


WSL = ("WSL restarted", "I restarted WSL as admin and started Docker Desktop: check the threads.")
ARCH1 = ("check the architecture", "Independent architecture review (20:21)")
ARCH2 = ("check the architecture", "Independent architecture review (20:45)")
T03 = ("T03: start factory stack", "Send T03: Yes, Docker is up: start your factory stack once.")


@unittest.skipUnless(NODE, "node is not installed")
class Superseding(unittest.TestCase):
    def fate(self, messages, m, opts, newer=False, threads=None, dismissed=()):
        return run(f"S.messages={json.dumps(messages)}; S.threads={json.dumps(threads or {})}; "
                   f"dismissed=new Set({json.dumps(list(dismissed))}); const m={json.dumps(m)};"
                   f"console.log(JSON.stringify(qFate(m, {json.dumps(opts)}, {json.dumps(newer)})));")

    def test_open_while_nothing_came_after(self):
        a = ans("a1", "2026-12-05T19:45:00Z", [WSL])
        self.assertEqual(self.fate([a], a, a["options"]), "")

    def test_a_newer_answer_in_the_same_row_supersedes(self):          # rule (a)/(d)
        a = ans("a1", "2026-12-05T19:45:00Z", [WSL, ARCH2])
        b = ans("a2", "2026-12-05T19:50:00Z", [T03])
        self.assertEqual(self.fate([a, b], a, a["options"], newer=True), "superseded")

    def test_clicking_one_of_its_buttons_answers_it(self):             # rule (c)
        a = ans("a1", "2026-12-05T19:50:00Z", [T03])
        click = msg("u1", "2026-12-05T19:51:00Z", T03[1])
        self.assertEqual(self.fate([a, click], a, a["options"], newer=True), "answered")

    def test_writing_to_the_row_after_it_answers_the_latest(self):     # rule (b), in that row
        a = ans("a1", "2026-12-05T19:45:00Z", [WSL])
        typed = msg("u1", "2026-12-05T19:47:00Z", "Yeah, stop WSL. You can start it and start Docker again.")
        self.assertEqual(self.fate([a, typed], a, a["options"]), "answered")

    def test_events_and_check_ins_answer_nothing(self):
        a = ans("a1", "2026-12-05T19:45:00Z", [WSL])
        ev = msg("e1", "2026-12-05T19:46:00Z", "Events (board, 20:46): T02 asks you", by_orch=True, orch_kind="events")
        ci = msg("c1", "2026-12-05T19:47:00Z", "Scheduled check-in (2026-12-05 20:47): read state.json")
        self.assertEqual(self.fate([a, ev, ci], a, a["options"]), "")

    def test_answered_in_the_thread_itself(self):                     # rule (b), in the thread
        a = ans("a1", "2026-12-05T19:50:00Z", [T03])
        there = msg("t1", "2026-12-05T19:52:00Z", "Yes, Docker is up", thread="T03")
        self.assertEqual(self.fate([a, there], a, a["options"], newer=True), "answered in T03")
        earlier = msg("t0", "2026-12-05T19:40:00Z", "older", thread="T03")
        self.assertEqual(self.fate([earlier, a], a, a["options"]), "")

    def test_a_message_before_the_answer_does_not_answer_it(self):
        typed = msg("u0", "2026-12-05T19:40:00Z", T03[1])
        a = ans("a1", "2026-12-05T19:50:00Z", [T03])
        self.assertEqual(self.fate([typed, a], a, a["options"]), "")

    def test_dismissed_shows_no_note(self):
        a = ans("a1", "2026-12-05T19:45:00Z", [WSL])
        self.assertEqual(self.fate([a], a, a["options"], dismissed=["a1"]), "dismissed")
        self.assertEqual(run("console.log(JSON.stringify([qGone('dismissed'),qGone(''),qGone('superseded')]))"),
                         ["", "", '<div class="q-gone">superseded by a newer answer ✓</div>'])


@unittest.skipUnless(NODE, "node is not installed")
class NearIdentical(unittest.TestCase):
    def test_times_and_send_prefix_do_not_make_a_new_ask(self):
        self.assertTrue(run(f"console.log(JSON.stringify(sameAsk({json.dumps(ARCH1[1])},{json.dumps(ARCH2[1])})))"))
        self.assertTrue(run("console.log(JSON.stringify(sameAsk('Send T03: Yes, start the stack.','yes start the stack')))"))
        self.assertFalse(run("console.log(JSON.stringify(sameAsk('start the stack','stop the stack now please')))"))

    def test_orch_buttons_a_thread_row_already_asks_are_dropped(self):
        threads = {"T03": {"id": "T03", "options": [{"label": "start stack", "text": "Yes, Docker is up: start your factory stack once."}]}}
        opts = [{"label": lb, "text": t} for lb, t in (T03, ARCH1, ARCH2)]
        drop = run(f"S.threads={json.dumps(threads)}; console.log(JSON.stringify([...dupOpts({json.dumps(opts)})]))")
        self.assertEqual(drop, [0, 2])   # T03's own row asks it; the second architecture review repeats the first

    def test_orch_row_shows_no_buttons_once_its_latest_answer_is_answered(self):
        a = ans("a1", "2026-12-05T19:45:00Z", [WSL])
        typed = msg("u1", "2026-12-05T19:47:00Z", "Yeah, stop WSL.")
        t = {"id": "ORCH", "options": a["options"]}
        self.assertEqual(run(f"S.messages={json.dumps([a])}; console.log(JSON.stringify([...rowHide({json.dumps(t)})]))"), [])
        self.assertEqual(run(f"S.messages={json.dumps([a, typed])}; console.log(JSON.stringify([...rowHide({json.dumps(t)})]))"), [0])


@unittest.skipUnless(NODE, "node is not installed")
class Navigation(unittest.TestCase):
    def next(self, ids, last, below):
        return run(f"console.log(JSON.stringify(nextQ({json.dumps(ids)},{json.dumps(last)},{below})))")

    def test_one_link_without_above_or_below(self):
        self.assertEqual(run("console.log(JSON.stringify([dockLine(0,'T02'),dockLine(1,\"T02's agent\"),dockLine(2,'the orchestrator')]))"),
                         ["", '<button class="dock-q" data-dock-next title="show the next one">1 open question from T02&#39;s agent · show</button>',
                          '<button class="dock-q" data-dock-next title="show the next one">2 open questions from the orchestrator · show</button>'])
        self.assertNotRegex(PAGE, r"open question[^\n]*(above|below)")

    def test_clicks_go_in_order_and_wrap(self):
        ids = ["a", "b", "c"]
        self.assertEqual(self.next(ids, None, 1), "b")     # first click: the first one below what you see
        self.assertEqual(self.next(ids, None, -1), "a")    # none below: the first
        self.assertEqual(self.next(ids, "b", 0), "c")
        self.assertEqual(self.next(ids, "c", 0), "a")      # wraps around
        self.assertEqual(self.next(ids, "gone", 2), "c")   # the last one closed meanwhile: start over from reading on
        self.assertIsNone(self.next([], None, 0))


@unittest.skipUnless(NODE and BROWSER, "needs node and Chrome or Edge")
class CountInAChat(unittest.TestCase):
    """The chat's markup in a browser: distinct open questions, closed sets not counted, the click order."""

    def test_count_and_order(self):
        chat = ('<div id="conv">'
                '<div class="message" data-mid="m1">old<div class="q-gone">superseded by a newer answer ✓</div></div>'
                '<div class="message" data-mid="m2">relay<div class="quick flat"><button class="button">a</button></div></div>'
                '<div class="message user">you</div>'
                '<div class="message" data-mid="m3">latest<div class="quick"><button class="button">b</button></div></div>'
                '<div class="perm"><b>run a command</b><div class="row"><button data-perm="p1">allow</button>'
                '<button data-perm="p1">deny</button></div></div>'
                '<div class="quick" id="quick"><button>not in a message</button></div></div>')
        script = HELPERS + ("\nconst conv=document.getElementById('conv'), ids=qEls(conv).map(qId);"
                            "let last=null, seen=[]; for(let k=0;k<4;k++){ last=nextQ(ids,last,-1); seen.push(last); }"
                            "document.title=JSON.stringify({n:new Set(ids).size, line:dockLine(new Set(ids).size), seen});")
        with tempfile.TemporaryDirectory(prefix="board-open-questions-") as d:
            page = pathlib.Path(d) / "chat.html"
            page.write_text('<!doctype html><html><head><meta charset="utf-8"></head><body>' + chat
                            + "<script>" + script + "</script></body></html>", encoding="utf-8")
            r = subprocess.run([BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", *NO_SANDBOX,
                                f"--user-data-dir={pathlib.Path(d) / 'p'}", "--dump-dom", page.as_uri()],
                               capture_output=True, text=True, encoding="utf-8", timeout=60)
        if os.name != "nt" and "<html" not in r.stdout:
            self.skipTest("the browser on this machine gave no page at all: it does not run headless here")
        m = re.search(r"<title>(.*?)</title>", r.stdout, re.S)
        self.assertTrue(m, r.stdout[-500:] + r.stderr[-500:])
        got = json.loads(m.group(1).replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&amp;", "&"))
        self.assertEqual(got["n"], 3)                       # m2, m3 and the step card; not the closed m1
        self.assertIn(">3 open questions · show<", got["line"])
        self.assertEqual(got["seen"], ["m2", "m3", "perm:p1", "m2"])


if __name__ == "__main__":
    unittest.main()
