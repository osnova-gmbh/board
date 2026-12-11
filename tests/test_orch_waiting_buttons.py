"""The orchestrator's chat shows the buttons of every thread that waits for you.

11 Dec: the orchestrator never repeats what a thread's own row already asks (its buttons come off its row), so its
chat showed none of the waiting threads' buttons; they were only in the table. Now the chat ends with one block that
lists each waiting thread with its own row's buttons (the same data attributes, so a click sends to that thread). A
thread without a button and a board with nothing waiting add no block.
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
    "const tabOf=t=>t.tab; const rank=t=>isOrch(t)?0:t.pinned?1:2; const rowHide=t=>new Set();",
    "const waitingPerms=id=>S.permissions.filter(p=>p.thread===id); const describe=p=>({what:p.what});",
    "const nothing=s=>!s||/^(nothing|none|-)\\b/i.test(s); const summarizing=t=>false;",
    "const parked=t=>!!t.parked; const canRedecide=t=>false; const againBtn=id=>'';",
])


def helpers():
    return "\n".join([STUBS, const("onHold"), const("esc"), const("junkOpt"), const("closeOpt"), const("dropOpt"), func("rowActs"), func("waitingFor")])


def run(body):
    r = subprocess.run([NODE, "-"], input=helpers() + "\n" + body, capture_output=True, text=True, encoding="utf-8",
                       timeout=30)
    if r.returncode:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout)


def thread(tid, tab, opts=(), **kw):
    return {"id": tid, "title": f"title {tid}", "tab": tab, "status": "need" if tab == "need" else "idle",
            "driver": "board", "needs": f"{tid} asks you", "options": [{"label": lb, "text": tx} for lb, tx in opts], **kw}


@unittest.skipUnless(NODE, "node is not installed")
class WaitingButtonsInOrch(unittest.TestCase):
    def render(self, ths, perms=()):
        return run(f"threads={json.dumps(ths)}; S.permissions={json.dumps(list(perms))};"
                   "console.log(JSON.stringify(waitingFor()));")

    def test_complete_thread_shows_one_accept_button(self):
        # 11 Dec, T123: the board's "accept as done" and the agent's own "Accept as done" option side by side
        h = self.render([thread("T123", "need", [("Accept as done", "The repository rules work and its review fix are "
                                                  "done: close this thread."), ("check quality", "Run a quality review")],
                                complete=True)])
        self.assertEqual(len(re.findall(r"(?i)>accept as done<", h)), 1, h)
        self.assertIn('data-act-status="done" data-thread="T123"', h)
        self.assertRegex(h, r'data-act-opt="1" data-thread="T123"[^>]*>check quality<')
        self.assertNotIn('data-act-opt="0"', h)

    def test_each_waiting_thread_shows_its_own_buttons(self):
        h = self.render([thread("ORCH", "need", [("orch only", "x")]),
                         thread("T112", "need", [("Restart the watcher", "Restart it"), ("Allow test", "Run it")]),
                         thread("T111", "need", [("Skip the Codex test", "Skip it")]),
                         thread("T5", "working", [("busy", "x")])])
        self.assertIn("waiting for you in the threads", h)
        for tid, label, i in (("T112", "Restart the watcher", 0), ("T112", "Allow test", 1), ("T111", "Skip the Codex test", 0)):
            self.assertRegex(h, rf'data-act-opt="{i}" data-thread="{tid}"[^>]*>{re.escape(label)}<')
        self.assertIn("T112 asks you", h)
        self.assertNotIn("T5", h)                # a working thread waits for nobody
        self.assertNotIn("orch only", h)         # the orchestrator's own buttons stay under its answer

    def test_a_waiting_card_shows_allow_and_deny(self):
        h = self.render([thread("T7", "need")], [{"id": "p1", "thread": "T7", "what": "run the tests"}])
        self.assertIn('data-act-perm="p1" data-allow="1"', h)
        self.assertIn("run the tests", h)

    def test_no_empty_block(self):
        self.assertEqual(self.render([thread("ORCH", "need"), thread("T5", "working", [("busy", "x")])]), "")
        # a waiting thread without a single button (not on the board, nothing to click) adds nothing either
        self.assertEqual(self.render([thread("T9", "need", driver="terminal")]), "")

    def test_the_orchestrators_chat_carries_the_block_and_a_click_stays_there(self):
        self.assertRegex(PAGE, r"if\(orchT\) html\.push\(waitingFor\(\)\)")
        self.assertIn('!ao.closest(".waiting-for")', PAGE)


if __name__ == "__main__":
    unittest.main()
