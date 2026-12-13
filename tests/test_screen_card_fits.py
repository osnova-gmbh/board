"""The orchestrator's screen card fits the screen: at phone width (390 px) and at desktop width (1440 px) its title and
every button sit inside the page's right edge.
13 Dec: a screenshot taken with a 390 px headless window looked as if the card ran past the edge. Chrome draws no
headless window narrower than about 500 px and crops it; drawn in a real 390 px viewport (a frame of that width,
tests/page_replay.py) the card fits. This test keeps it that way, on the page as it is, with a long title, long
buttons and long text in the card.
Run:  python -I tests\\test_screen_card_fits.py
"""
import os
import pathlib
import sys
import tempfile
import time
import unittest

os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-card-fits-")
HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
import page_replay  # noqa: E402


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


LONG = ("Allow the live board folder update, then restart; Hetzner deletion choice for s-w1e3ab9c6 and "
        "s-c30bcb85d, both idle since Thursday")
ANSWER = ("Two threads are ready to accept as done: T172 and T286.\n\n"
          "`C:/ai/_experiments/board/.worktrees/a-very-long-worktree-name-without-any-break-in-it/board/rounds.py`\n\n"
          "DONE: reviewed the open threads\nLEFT: nothing\nNEEDS YOU: " + LONG + "\nGOAL REACHED: no\nCHECKPOINT: none\n"
          "OPTION: Update and restart the board now | Update the live board folder to main and restart the board.\n"
          "OPTION: Delete the idle Ubuntu factory worker | Yes: delete Hetzner server s-w1e3ab9c6; keep s-c30bcb85d.\n"
          "OPTION: Keep both servers running for now | Keep both Hetzner servers; ask again next week.")


def state():
    return {"threads": {"ORCH": {"id": "ORCH", "title": "orchestrator", "status": "need", "run": "idle",
                                 "updated": stamp(60), "needs": LONG, "options": [
                                     {"label": "Update and restart the board now", "text": "Update and restart.", "rec": True},
                                     {"label": "Delete the idle Ubuntu factory worker", "text": "Delete it.", "rec": False},
                                     {"label": "Keep both servers running for now", "text": "Keep both.", "rec": False}],
                                 "cwd": os.environ["BOARD_DATA"]},
                        "T1": {"id": "T1", "title": "a thread that needs you", "status": "need", "run": "idle",
                               "updated": stamp(120), "needs": "pick a name", "options": [], "cwd": os.environ["BOARD_DATA"]}},
            "messages": [{"id": "m1", "thread": "ORCH", "text": "review the threads", "state": "answered",
                          "at": stamp(300), "answeredAt": stamp(60), "answer": ANSWER,
                          "summary": "Title: Two threads ready to accept as done, with a long tail to wrap on a phone\n"
                                     + LONG}],
            "permissions": []}


@unittest.skipUnless(page_replay.BROWSER, "no Chrome or Edge on this machine")
class CardFits(unittest.TestCase):
    def check(self, width):
        got = page_replay.card_fit(state(), width)
        if not got:
            self.skipTest("the browser on this machine gave no page at all: it does not run headless here")
        self.assertLessEqual(got["W"], width, got)           # the page's own viewport is the frame's width
        self.assertIsNotNone(got["card"], got)
        self.assertIsNotNone(got["title"], got)
        self.assertTrue(got["buttons"], got)
        for name, (left, right) in [("card", got["card"]), ("title", got["title"]),
                                    *(("button", b) for b in got["buttons"])]:
            self.assertGreaterEqual(left, 0, (name, got))
            self.assertLessEqual(right, got["W"], (name, got))

    def test_phone_width(self):
        self.check(390)

    def test_desktop_width(self):
        self.check(1440)


if __name__ == "__main__":
    unittest.main()
