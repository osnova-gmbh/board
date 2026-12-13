"""A message you send while a thread works shows as queued until it starts, and writing to a thread clears its stale
card buttons.

13 Dec: the user answered T167's card ("accept as done", "check quality") in their own words while the deck was open,
then wrote again while that run went on. Neither message showed on the cards: the card of the new message was taken for
the one they answered, kept the old buttons for good and was drawn three times; the queued message was nowhere. The
thread kept its buttons on the server too, and when the run ended "check quality" was offered again, though a quality
review of the same changes had already come back ok.
Run:  python -I tests\\test_queue_and_card.py
"""
import io
import json
import os
import pathlib
import re
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-queue-card-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import (agents, config, decider, decisions, payload, reviewgate, runs, store, summaries,
                   textrules, web)
from test_index_ui import PAGE, const, run
import test_index_ui
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None
agents.agents_engine = lambda: "codex"
CARD = [{"label": "check quality", "text": "Independent quality review (12:38)", "review": "quality", "rec": False},
        {"label": "push it", "text": "Push the fix", "rec": True}]


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


class FakeRequest(web.H):
    def __init__(self, path, body):
        raw = json.dumps(body).encode()
        self.path, self.rfile = path, io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}", "Cookie": f"{web.COOKIE}={config.SESSION}"}
        self.out = None

    def _agent(self):
        return ""

    def _agent_refused(self, who, what):
        pass

    def _refuse(self, code, why):
        self.out = (code, {"error": why})

    def _json(self, code, obj):
        self.out = (code, obj)


def send(tid, text):
    r = FakeRequest("/api/send", {"thread": tid, "text": text, "by": "you"})
    r.do_POST()
    return r.out


class Server(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        self.started = []
        self.addCleanup(setattr, runs, "start_run", runs.start_run)
        self.addCleanup(setattr, store, "save_and_push", store.save_and_push)
        runs.start_run = self.start
        store.save_and_push = lambda *a, **k: None
        for tid in ("T1", "ORCH"):
            store.state["threads"][tid] = {"id": tid, "title": tid, "status": "need", "run": "idle", "driver": "board",
                                           "complete": True, "needs": "the goal looks reached", "options": [dict(o) for o in CARD]}
        store.state["messages"].append({"id": "m0", "thread": "T1", "text": "go", "at": stamp(600), "state": "answered",
                                        "answer": "Done.\nDONE: x\nLEFT: nothing"})

    def start(self, tid, msg):
        self.started.append(msg["id"])
        msg["state"], msg["startedAt"] = "running", store.now()
        store.state["threads"][tid]["run"] = "running"
        store.procs[tid] = object()

    def test_your_own_words_clear_the_threads_stale_buttons(self):
        self.assertEqual(send("T1", "Do a quality review in a separate thread.")[0], 200)
        self.assertEqual(store.state["threads"]["T1"]["options"], [])

    def test_a_message_sent_while_the_run_goes_waits_as_queued_and_the_page_gets_it(self):
        send("T1", "Do a quality review in a separate thread.")
        code, out = send("T1", "I don't see it anywhere in the queue.")
        self.assertEqual((code, out.get("queued")), (200, True))
        with store.lock:
            page = payload.page_state(store.state)
        mine = [(m["text"][:12], m["state"]) for m in page["messages"] if m["thread"] == "T1" and m["id"] != "m0"]
        self.assertEqual(mine, [("Do a quality", "running"), ("I don't see ", "queued")])
        self.assertEqual(len(self.started), 1, "nothing queued starts on its own")

    def test_a_clicked_button_keeps_the_row_so_it_can_show_what_became_of_it(self):
        send("T1", "Push the fix")
        self.assertEqual([o["label"] for o in store.state["threads"]["T1"]["options"]], ["check quality", "push it"])

    def test_the_orchestrators_buttons_stay_until_its_own_rules_close_them(self):
        send("ORCH", "what runs now?")
        self.assertEqual(len(store.state["threads"]["ORCH"]["options"]), 2)


WORK = TMP / "work"
WORK.mkdir()
DONE = "Sent the note.\nDONE: note sent\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"


class NoSecondQualityButton(unittest.TestCase):
    """The run after a passed quality review changed nothing: its "complete" offers no second "check quality"."""

    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        decisions._engine_busy.clear()
        self.saved = (runs.start_run, summaries.summarize, decider.ENGINE, config.SLEEP, config.setting, reviewgate.diff_of)
        self.addCleanup(self.restore)
        runs.start_run = lambda tid, msg: None
        summaries.summarize = lambda msg: None
        decider.ENGINE = lambda prompt, cwd: ("DECISION: complete\nREASON: nothing is left", {"secs": 0.1, "usage": {}})
        config.SLEEP = lambda s: None
        real = config.setting
        config.setting = lambda name, default=None: real(name, default)
        reviewgate.diff_of = lambda cwd: {"files": 2, "lines": 40, "paths": ["a.py", "tests/test_a.py"], "added": "x", "sig": "s1"}
        store.state["threads"]["T1"] = {"id": "T1", "title": "demo", "goal": "g", "cwd": str(WORK), "driver": "board",
                                        "status": "need", "run": "idle", "options": [], "needs": "", "engine": "claude"}

    def restore(self):
        (runs.start_run, summaries.summarize, decider.ENGINE, config.SLEEP, config.setting, reviewgate.diff_of) = self.saved

    def decide(self):
        m = {"id": f"m{len(store.state['messages'])}", "thread": "T1", "text": "go", "at": stamp(60), "state": "answered",
             "answer": DONE, "startedAt": stamp(60), "answeredAt": stamp()}
        store.state["messages"].append(m)
        store.state["threads"]["T1"]["deciding"] = True
        decisions.decide_next("T1", m, textrules.parse_summary(DONE))
        return [o.get("label") for o in store.state["threads"]["T1"].get("options") or []]

    def test_offered_while_no_quality_review_passed(self):
        self.assertIn("check quality", self.decide())

    def test_not_offered_again_for_the_same_changes(self):
        store.state["threads"]["T1"]["reviewOk"] = {"quality": {"work": "m-old", "sig": "s1"}}
        self.assertNotIn("check quality", self.decide())

    def test_offered_again_once_the_changes_are_new(self):
        store.state["threads"]["T1"]["reviewOk"] = {"quality": {"work": "m-old", "sig": "older"}}
        self.assertIn("check quality", self.decide())


class Deck(unittest.TestCase):
    """The cards (the screens view, where the page opens)."""
    def ask(self, body):
        return run(test_index_ui.Screens.HELP + "\n" + const("scrMine") + "\n" + body)

    def test_a_card_shows_what_of_yours_runs_and_what_waits(self):
        got = self.ask(test_index_ui.Screens.state()
                       + "S.messages.push({id:'m3',thread:'T2',state:'running',at:'2026-01-01T12:10:00Z',text:'Do a quality review in a separate thread.'},"
                       "{id:'m4',thread:'T2',state:'queued',at:'2026-01-01T12:11:00Z',text:'I   do not see it'},"
                       "{id:'m5',thread:'T2',state:'queued',at:'2026-01-01T12:12:00Z',text:'Orchestrator: next',by_orch:true});"
                       "S.threads.T2.run='running';"
                       "const mine=scrMine('T2'); console.log(JSON.stringify([mine, scrHtml({...scrOf(S.threads.T2),state:'open'},0,1,'','',false,mine)]));")
        mine, html = got
        self.assertEqual(mine, ["Running now: Do a quality review in a separate thread.",
                                "Queued, starts when the run ends: I do not see it"])
        self.assertIn('<p class="scr-note scr-mine">Queued, starts when the run ends: I do not see it</p>', html)

    def test_your_message_on_its_way_leaves_no_gray_card_behind(self):
        got = self.ask(test_index_ui.Screens.state() + "const seen=new Map(), done=new Map();"
                       "const f0=scrFeed(Object.values(S.threads),done,seen);"
                       "done.set(f0.find(x=>x.tid==='T2').key,{...f0.find(x=>x.tid==='T2'),chosen:-1,said:'hi'});"
                       # the message is in, the thread's own row still says it waits for you
                       "S.messages.push({id:'m3',thread:'T2',state:'queued',at:'2026-01-01T12:10:00Z',text:'hi'});"
                       "const f1=scrFeed(Object.values(S.threads),done,seen);"
                       "S.messages[S.messages.length-1].state='running'; S.threads.T2.run='running';"
                       "const f2=scrFeed(Object.values(S.threads),done,seen);"
                       "console.log(JSON.stringify([f1,f2].map(f=>f.filter(x=>x.tid==='T2').map(x=>x.state))));")
        self.assertEqual(got, [["answered"], ["answered"]])

    def test_no_card_is_drawn_twice(self):
        got = self.ask(test_index_ui.Screens.state() + "const seen=new Map(), done=new Map();"
                       "const f0=scrFeed(Object.values(S.threads),done,seen), s=f0.find(x=>x.tid==='T2');"
                       "done.set(s.key,{...s,chosen:-1,said:'hi'});"
                       "const f1=scrFeed(Object.values(S.threads),done,seen,'',S.threads.T2);"
                       "console.log(JSON.stringify(f1.map(x=>x.key)));")
        self.assertEqual(len(got), len(set(got)), got)

    def test_your_words_mark_the_card_you_answer_before_they_are_sent_and_the_deck_stays(self):
        body = re.search(r"async function send\(text,fromBox\)\{(.*?)\n  \}", PAGE, re.S).group(1)
        self.assertLess(body.index("scrWritten(tid,text)"), body.index('post("/api/send"'))
        self.assertIn("scrDone.delete(wrote)", body)                      # a refused send opens the card again
        self.assertIn("scrMark(s,-1,text,true)", PAGE)
        mark = re.search(r"function scrMark\(s,k,text,stay\)\{(.*?)\n  \}", PAGE, re.S).group(1)
        self.assertLess(mark.index("if(stay) return;"), mark.index("setTimeout("))


if __name__ == "__main__":
    unittest.main()
