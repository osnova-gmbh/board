"""A button says what a click grants. A click sends the button's text as the user's own message, and the user's words are a
go-ahead for the steps they name, so an agent's button may not hide a step only the user decides behind a harmless label
(finding M2 of the architecture review). Run:  python -I tests\\test_button_grants.py
"""
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-buttongrants-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import buttons, config, policy, store
assert config.DATA == TMP, "tests must never touch the real data folder"

DEPLOY = "Yes, go ahead and deploy to production now."
MERGE = "Yes, merge PR 12 into main now."


class Vet(unittest.TestCase):
    def setUp(self):
        policy.FORCED = {"preset": "hands-off", "production_names": ["invoice processor"]}
        self.addCleanup(setattr, policy, "FORCED", None)
        self.logged = []
        patch = mock.patch.object(store, "log_decision", side_effect=self.logged.append)
        patch.start()
        self.addCleanup(patch.stop)

    def vet(self, *options):
        return buttons.vet("T1", [dict(label=label, text=text, rec=False) for label, text in options])

    def test_a_button_that_hides_a_step_only_the_user_decides_is_dropped_and_logged(self):
        self.assertEqual(self.vet(("Go on", DEPLOY)), [])
        self.assertEqual(self.vet(("Run the checks", DEPLOY)), [])
        self.assertEqual([e["decision"] for e in self.logged], ["button-dropped", "button-dropped"])
        self.assertIn("go-ahead for", self.logged[0]["reason"])
        self.assertIn("label does not say so", self.logged[0]["reason"])

    def test_a_button_whose_label_names_the_step_stays_and_says_what_it_grants(self):
        out = self.vet(("Deploy to production", DEPLOY))
        self.assertEqual([o["label"] for o in out], ["Deploy to production"])
        self.assertTrue(out[0]["grants"])
        self.assertEqual(self.logged, [])

    def test_a_button_that_grants_nothing_is_left_alone(self):
        out = self.vet(("Run the checks", "Run the test suite again and report."))
        self.assertEqual(out, [{"label": "Run the checks", "text": "Run the test suite again and report.", "rec": False}])
        self.assertNotIn("grants", out[0])

    def test_a_step_the_orchestrator_decides_is_shown_not_dropped(self):
        out = self.vet(("Go on", MERGE))
        self.assertEqual([o["label"] for o in out], ["Go on"])
        self.assertTrue(out[0]["grants"], "the button says what it grants")

    def test_the_boards_own_and_generated_buttons_pass_as_they_are(self):
        mine = [{"label": "accept as done", "text": DEPLOY, "rec": False, "_board": True},
                {"label": "Go on", "text": DEPLOY, "gen": True},
                {"label": "quality review", "text": DEPLOY, "review": "quality"}]
        self.assertEqual(buttons.vet("T1", mine), mine)

    def test_only_the_offending_button_goes(self):
        out = self.vet(("Run the checks", "Run the test suite again and report."), ("Go on", DEPLOY),
                       ("Merge PR 12", MERGE))
        self.assertEqual([o["label"] for o in out], ["Run the checks", "Merge PR 12"])

    def test_a_row_that_is_not_a_list_of_buttons_is_not_a_crash(self):
        self.assertEqual(buttons.vet("T1", []), [])
        self.assertEqual(buttons.vet("T1", ["not a button", None]), ["not a button", None])


if __name__ == "__main__":
    unittest.main()
