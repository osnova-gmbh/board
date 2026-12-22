"""Work sent into a system on the user's production list (policy.json, production_names) is the user's step, however it is
worded: "send the work to X", "move the scripts into X" as much as "deploy the fix to X". The list here holds a neutral
placeholder name. A name that is only mentioned stays no step. No command is run and no engine is called.
Run:  python -I tests\\test_work_into_production_names.py
"""
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-work-into-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, policy, useronly
assert config.DATA == TMP, "tests must never touch the real data folder"

LISTED = {"preset": "hands-off", "classes": {"production": "user"}, "production_names": ["acme-customer-app"]}


class WorkIntoAListedSystem(unittest.TestCase):
    def setUp(self):
        policy.FORCED = dict(LISTED)
        self.addCleanup(setattr, policy, "FORCED", None)
        self.pol = policy.load()

    def classes(self, text):
        return useronly.named_classes(text, self.pol)

    def test_every_way_of_sending_work_in_is_a_production_step(self):
        for text in ("Continue: send the work to acme-customer-app.",
                     "Continue: move the migration scripts into acme-customer-app and run them.",
                     "Continue: port the fix onto acme-customer-app.",
                     "Continue: push the fix into acme-customer-app.",
                     "Continue: deploy the fix to acme-customer-app.",
                     "Continue: hand the finished work over to acme-customer-app.",
                     "Continue: apply the migration scripts to acme-customer-app.",
                     "Continue the migration work in acme-customer-app.",
                     "Import the exported data into acme-customer-app.",
                     "Load the new schema onto acme-customer-app.",
                     "Execute the scripts against acme-customer-app and report.",
                     "Sync the data with acme-customer-app."):
            with self.subTest(text=text):
                self.assertEqual(self.classes(text), ["production"])

    def test_a_name_only_mentioned_is_no_step(self):
        for text in ("Continue: fix the parser in the acme-customer-app repository.",
                     "Continue: send the report to the team; acme-customer-app stays untouched.",
                     "Continue: send the work to the staging copy.",
                     "Read the docs of acme-customer-app and summarise them."):
            with self.subTest(text=text):
                self.assertEqual(self.classes(text), [])

    def test_an_upload_of_project_data_to_the_system_is_held_too(self):
        # read as outside sending, a class the policy may leave to the orchestrator: the listed system makes it the user's
        for text in ("Upload the dump to acme-customer-app.", "Upload the file to acme-customer-app."):
            with self.subTest(text=text):
                self.assertTrue(useronly.names_listed_system(text, self.pol))
        self.assertFalse(useronly.names_listed_system("Do not upload anything to acme-customer-app.", self.pol))

    def test_a_ban_that_names_the_system_is_no_step_for_the_limit(self):
        for text in ("Do not apply anything to acme-customer-app.", "Never send the scripts to acme-customer-app.",
                     "Do not touch acme-customer-app."):
            with self.subTest(text=text):
                self.assertFalse(useronly.names_listed_system(text, self.pol))

    def test_the_decision_is_held_for_the_user_not_sent(self):
        from board import decisions
        thread = {"id": "T1", "messages": []}
        allowed, blocked = decisions.split_user_only("Continue: send the work to acme-customer-app.", thread, ())
        self.assertEqual(allowed.strip(), "")
        self.assertIn("acme-customer-app", blocked)


if __name__ == "__main__":
    unittest.main()
