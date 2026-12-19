"""A message sent to a thread is always on the page, and writing to a thread takes its card away.

13 Dec, replayed from state.json and decisions.jsonl: T167 showed the review gate's card ("check quality", set again
and again since its quality review passed on 12 Dec). On the screens deck the user typed "Do a quality review in a
separate thread." (00:54:37): it started a run at once, the card went gray ("no longer needs you") with its buttons
still on it, and the message itself was on no card. Their second message (00:54:51) waited for that run, also on no
card. When the run ended (00:55:02) the board offered "check quality" again, so the card came back.

Covered here:
  - the user's own words (not a click on one of the thread's buttons) clear its buttons and its question;
  - a message sent while the thread runs is queued and is in what the page gets;
  - "check quality" is not offered again after a quality review passed for the same changes (at the run's end and
    on "complete");
  - the deck shows the user's waiting or running messages on the thread's newest card, and the card they wrote to is
    marked answered even when it had gone gray first, and stays in view.
Run:  python -I tests\\test_queued_message_and_card.py
"""
import http.client
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-queued-card-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import (agents, config, decider, decisions, payload, reviewgate, reviews, runs, store, summaries,
                   textrules, web)
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None
agents.agents_engine = lambda: "codex"

import test_index_ui as ui           # the page's code, run in node

WORK = TMP / "work"
WORK.mkdir()
QUALITY = {"label": "check quality", "text": "Independent quality review (12:38)", "review": "quality", "rec": False}
SIG = "pr:31a7eb64eafb71cdccca7d9acea815e77c5544b2"


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


def t167():
    """T167 as it stood at 00:54 on 13 Dec: goal reached, its quality review passed, the gate's card on it."""
    return {"id": "T167", "title": "board: watch CI", "goal": "watch CI", "cwd": str(WORK), "driver": "board",
            "status": "need", "run": "idle", "complete": True, "needs": "the goal looks reached: accept as done",
            "options": [dict(QUALITY)], "engine": "claude",
            "reviewOk": {"quality": {"work": "b6b9f3a3cd", "sig": SIG}}, "gateRounds": {"quality": 1}}


class SendWhileItRuns(unittest.TestCase):
    """POST /api/send as the page sends it, replaying 00:54:37 and 00:54:51."""

    @classmethod
    def setUpClass(cls):
        from http.server import ThreadingHTTPServer
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        from unittest.mock import patch
        self.enterContext(patch.dict(os.environ, BOARD_MOBILE_BEARER_TOKEN=config.SESSION))
        self.saved = runs.start_run
        self.started = []

        def start(tid, m):                    # what a run's start does to the state, without an agent
            with store.lock:
                m.update(state="running", startedAt=store.now())
                store.state["threads"][tid].update(run="running", status="working")
                store.procs[tid] = type("P", (), {"pid": 99999999})()
            self.started.append(m["id"])
        runs.start_run = start
        with store.lock:
            store.state["threads"]["T167"] = t167()
            store.state["messages"] = [m for m in store.state["messages"] if m["thread"] != "T167"]
            store.state["messages"].append({"id": "f867fa07d5", "thread": "T167", "text": "Independent quality review (12:38)",
                                            "at": stamp(3600), "state": "answered", "review": "quality",
                                            "answer": "VERDICT: ok\nMUST FIX: nothing", "answeredAt": stamp(3500)})

    def tearDown(self):
        runs.start_run = self.saved
        with store.lock:
            store.procs.pop("T167", None)
            store.state["threads"].pop("T167", None)
            store.state["messages"] = [m for m in store.state["messages"] if m["thread"] != "T167"]

    def send(self, text):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("POST", "/api/send", body=json.dumps({"thread": "T167", "text": text, "via": "typed", "by": "you"}),
                  headers={"Host": f"127.0.0.1:{config.PORT}", "Origin": f"http://127.0.0.1:{config.PORT}",
                           "Content-Type": "application/json", "Authorization": f"Bearer {config.SESSION}"})
        r = c.getresponse()
        out = (r.status, json.loads(r.read() or b"{}"))
        c.close()
        return out

    def test_the_users_own_words_take_the_card_away(self):
        text = "Do a quality review in a separate thread."
        st, j = self.send(text)
        self.assertEqual(st, 200, j)
        self.assertTrue(j.get("ok"), j)
        self.assertTrue(j.get("queued"), j)
        mid = j.get("id")
        self.assertTrue(mid, j)
        self.assertEqual((j["message"]["id"], j["message"]["thread"], j["message"]["text"]), (mid, "T167", text))
        self.assertEqual((j["thread"]["id"], j["thread"]["status"], j["thread"]["options"], j["thread"]["needs"]),
                         ("T167", "working", [], ""))
        t = store.state["threads"]["T167"]
        self.assertEqual(len(self.started), 1, "an idle thread starts the message at once")
        self.assertEqual(t["options"], [], "the card's buttons go: the user answered in their own words")
        self.assertEqual(t["needs"], "")
        self.assertEqual(t["status"], "working", "never a moment as needs you between the send and the run's start")

    def test_written_while_idle_the_thread_never_looks_like_it_needs_you(self):
        # 13 Dec replay in a browser: between the send and the run's start the deck drew one more gray copy of the card
        seen = []
        runs.start_run = lambda tid, m: seen.append(dict(store.state["threads"][tid]))
        self.send("Do a quality review in a separate thread.")
        self.assertEqual([(x["status"], x["options"]) for x in seen], [("working", [])])

    def test_a_settings_button_is_a_click_too(self):
        opt = {"label": "allow edits", "text": "Board settings: mode acceptEdits", "rec": False}
        store.state["threads"]["T167"]["options"] = [dict(QUALITY), opt]
        self.assertEqual(self.send(opt["text"])[0], 200)
        self.assertEqual(len(store.state["threads"]["T167"]["options"]), 2)

    def test_a_review_typed_by_the_user_keeps_the_thread_as_it_is(self):
        # a review runs in a thread of its own: this thread does not start working
        runs.start_run = lambda tid, m: self.started.append(m["id"])      # (it spawns the review thread)
        self.assertEqual(self.send("Independent security review please")[0], 200)
        self.assertEqual(store.state["threads"]["T167"]["status"], "need")

    def test_a_click_on_one_of_its_buttons_keeps_them_until_the_run_sets_new_ones(self):
        self.assertEqual(self.send(QUALITY["text"])[0], 200)
        self.assertEqual([o["label"] for o in store.state["threads"]["T167"]["options"]], ["check quality"])

    def test_a_second_message_while_it_runs_waits_and_the_page_gets_it(self):
        self.send("Do a quality review in a separate thread.")
        text = "Also, I just sent this message, but I don't see it anywhere in the queue."
        st, j = self.send(text)
        self.assertEqual(st, 200, j)
        self.assertTrue(j.get("ok"), j)
        self.assertTrue(j.get("queued"), j)
        mid = j.get("id")
        self.assertTrue(mid, j)
        self.assertEqual((j["message"]["id"], j["message"]["thread"], j["message"]["text"], j["message"]["state"]),
                         (mid, "T167", text, "queued"))
        self.assertEqual((j["thread"]["id"], j["thread"]["status"], j["thread"]["options"]),
                         ("T167", "working", []))
        self.assertEqual(len(self.started), 1, "it waits for the run; nothing else starts")
        with store.lock:
            page = payload.page_state(store.state)
        mine = [(m["text"][:5], m["state"]) for m in page["messages"] if m["thread"] == "T167" and not m.get("review")]
        self.assertEqual(mine, [("Do a ", "running"), ("Also,", "queued")])
        self.assertEqual(store.state["threads"]["T167"]["options"], [])


class NotOfferedAgain(unittest.TestCase):
    """"check quality" after a quality review passed for the same changes."""

    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {"T167": t167()}, "messages": [], "permissions": []})
        self._sig = reviewgate.signature
        self.measured = []

        def signature(tid, t):
            self.measured.append(tid)
            return self.sig
        reviewgate.signature = signature
        self.sig = SIG

    def tearDown(self):
        reviewgate.signature = self._sig

    def test_the_same_changes_still_pass(self):
        self.assertEqual(reviewgate.still_passed("T167", store.state["threads"]["T167"]), {"quality"})

    def test_changed_work_needs_the_review_again(self):
        self.sig = "pr:another-head"
        self.assertEqual(reviewgate.still_passed("T167", store.state["threads"]["T167"]), set())

    def test_nothing_is_measured_without_a_passed_review(self):
        self.assertEqual(reviewgate.still_passed("T1", {"id": "T1"}), set())
        self.assertEqual(self.measured, [], "no git or gh for a thread whose review never passed")

    def test_the_run_end_buttons_leave_out_a_passed_review(self):
        summ = {"goal_reached": "yes", "checkpoint": "quality", "needs": "nothing"}
        t = store.state["threads"]["T167"]
        self.assertEqual(reviews.review_kinds("T167", t, summ), ["quality"])
        self.assertEqual(reviews.review_kinds("T167", t, summ, reviewgate.still_passed("T167", t)), [])


class OnComplete(unittest.TestCase):
    """The decision engine's "complete" keeps the agent's own buttons and adds "check quality" only when no quality
    review passed for this work."""

    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        decisions._engine_busy.clear()
        runs.start_run = lambda tid, msg: None
        summaries.summarize = lambda msg: None
        decider.ENGINE = lambda prompt, cwd: ("DECISION: complete\nREASON: merged and green, nothing left",
                                              {"secs": 0.1, "usage": {"input_tokens": 1}})
        config.SLEEP = lambda s: None
        self._diff_of = reviewgate.diff_of
        reviewgate.diff_of = lambda cwd: {"files": 5, "lines": 231, "paths": ["board/queue.py"], "added": "", "sig": SIG}
        t = t167()
        t["reviewOk"] = {}
        store.state["threads"]["T167"] = t

    def tearDown(self):
        reviewgate.diff_of = self._diff_of

    def run_answer(self, mid):
        m = {"id": mid, "thread": "T167", "text": "go", "at": stamp(60), "state": "answered", "startedAt": stamp(60),
             "answeredAt": stamp(), "answer": "Asked the orchestrator for a review thread; tests pass.\nDONE: asked\nLEFT: nothing\n"
                                              "NEEDS YOU: nothing\nGOAL REACHED: yes"}
        store.state["messages"].append(m)
        store.state["threads"]["T167"]["deciding"] = True
        return m, decisions.decide_next("T167", m, textrules.parse_summary(m["answer"]))

    def labels(self):
        return [o.get("label") for o in store.state["threads"]["T167"].get("options") or []]

    def test_after_a_passed_review_a_run_that_changed_nothing_completes_without_check_quality(self):
        t = store.state["threads"]["T167"]
        t["reviewOk"] = {"quality": {"work": "b6b9f3a3cd", "sig": SIG}}
        _m, kind = self.run_answer("0132bd1dfc")
        self.assertEqual(kind, "complete")
        self.assertNotIn("check quality", self.labels())

    def test_without_a_passed_review_check_quality_is_offered(self):
        # medium work with no passed review: the gate runs the review itself; the button is for small work
        reviewgate.diff_of = lambda cwd: {"files": 1, "lines": 10, "paths": ["x.py"], "added": "", "sig": "s1"}
        _m, kind = self.run_answer("m1")
        self.assertEqual(kind, "complete")
        self.assertIn("check quality", self.labels())


@unittest.skipUnless(ui.NODE, "node is not installed")
class OnTheDeck(unittest.TestCase):
    """The screens deck's own code, run in node."""
    def mine(self, messages):
        js = "\n".join([ui.func("principalLabel"), ui.const("sender"), ui.const("scrMineSt"), ui.const("scrMine"), ui.const("scrMineHtml")])
        return ui.run(js + f"\nS.messages={json.dumps(messages)};"
                      "const ms=scrMine('T167'); console.log(JSON.stringify({ids:ms.map(m=>m.id), html:scrMineHtml(ms)}));")

    def test_waiting_and_running_messages_are_on_the_card(self):
        got = self.mine([
            {"principal": "user", "id": "a", "thread": "T167", "text": "Do a quality review in a separate thread.", "state": "running", "at": stamp()},
            {"principal": "user", "id": "b", "thread": "T167", "text": "Also, I just sent this message", "state": "queued", "at": stamp()},
            {"principal": "user", "id": "c", "thread": "T167", "text": "old", "state": "answered", "at": stamp()},
            {"id": "d", "thread": "T167", "text": "Orchestrator: go on", "state": "queued", "by_orch": True, "at": stamp()},
            {"principal": "user", "id": "e", "thread": "T167", "text": "Independent quality review", "state": "running", "review": "quality", "at": stamp()},
            {"principal": "user", "id": "f", "thread": "T9", "text": "another thread", "state": "queued", "at": stamp()},
            {"principal": "user", "id": "g", "thread": "T167", "text": "steered", "state": "steered", "at": stamp()},
            {"principal": "user", "id": "h", "thread": "T167", "text": "steered and replied", "state": "steered", "reply": "ok", "at": stamp()}])
        self.assertEqual(got["ids"], ["a", "b", "g"])
        self.assertIn("running now", got["html"])
        self.assertIn("waits for the current run", got["html"])
        self.assertIn("sent into the running turn", got["html"])
        self.assertIn('class="scr-mine"', got["html"])

    def test_written_in_the_box_the_card_stays_in_view(self):
        # the deck moves on after a click; past the last card it goes back to the orchestrator's chat, where a message
        # to this thread shows nowhere: words written in the box keep the card (with the message on it) in view
        js = (ui.func("scrMark") + ui.func("scrWritten") +
              "\nlet view='screens'; const scrDone=new Map(); let scrPin=null, moved=0;"
              "const scrRender=()=>{}, scrIndex=()=>0, scrNext=()=>-1, scrGo=()=>{ moved++; };"
              "let scrList=[{key:'T167|m:a',tid:'T167',kind:'ask',state:'open'}];"
              "const realST=setTimeout; globalThis.setTimeout=(f)=>f();"
              "scrWritten('T167','Do a quality review'); const wrote=moved;"
              "console.log(JSON.stringify([wrote,scrDone.get('T167|m:a').said]));")
        self.assertEqual(ui.run(js), [0, "Do a quality review"])

    def test_nothing_waits_nothing_is_drawn(self):
        self.assertEqual(self.mine([{"principal": "user", "id": "c", "thread": "T167", "text": "x", "state": "answered", "at": stamp()}])["html"], "")

    def test_the_card_shows_them_outside_its_gray_part(self):
        html = ui.func("scrHtml")
        self.assertIn("+scrMineHtml(mine||[])", html)
        scroll = html.index('class="scr-scroll"')
        closes = html.index("+`</div>`", scroll)            # the gray part (.scr-scroll) ends here
        self.assertGreater(html.index("scrMineHtml(mine"), closes)
        self.assertIn(".scr.answered .scr-scroll,.scr.gone .scr-scroll{opacity:.7}", ui.CSS + (HERE / "static" / "board.css").read_text(encoding="utf-8"))

    def test_the_card_written_to_is_marked_even_when_it_went_gray_first(self):
        js = (ui.func("scrWritten") + "\nlet view='screens'; const marked=[]; const scrMark=(s,k,t)=>marked.push([s.key,k,t]);"
              "let scrList=[{key:'T167|m:old',tid:'T167',kind:'ask',state:'gone'},{key:'ORCH|x',tid:'ORCH',kind:'ask',state:'open',head:true}];"
              "scrWritten('T167','Do a quality review'); console.log(JSON.stringify(marked));")
        self.assertEqual(ui.run(js), [["T167|m:old", -1, "Do a quality review"]])

    def test_an_open_card_is_still_the_one_marked(self):
        js = (ui.func("scrWritten") + "\nlet view='screens'; const marked=[]; const scrMark=(s,k,t)=>marked.push(s.key);"
              "let scrList=[{key:'T167|m:new',tid:'T167',kind:'ask',state:'open'},{key:'T167|m:old',tid:'T167',kind:'ask',state:'gone'}];"
              "scrWritten('T167','x'); console.log(JSON.stringify(marked));")
        self.assertEqual(ui.run(js), ["T167|m:new"])


if __name__ == "__main__":
    unittest.main()
