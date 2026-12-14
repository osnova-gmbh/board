"""A question the orchestrator asks stays until it is answered, in the chat and in screen mode.

13 Dec, ~18:30 local, the user: "The orchestrator shouldn't just gulp up and delete screens that I haven't answered yet.
I should be able to scroll through them." The orchestrator's answer ended with the option "Close the 42 threads | Close
these threads as done: T114, T116, ..." and the need "Click to close the 42 checked threads as done". The user saw that
screen for about five seconds, then it was gone. The decision log says why: orch.drop_closing took the button off the
orchestrator's row (six times, each time the answer came again), because a message to the orchestrator cannot close a
thread; and each newer answer replaced the row's one set of buttons, so an earlier unanswered question had no screen.
Now: a button that names threads is kept and marked with those still open ("closes"); the click closes them as the
user's own accept (POST /api/close-many) and sends nothing to the orchestrator; and every earlier answer that still has an
open button is a screen of its own, after the newer ones come.
This replays that sequence on the board's own code: the answer, the rule at the end of the run, the newer answer, the
page's deck, the click.
Run:  python -I tests\\test_orch_questions_stay.py
"""
import html as _html
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-orch-questions-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, orch, payload, store, web
import page_replay

assert config.DATA == TMP, "tests must never touch the real data folder"

CLOSE_LABEL = "Close the 42 threads"
IDS = ["T114", "T116", "T117"]
CLOSE_TEXT = "Close these threads as done: " + ", ".join([*IDS, "T120", "T130", "T999"])


class FakeRequest(web.H):
    def __init__(self, path, body, cookie=True, agent=""):
        raw = json.dumps(body).encode()
        self.path, self.rfile = path, io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}"}
        if cookie:
            self.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        self._who = agent
        self.out = None

    def _agent(self):
        return self._who

    def _agent_refused(self, who, what):
        pass

    def _refuse(self, code, why):
        self.out = (code, {"error": why})

    def _json(self, code, obj):
        self.out = (code, obj)


def post(path, body, **kw):
    r = FakeRequest(path, body, **kw)
    r.do_POST()
    return r.out


def at(minute):
    return f"2026-12-13T17:{minute:02d}:00Z"


def thread(tid, **kw):
    return {"id": tid, "title": tid + " work", "driver": "board", "cwd": str(TMP), "status": "need", "run": "idle",
            "complete": True, "needs": "", "options": [], "updated": at(10), **kw}


def answer(mid, minute, title, summary):
    return {"id": mid, "thread": "ORCH", "text": "q", "at": at(minute), "startedAt": at(minute), "answeredAt": at(minute),
            "state": "answered", "answer": f"{title}\nDONE: x\nNEEDS YOU: y", "title": title, "subtitle": "a question for you",
            "summary": summary}


class Base(unittest.TestCase):
    def setUp(self):
        (TMP / "decisions.jsonl").unlink(missing_ok=True)
        store.state.clear()
        store.state.update({"threads": {"ORCH": thread("ORCH", complete=False, status="need"),
                                        **{i: thread(i) for i in IDS}, "T120": thread("T120", run="running"),
                                        "T130": thread("T130", status="done")},
                            "messages": [], "permissions": []})
        store.procs.clear()
        self.addCleanup(setattr, store, "save_and_push", store.save_and_push)
        store.save_and_push = lambda: None
        self.o = store.state["threads"]["ORCH"]

    def first_answer(self):
        """The orchestrator's answer with the close button, and what the board does at the end of its run."""
        store.state["messages"].append(answer("a1", 20, "42 of 43 threads are ready to close", "The 42 are verified: every pull request is merged."))
        self.o["needs"] = "Click to close the 42 checked threads as done"
        self.o["options"] = [{"label": CLOSE_LABEL, "text": CLOSE_TEXT, "rec": True}, {"label": "Publish", "text": "Publish the notes."}]
        orch.drop_closing(self.o)                  # runs.py, at the end of an ORCH run
        store.keep_orch_buttons()

    def second_answer(self):
        """A newer answer about something else: the row's buttons are replaced, as every new answer does."""
        store.state["messages"].append(answer("a2", 24, "Main is red: two changes clash", "A test expects the wrong signature."))
        self.o["needs"] = "Build the five states, or keep only the catalogue"
        self.o["options"] = [{"label": "Build the five states", "text": "Build the five states."}, {"label": "Keep the catalogue", "text": "Keep only the catalogue."}]
        orch.drop_closing(self.o)
        store.keep_orch_buttons()


class Replay(Base):
    """The sequence of 13 Dec, step by step."""

    def test_the_close_button_stays_and_names_the_threads_still_open(self):
        self.first_answer()
        labels = [x["label"] for x in self.o["options"]]
        self.assertEqual(labels, [CLOSE_LABEL, "Publish"], "it was taken off the row: the user saw the screen for five seconds")
        close = self.o["options"][0]
        self.assertEqual(close["closes"], [*IDS, "T120"], "the threads still open: not the finished one, not the one that does not exist")
        decisions = (TMP / "decisions.jsonl").read_text(encoding="utf-8") if (TMP / "decisions.jsonl").exists() else ""
        self.assertNotIn("button-dropped", decisions)

    def test_a_close_button_that_names_no_open_thread_can_do_nothing(self):
        self.o["options"] = [{"label": "Close them", "text": "Close the finished threads."}, {"label": "Close done", "text": "Close T130: done."}]
        self.assertEqual(orch.drop_closing(self.o), ["Close them", "Close done"])
        self.assertEqual(self.o["options"], [])

    def test_a_newer_answer_does_not_take_the_earlier_question_away(self):
        self.first_answer()
        self.second_answer()
        self.assertEqual([x["label"] for x in self.o["options"]], ["Build the five states", "Keep the catalogue"], "the row shows the latest answer's")
        first = next(m for m in store.state["messages"] if m["id"] == "a1")
        self.assertEqual([x["label"] for x in first["options"]], [CLOSE_LABEL, "Publish"], "the earlier answer keeps its own")
        self.assertEqual(first["options"][0]["closes"], [*IDS, "T120"])

    def test_the_click_closes_what_can_be_closed_as_the_users_own_accept(self):
        self.first_answer()
        code, out = post("/api/close-many", {"threads": self.o["options"][0]["closes"]})
        self.assertEqual(code, 200)
        self.assertEqual(out["closed"], IDS)
        self.assertEqual(list(out["left"]), ["T120"], "a run in progress is left alone, and said")
        self.assertEqual([store.state["threads"][i]["status"] for i in IDS], ["done"] * 3)
        self.assertEqual(store.state["threads"]["T120"]["status"], "need")
        self.assertEqual([m for m in store.state["messages"] if m["thread"] != "ORCH"], [], "nothing is sent to any agent")
        self.assertFalse(any(m.get("state") == "queued" for m in store.state["messages"]), "nor to the orchestrator")
        again = post("/api/close-many", {"threads": IDS})
        self.assertEqual((again[0], again[1]["closed"]), (200, IDS), "pressing it twice changes nothing")

    def test_only_the_user_closes_threads(self):
        code, _out = post("/api/close-many", {"threads": ["T114"]}, cookie=False, agent="ORCH")
        self.assertNotEqual(code, 200)
        self.assertEqual(store.state["threads"]["T114"]["status"], "need")
        code, _out = post("/api/close-many", {"threads": "T114"})
        self.assertEqual(code, 400)
        code, _out = post("/api/close-many", {"threads": []})
        self.assertEqual(code, 400)
        code, out = post("/api/close-many", {"threads": ["ORCH", "T9999"]})
        self.assertEqual((code, out["closed"], sorted(out["left"])), (200, [], ["ORCH", "T9999"]))


# in the page's own scope: the deck's cards, and a click on the close button with the requests the page makes recorded
PROBE = """
setTimeout(()=>{ try{
  const calls=[]; const realFetch=window.fetch; window.fetch=(u,o)=>{ calls.push([String(u),o&&o.body||""]); return realFetch(u,o); };
  const cards=()=>[...document.querySelectorAll("#scr-feed section[data-key]:not(.end)")].map(c=>({key:c.dataset.key, slot:c.dataset.tid,
    title:(c.querySelector(".scr-h")||{}).textContent, buttons:[...c.querySelectorAll(".scr-b")].map(b=>b.textContent.trim()), tag:(c.querySelector(".scr-n")||{}).textContent, cls:c.className, note:(c.querySelector(".scr-note")||{}).textContent||""}));
  const out={cards:cards(), pos:(document.getElementById("scr-pos")||{}).textContent};
  const q=[...document.querySelectorAll("#scr-feed section")].find(c=>/earlier/.test(c.textContent));
  const btn=q&&[...q.querySelectorAll(".scr-b")].find(b=>/Close the 42/.test(b.textContent));
  out.found=!!btn; if(btn) btn.click();
  setTimeout(()=>{ out.calls=calls; document.title="Q"+JSON.stringify(out); },600);
}catch(e){ document.title="E"+e+e.stack; } },3500);
"""


def deck(st):
    """The screens of this state, drawn by the real page: {"cards", "pos", "found", "calls"}; None when the browser here
    does not run headless."""
    if not page_replay.BROWSER:
        return None
    page = payload.page_state(st)
    root = HERE
    html = (root / "static" / "index.html").read_text(encoding="utf-8")
    js = (root / "static" / "board.js").read_text(encoding="utf-8")
    css = (root / "static" / "board.css").as_uri()
    html = html.replace('href="/static/board.css"', f'href="{css}"')
    data = json.dumps(page).replace("</", "<\\/")
    end = js.rstrip().rfind("})();")
    js = js[:end] + PROBE + js[end:]
    html = html.replace('<script src="/static/board.js"></script>',
                        page_replay.STUB % data + "<script>try{localStorage.setItem('board.view','screens');}catch(e){}</script><script>"
                        + js.replace("</script>", "<\\/script>") + "</script>")
    with tempfile.TemporaryDirectory(prefix="board-orch-deck-") as d:
        f = pathlib.Path(d) / "page.html"
        f.write_text(html, encoding="utf-8")
        r = subprocess.run([page_replay.BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", *page_replay.NO_SANDBOX,
                            "--allow-file-access-from-files", f"--user-data-dir={pathlib.Path(d) / 'p'}",
                            "--virtual-time-budget=9000", "--window-size=700,900", "--dump-dom", f.as_uri()],
                           capture_output=True, text=True, encoding="utf-8", timeout=180)
    m = re.search(r"<title>(.*?)</title>", r.stdout, re.S)
    title = _html.unescape(m.group(1)) if m else ""
    if os.name != "nt" and "<html" not in r.stdout:
        return None
    assert title.startswith("Q"), title or r.stdout[-400:] + r.stderr[-400:]
    return json.loads(title[1:])


class TheDeckKeepsTheQuestion(Base):
    def test_the_earlier_question_is_a_screen_of_its_own_with_its_button_and_the_click_closes(self):
        self.first_answer()
        self.second_answer()
        got = deck(store.state)
        if got is None:
            self.skipTest("the browser here does not run headless")
        cards = got["cards"]
        orch_cards = [c for c in cards if c["slot"].startswith("ORCH")]
        self.assertEqual(len(orch_cards), 2, got)
        latest, earlier = orch_cards
        self.assertEqual(latest["title"], "Main is red: two changes clash")
        self.assertIn("Build the five states", latest["buttons"])
        self.assertEqual(earlier["title"], "42 of 43 threads are ready to close", "the answer that was replaced is still there")
        self.assertIn(CLOSE_LABEL, earlier["buttons"])
        self.assertIn("earlier", earlier["tag"])
        self.assertTrue(got["found"], got)
        closing = [c for c in got["calls"] if c[0].endswith("/api/close-many")]
        self.assertEqual(len(closing), 1, got["calls"])
        self.assertEqual(json.loads(closing[0][1])["threads"], [*IDS, "T120"])
        self.assertFalse([c for c in got["calls"] if c[0].endswith("/api/send")], "nothing goes to the orchestrator")


class EveryAnswerKeepsItsOwnButtons(Base):
    """13 Dec, of 16 answers between 17:00 and 18:40Z seven had no buttons stored although their text offered them: the row has
    one set of buttons, copied onto the latest answer only while the orchestrator rested."""

    def answer_with_options(self, mid, minute, options):
        text = "\n".join(f"OPTION: {lb} | {tx}" for lb, tx in options)
        m = answer(mid, minute, "Title " + mid, "summary " + mid)
        m["answer"] = f"Title {mid}\nDONE: x\nNEEDS YOU: choose\n{text}"
        return m

    def test_an_answer_with_none_stored_gets_the_ones_its_text_offers(self):
        lost = self.answer_with_options("a1", 20, [("Use a Git tag", "T420: tag it."), (CLOSE_LABEL, CLOSE_TEXT)])
        kept = self.answer_with_options("a2", 24, [("Build", "Build the five states.")])
        kept["options"] = [{"label": "Build", "text": "Build the five states."}]
        store.state["messages"] += [lost, kept]
        orch.fill_answer_options()
        self.assertEqual([x["label"] for x in lost["options"]], ["Use a Git tag", CLOSE_LABEL])
        self.assertEqual(lost["options"][1]["closes"], [*IDS, "T120"])
        self.assertEqual([x["label"] for x in kept["options"]], ["Build"], "what was stored stays")
        orch.fill_answer_options()
        self.assertEqual(len(lost["options"]), 2, "once")

    def test_housekeeping_does_it_on_every_save(self):
        lost = self.answer_with_options("a1", 20, [("Use a Git tag", "T420: tag it.")])
        store.state["messages"].append(lost)
        store.housekeeping()
        self.assertEqual([x["label"] for x in lost["options"]], ["Use a Git tag"])

    def test_the_orchestrators_answers_get_no_review_buttons(self):
        from board import reviews
        self.assertEqual(reviews.review_kinds("ORCH", self.o, {"checkpoint": "release", "needs": "merge the PR", "goal_reached": "yes"}), [])


class TheTimeShowsOnHoverOnly(unittest.TestCase):
    def test_24_hour_once_on_hover(self):
        js = (HERE / "static" / "board.js").read_text(encoding="utf-8")
        self.assertIn('toLocaleTimeString("en-GB",{hour:"2-digit",minute:"2-digit",hourCycle:"h23"})', js)
        for who in ('<span class="who">you · ${esc(hm(m.at))}', '"you"} · ${esc(hm(m.at))}', 'verb)} · ${esc(hm(m.at))}', '"answered "+hm(m.answeredAt)'):
            self.assertNotIn(who, js, "the time is not in the header or the status line: once, on hover")
        self.assertIn('<div class="message user" title="${esc(hm(m.at))}', js)
        self.assertIn('<div class="message orch" title="${esc(hm(m.at))}"', js)
        self.assertIn('<div class="message" data-mid="${esc(m.id)}" title="${esc(hm(m.answeredAt||m.at))}">', js, "orchestrator and agent answers too")


class TheDeckSplitsQuestionsAndKeepsHistory(Base):
    def test_a_question_about_one_thread_is_its_own_screen_and_answered_ones_stay_as_history(self):
        a1 = answer("a1", 24, "Pick one", "Two things to pick.")
        a1["options"] = [{"label": "Do T114", "text": "Send T114: go on."}, {"label": "Do the rest", "text": "Do the rest now."}]
        a2 = answer("a2", 22, "Nothing to pick", "Only news.")
        a2["options"] = []
        a3 = answer("a3", 18, "Chosen", "You chose.")
        a3["options"] = [{"label": "Keep it", "text": "Keep the limit."}]
        store.state["messages"] += [a1, a2, a3, {"id": "u1", "thread": "ORCH", "text": "Keep the limit.", "at": at(19), "state": "answered", "answer": None}]
        self.o["options"] = [{"label": "Do T114", "text": "Send T114: go on."}, {"label": "Do the rest", "text": "Do the rest now."}]
        got = deck(store.state)
        if got is None:
            self.skipTest("the browser here does not run headless")
        orch_cards = {c["slot"]: c for c in got["cards"] if c["slot"].startswith("ORCH")}
        self.assertIn("ORCH#g:a1:T114", orch_cards, "the question about T114 has a screen of its own")
        self.assertEqual(orch_cards["ORCH#g:a1:T114"]["buttons"], ["Do T114"])
        self.assertNotIn("Do T114", orch_cards["ORCH"]["buttons"], "the orchestrator's own card has only its own")
        self.assertIn("Do the rest", orch_cards["ORCH"]["buttons"])
        past = [c for c in got["cards"] if "past" in c["cls"]]
        self.assertEqual({c["title"] for c in past}, {"Nothing to pick", "Chosen"}, "answered and button-less answers stay: scrolling back through them")
        chosen = next(c for c in past if c["title"] == "Chosen")
        self.assertIn("you chose: Keep it", chosen["note"])
        order = [c["slot"] for c in got["cards"]]
        self.assertLess(max(order.index(k) for k in orch_cards if k != "ORCH" and "past" not in orch_cards[k]["cls"]),
                        min(order.index(c["slot"]) for c in past), "the history comes after the screens that wait for you")


if __name__ == "__main__":
    unittest.main()
