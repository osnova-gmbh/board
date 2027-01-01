"""A waiting thread's buttons live on its own row, not in the orchestrator's chat.

11 Dec (first): the orchestrator's chat ended with a block that listed every waiting thread with its row's buttons.
11 Dec (later): that block pushed the orchestrator's own answer out of sight and repeated the needs-you list, so it is
gone; each thread's buttons are on its row (rowActs) only.
The helpers are taken from static/board.js as they are and run in node.
Run:  python -I tests\\test_orch_waiting_buttons.py
"""
import json
import pathlib
import re
import subprocess
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_index_ui import NODE, PAGE, const, func

STUBS = "\n".join([
    "let S={threads:{},messages:[],permissions:[]}, threads=[];",
    "const isOrch=t=>!!t&&t.id==='ORCH';",
    "const rowHide=t=>new Set();",
    "const waitingPerms=id=>S.permissions.filter(p=>p.thread===id);",
    "const summarizing=t=>false;",
    "const parked=t=>!!t.parked; const againBtn=id=>''; const redecidable=()=>false;",
])


def helpers():
    return "\n".join([STUBS, const("onHold"), const("waitFixed"), const("DECIDING_NOTE"), const("deciding"), const("esc"), const("junkOpt"), const("closeOpt"), const("cloudAsks"), const("recoverOpt"), const("dropOpt"),
                      const("ACTIVE_ST"), const("sinceAnswer"), const("optSent"), const("optKey"), const("optOnWay"),
                      const("optMark"), const("APP_ROUTES"), func("parseAppLink"), func("optLink"), const("stopAsked"), const("stopping"), func("rowActs")])


def run(body):
    r = subprocess.run([NODE, "-"], input=helpers() + "\n" + body, capture_output=True, text=True, encoding="utf-8",
                       timeout=30)
    if r.returncode:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout)


def thread(tid, opts=(), **kw):
    return {"id": tid, "title": f"title {tid}", "status": "need", "driver": "board", "needs": f"{tid} asks you",
            "options": [{"label": lb, "text": tx} for lb, tx in opts], **kw}


@unittest.skipUnless(NODE, "node is not installed")
class RowButtons(unittest.TestCase):
    def render(self, t, perms=()):
        r = run(f"S.permissions={json.dumps(list(perms))};"
                f"const r=rowActs({json.dumps(t)}); console.log(JSON.stringify(r.acts+r.again));")
        return r

    def test_complete_thread_shows_one_accept_button(self):
        # 11 Dec, T123: the board's "accept as done" and the agent's own "Accept as done" option side by side
        h = self.render(thread("T123", [("Accept as done", "The repository rules work and its review fix are "
                                         "done: close this thread."), ("check quality", "Run a quality review")],
                               complete=True))
        self.assertEqual(len(re.findall(r"(?i)>accept<", h)), 1, h)
        self.assertIn('data-act-status="done" data-thread="T123"', h)
        self.assertRegex(h, r'data-act-opt="1" data-thread="T123"[^>]*>check quality<')
        self.assertNotIn('data-act-opt="0"', h)

    def test_a_thread_shows_its_own_buttons(self):
        h = self.render(thread("T112", [("Restart the watcher", "Restart it"), ("Allow test", "Run it")]))
        for label, i in (("Restart the watcher", 0), ("Allow test", 1)):
            self.assertRegex(h, rf'data-act-opt="{i}" data-thread="T112"[^>]*>{re.escape(label)}<')

    def test_a_waiting_card_shows_allow_and_deny(self):
        h = self.render(thread("T7"), [{"id": "p1", "thread": "T7"}])
        self.assertIn('data-act-perm="p1" data-allow="1"', h)
        self.assertIn('data-act-perm="p1" data-allow="0"', h)

    def test_waiting_rows_keep_their_question_buttons_and_continue(self):
        # a snoozed thread that asks something keeps its question's buttons on the Waiting tab
        h = self.render(thread("T2", [("Deploy it", "Deploy to prod now"), ("Not now", "Leave the release for later")],
                               tab="waiting", snoozeUntil="2099-01-01T00:00:00Z"))
        for label, i in (("Deploy it", 0), ("Not now", 1)):
            self.assertRegex(h, rf'data-act-opt="{i}" data-thread="T2"[^>]*>{re.escape(label)}<')
        self.assertNotIn("data-act-cont", h)
        # a thread that waits for a time, a free slot or the orchestrator's review can still be continued now
        for wait in ({"waitFor": {"text": "scheduled"}}, {"slotWait": {"text": "waits for a free local slot"}},
                     {"handoff": {"at": "2026-12-27T10:00:00Z"}}):
            h = self.render(thread("T3", tab="waiting", needs="", **wait))
            self.assertIn('data-act-cont="T3"', h, wait)
        # a held or finished waiting thread is neither continued nor accepted from its row
        for rest in ({"hold": {"by": "user", "why": "later"}, "snoozeUntil": "2099-01-01T00:00:00Z"},
                     {"complete": True, "waitFor": {"text": "scheduled"}}):
            h = self.render(thread("T4", tab="waiting", needs="", **rest))
            self.assertNotIn("data-act-cont", h, rest)
            self.assertNotIn('data-act-status="done"', h, rest)
        # a wait the board never skips (its review, Windows verification, the merge queue) offers nothing to press,
        # neither "continue" nor its question's buttons, and says what it waits for
        for wait, says in (({"waitingReview": "T9"}, "waiting for its review"),
                           ({"waitingWinVerify": {"branch": "feature"}}, "waiting for Windows verification"),
                           ({"trunkQueue": {"state": "queued"}}, "in the merge queue")):
            h = self.render(thread("T5", [("Ship it", "Ship it now")], tab="waiting", **wait))
            self.assertIn(f'<span class="number">{says}</span>', h, wait)
            self.assertNotIn("<button", h, wait)

    def test_the_orchestrators_chat_lists_no_other_threads(self):
        self.assertNotIn("waitingFor", PAGE)
        self.assertNotIn("waiting for you in the threads", PAGE)
        self.assertNotIn("waiting-for", PAGE)


if __name__ == "__main__":
    unittest.main()
