"""BOARD_FLEET_MODE=1 starts no automatic review thread; a review a person asked for still runs its normal path.
Run: python -I tests/test_reviews.py
"""
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-fleet-review-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, reviews, store
assert config.DATA == TMP, "tests must never touch the real data folder"


class FleetModeReviews(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.state["threads"]["T1"] = {"id": "T1", "title": "x", "status": "need", "run": "idle", "cwd": str(TMP),
                                        "options": [], "needs": "", "engine": "claude"}
        self.prev = os.environ.get("BOARD_FLEET_MODE")
        os.environ["BOARD_FLEET_MODE"] = "1"

    def tearDown(self):
        if self.prev is None:
            os.environ.pop("BOARD_FLEET_MODE", None)
        else:
            os.environ["BOARD_FLEET_MODE"] = self.prev

    def ask(self, **flags):
        msg = {"id": f"m{len(store.state['messages']) + 2}", "thread": "T1", "text": "review", "state": "running", "review": "quality",
               "at": store.now(), **flags}
        store.state["messages"].append(msg)
        return msg

    def review_threads(self):
        return [k for k, v in store.state["threads"].items() if v.get("kind") == "review"]

    def test_fleet_mode_suppresses_automatic_reviews(self):
        for flags in ({"auto": True}, {"by_orch": True, "orch_kind": "review"}):
            msg = self.ask(**flags)
            self.assertEqual(reviews.spawn_review("T1", msg, "quality"), "")
            self.assertEqual(self.review_threads(), [])
            self.assertEqual(msg["state"], "answered")
            self.assertIn("BOARD_FLEET_MODE", msg["answer"])

    def test_the_skip_is_only_for_automatic_reviews_in_fleet_mode(self):
        t = store.state["threads"]["T1"]
        self.assertFalse(reviews.skip_fixture_review("T1", t, {}, "quality"))           # asked for by a person
        os.environ["BOARD_FLEET_MODE"] = "0"
        self.assertFalse(reviews.skip_fixture_review("T1", t, {"auto": True}, "quality"))


if __name__ == "__main__":
    unittest.main()
