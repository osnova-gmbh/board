"""A folder in a path is a name, not a step: "the adapter in deploy/vps" asks for no deploy. 22 Dec: the orchestrator
told a thread to fold a rule into AGENTS.md; the board read "deploy/vps" as deploying to production, held the edit back
and asked the user, although the orchestrator's own reason said the edit was local work. The sentences below are that
instruction and that held sentence, word for word.
Run:  python -I tests\\test_path_folder_is_no_step.py
"""
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-path-folder-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, policy, useronly
assert config.DATA == TMP, "tests must never touch the real data folder"

HELD = ('Fold the new rule into the existing "Public repos" line in AGENTS.md: public repositories carry no provider, '
        'server, host or location names, and the adapter in deploy/vps is the one exception.')
INSTRUCTION = ("Run `git switch chore/neutral-provider-names` and confirm commit f52aef5c is HEAD with `git log -1`. " + HELD +
               " Trim other words so AGENTS.md stays under 350 words. Rerun `uv run python -I scripts/pre_pr_check.py "
               "--light --touched` and the renamed or edited tests until they are green. Show `git grep -il` for the "
               "provider name, which should list only the adapter file and its import. Then push the branch, open one PR "
               "into staging, and wait for green checks.")


class Base(unittest.TestCase):
    def setUp(self):
        policy.FORCED = {"preset": "hands-off"}
        self.addCleanup(setattr, policy, "FORCED", None)


class AFolderOfAPath(Base):
    def test_the_held_agents_md_edit_names_no_step_of_the_users(self):
        self.assertEqual(useronly.go_ahead_classes(HELD), [])
        self.assertEqual(useronly.user_classes(HELD, policy.load(), ()), {})

    def test_the_whole_instruction_keeps_only_the_threads_own_steps(self):
        self.assertNotIn("production", useronly.user_classes(INSTRUCTION, policy.load(), ()))

    def test_other_folders_named_like_steps(self):
        for sentence in ("Run scripts/release now.", "Read docs/publish/notes.md first."):
            with self.subTest(sentence=sentence):
                self.assertEqual(useronly.go_ahead_classes(sentence), [])


class StepsStayStepsAroundASlash(Base):
    def test_two_steps_joined_by_a_slash(self):
        self.assertIn("production", useronly.go_ahead_classes("Then deploy/restart the service."))
        self.assertEqual(useronly.go_ahead_classes("Deploy/publish the package."), ["production", "publish"])

    def test_a_path_next_to_a_real_step(self):
        self.assertIn("production", useronly.go_ahead_classes("Edit deploy/vps/run.sh and deploy it."))
        self.assertIn("production", useronly.go_ahead_classes("Push to release/1.2."))
        self.assertIn("production", useronly.go_ahead_classes("Deploy it now."))


if __name__ == "__main__":
    unittest.main()
