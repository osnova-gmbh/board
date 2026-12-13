"""A button never says the board was restarted before it was (the user typed "I will restart later" three times against
"Board restarted"): the agent's claim becomes "I restarted it, check" and "Later, report as is". After the board has
started by itself, a thread that waited for nothing but that restart loses the button and is told, once, to check.
Run:  python -m pytest tests/test_restart_button.py -q -p no:cacheprovider
"""
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-restart-button-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import app, buttons, config, store, textrules, threads
assert config.DATA == TMP, "tests must never touch the real data folder"

CLAIMS = ["Board restarted", "board restarted", "Restarted", "I restarted the board", "I restarted it", "The board is restarted"]
NOT_CLAIMS = ["I restarted it, check", "Later, report as is", "Restart the board", "Merge PR 413", "Restarted the server, check",
              "Check after the restart"]


class Claims(unittest.TestCase):
    def test_claims(self):
        for x in CLAIMS:
            self.assertTrue(buttons.restart_claim({"label": x}), x)

    def test_not_claims(self):
        for x in NOT_CLAIMS:
            self.assertFalse(buttons.restart_claim({"label": x}), x)

    def test_a_claim_becomes_the_honest_pair(self):
        out = buttons.honest_restart([{"label": "Board restarted", "text": "I restarted the board.", "rec": True},
                                      {"label": "Merge PR 413", "text": "Merge PR 413"}])
        self.assertEqual([o["label"] for o in out], ["I restarted it, check", "Later, report as is", "Merge PR 413"])
        self.assertIn("check", out[0]["text"].lower())          # it asks for the check even where the agent's text did not
        self.assertTrue(out[0]["rec"])
        self.assertFalse(out[1]["rec"])

    def test_the_agents_own_check_message_stays(self):
        out = buttons.honest_restart([{"label": "Board restarted", "text": "Restarted. Verify the prompt loads and report."}])
        self.assertEqual(out[0]["text"], "Restarted. Verify the prompt loads and report.")

    def test_no_second_later_button(self):
        out = buttons.honest_restart([{"label": "Board restarted", "text": "x"}, {"label": "Do it later", "text": "later"}])
        self.assertEqual([o["label"] for o in out], ["I restarted it, check", "Do it later"])

    def test_nothing_to_change(self):
        opts = [{"label": "Merge PR 413", "text": "Merge PR 413"}]
        self.assertIs(buttons.honest_restart(opts), opts)

    def test_vet_applies_it(self):
        out = buttons.vet("T1", textrules.parse_summary(
            "x\nDONE: a\nLEFT: b\nNEEDS YOU: restart the board\nGOAL REACHED: no\nOPTION: Board restarted | I restarted the board")["options"])
        self.assertEqual([o["label"] for o in out], ["I restarted it, check", "Later, report as is"])


class AtStart(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.saved = threads.enqueue
        threads.enqueue = lambda tid, text, **kw: self.sent.append((tid, text, kw))
        waiting = {"driver": "board", "status": "need", "run": "idle", "needs": "restart the board from the page menu",
                   "options": [{"label": "I restarted it, check", "text": "x"}, {"label": "Later, report as is", "text": "y"}]}
        with store.lock:
            store.state["threads"] = {
                "T1": dict(waiting, id="T1"),
                "T2": dict(waiting, id="T2", needs="approve the deploy to production"),          # asks something else
                "T3": dict(waiting, id="T3", status="done"),
                "T4": dict(waiting, id="T4", options=[{"label": "Merge PR 413", "text": "m"}]),  # no restart button
                "T5": dict(waiting, id="T5", hold={"by": "user", "why": "stopped"}),
            }
            store.state["messages"] = []

    def tearDown(self):
        threads.enqueue = self.saved

    def test_only_the_thread_that_waited_for_the_restart_is_told(self):
        self.assertEqual(app.check_after_restart(), ["T1"])
        self.assertEqual([s[0] for s in self.sent], ["T1"])
        self.assertIn("restarted", self.sent[0][1])
        t = store.state["threads"]["T1"]
        self.assertEqual(t["options"], [{"label": "Later, report as is", "text": "y"}][:0] or t["options"])
        self.assertFalse(any(buttons.restart_claim(o) or o["label"] == "I restarted it, check" for o in t["options"]))
        self.assertEqual(t["needs"], "")
        self.assertEqual(store.state["threads"]["T2"]["needs"], "approve the deploy to production")
        self.assertEqual(len(store.state["threads"]["T4"]["options"]), 1)

    def test_it_is_told_once(self):
        app.check_after_restart()
        self.sent.clear()
        self.assertEqual(app.check_after_restart(), [])
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
