"""T455 (13 Dec): the user's restart from the page menu was refused with "not now: a card is waiting". A restart is
always possible: cards, open questions, steps being decided and their buttons are in the state and come back after it.

The restart here is a real one for the state: state.json is written, and a fresh Python process loads the board's
store from it (as the new board process does), takes up what was being decided, and says what it has.
Run:  python -I tests/test_restart_never_blocked.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent

AFTER_START = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from unittest import mock
from board import store, steps, decisions, app
st = json.loads(json.dumps(store.state))                 # what the new board loaded, before anything took it up
resumed = []
with mock.patch.object(steps, "decide_async", resumed.append):
    steps.resume()                                       # app.main's call: steps being decided are decided again
with mock.patch.object(decisions, "redecide_waiting", lambda why, only=(): list(only)):
    redecided = app.redecide_cut_off()                   # app.main's call: threads being decided are decided again
print(json.dumps({"state": st, "resumed": resumed, "redecided": redecided}))
"""


class AWaitingCardSurvivesARestart(unittest.TestCase):
    def setUp(self):
        self.data = pathlib.Path(tempfile.mkdtemp(prefix="board-t455-"))
        log = self.data / "run.log"
        log.write_text("", encoding="utf-8")
        buttons = [{"label": "go on", "text": "Go on.", "rec": True}, {"label": "stop", "text": "Stop here."}]
        self.before = {
            "threads": {
                # a run still going (its process outlives the board: here the test's own) with a card waiting on it
                "T1": {"id": "T1", "title": "t1", "goal": "g", "cwd": str(self.data), "driver": "board", "status": "working",
                       "run": "running", "pid": os.getpid(), "log": str(log), "runId": "r1", "options": buttons},
                # a thread whose next step the orchestrator was deciding when the restart came
                "T2": {"id": "T2", "title": "t2", "goal": "g", "cwd": str(self.data), "driver": "board", "status": "working",
                       "run": "idle", "deciding": True, "asked": "Which branch?", "options": buttons},
            },
            "messages": [
                {"id": "m1", "thread": "T1", "text": "do it", "at": "2026-12-13T10:00:00Z", "state": "running"},
                {"id": "m2", "thread": "T2", "text": "do it", "at": "2026-12-13T10:00:00Z", "state": "answered",
                 "answer": "Done.\nLEFT: nothing"},
            ],
            "permissions": [
                {"id": "p1", "thread": "T1", "run": "r1", "state": "waiting", "tool": "Bash", "command": "git push"},
                {"id": "p2", "thread": "T1", "run": "r1", "state": "deciding", "tool": "Bash", "command": "npm test"},
            ],
        }
        (self.data / "state.json").write_text(json.dumps(self.before), encoding="utf-8")

    def restart(self):
        env = dict(os.environ, BOARD_DATA=str(self.data), BOARD_SELF_UPDATE="0")
        out = subprocess.run([sys.executable, "-I", "-c", AFTER_START, str(HERE)], env=env, cwd=str(self.data),
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-3000:])
        return json.loads(out.stdout.strip().splitlines()[-1])

    def test_the_notes_say_it_comes_back_and_nothing_refuses(self):
        env = dict(os.environ, BOARD_DATA=str(self.data), BOARD_SELF_UPDATE="0")
        code = ("import json,sys; sys.path.insert(0, sys.argv[1]); from board import runs, selfupdate; "
                "print(json.dumps({'notes': runs.restart_notes(), 'busy': selfupdate.busy()}))")
        out = subprocess.run([sys.executable, "-I", "-c", code, str(HERE)], env=env, cwd=str(self.data),
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-3000:])
        got = json.loads(out.stdout.strip().splitlines()[-1])
        # store's load already took T2's "deciding" into redecideAtStart; the cards are what waits
        self.assertIn("2 cards are waiting; they come back after the restart", got["notes"])
        self.assertEqual(got["busy"], [])

    def test_cards_buttons_and_decisions_come_back_as_they_were(self):
        got = self.restart()
        st = got["state"]
        cards = {p["id"]: p for p in st["permissions"]}
        self.assertEqual(cards["p1"], self.before["permissions"][0])          # the waiting card, exactly as it was
        self.assertEqual(cards["p2"]["state"], "deciding")                   # the step being decided...
        self.assertEqual(got["resumed"], ["p2"])                             # ...is decided again, not lost
        self.assertEqual(st["threads"]["T1"]["run"], "running")              # its run is re-attached
        for tid in ("T1", "T2"):                                             # the buttons are untouched
            self.assertEqual(st["threads"][tid]["options"], self.before["threads"][tid]["options"])
        self.assertTrue(st["threads"]["T2"].get("redecideAtStart"))          # the decision in progress...
        self.assertEqual(st["threads"]["T2"]["needs"], "Which branch?")      # (what it asked stands meanwhile)
        self.assertEqual(got["redecided"], ["T2"])                           # ...is decided again at start


if __name__ == "__main__":
    unittest.main()
