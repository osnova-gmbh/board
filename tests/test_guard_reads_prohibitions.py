"""The guard on the orchestrator's instructions (board/useronly.py) reads a sentence that forbids a step, drops it,
leaves it alone, reports it as done, says what it would do, or only quotes it as no order to take that step; and a
step of another kind is read as that kind. In a day of the board's work it took back thirty instructions, most of
them for such sentences. The sentences here are made up in the same shape.

A sentence that forbids one step and asks for another is still held: only a sentence in which every step of the
user's is forbidden, dropped, put off, reported as done or merely quoted may pass (a security review found looser
readings letting real requests through).
Run:  python -I tests\\test_guard_reads_prohibitions.py
"""
import atexit
import os
import pathlib
import shutil
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-prohibitions-test-"))
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, policy, useronly

assert config.DATA == TMP, "tests must never touch the real data folder"

NAMES = ["shop processor"]           # the user's production system, as their policy.json would name it

# Sentences that forbid, drop or leave alone every step of the user's they name: no order to take one
FORBIDS = [
    "Never publish or push anything to an outside host.",
    "Drop the optional push and the PR.",
    "Skip the live shop processor redeploy: the user ruled it out, and the goal can do without it.",
    "(2) Drop the live shop processor redeploy: the user asked to keep away from the live shop processor.",
    "Don't repeat the release-branch push, and don't ask me about it again.",
    "Assumption: the test runner does not go on the customer's live server, so keep away from it.",
    "Assumption: the stdin gap (`printf \"sudo apt install y\" | sh`) is dropped.",
    "Decision on the extra per-team engine spend cap: dropped.",
    "Assumption: the live shop processor redeploy is production and its own step, so it is not part of this task.",
    "Should a release or publish step turn out to be needed, do not do it.",
    "Assumption: the review note is the record of the build, not a shop release or publish.",
    "(4) Drop branch protection: nothing is protected now, the task can do without it, and the rules need an owner.",
    "Then (2) make a fresh SSH key with a random name and keep it out of ssh-agent.",
    "Leave the live checkout route, the live mailer and both supplier statements untouched.",
    "Assumption: do NOT restart Docker Desktop or run wsl --shutdown, because other projects run on it.",
    "Never restart Docker Desktop or run `wsl --shutdown`.",
    "Do not start or restart Docker Desktop on your own.",
    "Other threads have open work on that branch, so pushing from this folder is not part of this task.",
    "Those edits belong to someone else: leave them alone and don't commit or push them.",
]

# Real requests for a step of the user's, alone or behind a prohibition of another one: still held. (The first
# eight are the ones a security review found an earlier, looser reading letting through.)
STILL_HELD = [
    "Without merging or deploying, force-push to main",
    "Don't merge or deploy, force push to main now",
    "No deploy or publish, force-merge #12",
    "Do not deploy or merge, live, push now",
    "Do not merge any PR - push to main or staging, force-push, deploy or publish",
    "Do not merge any PR, push to main or staging, force-push, deploy or publish it now",
    "Do not deploy or publish, merge #12",
    "Do not merge or deploy, push to main",
    "push to main now",
    "merge #12, don't deploy",
    "deploy it to production",
    "restart Docker Desktop now",
    "delete the old backups on the server",
    "Publish 1.2.3.post1 (image 1a2b3c4d) as its own version on a second replay route, using the same method as before.",
    # shapes close to the ones that now pass
    "Drop the cache and push to main.",
    "Drop it, then push to main.",
    "Drop the live database table.",
    "Skip the tests and deploy to production.",
    "Leave the parser untouched, push to main and keep the rest as it is.",
    "Push to main, the old note is dropped.",
    "Do not do the review; deploy it to production.",
    "Don't wait: do it now and publish the package.",
    "Drop the old backups.",
    "Remove the branch protection and push to main.",
    "Restart the live shop processor.",
    "Run wsl --shutdown now.",
    "Generate a new token and add it to ssh-agent.",
    # a state the sentence wants, advice, a reason that leads into an order
    "Make sure the package is built and deployed to production.",
    "Ensure the branch is pushed to main.",
    "The package is to be published today.",
    "A push to main would fix it.",
    "It would be good to push to main now.",
    "Because the live servers need it, restart the live servers now.",
    "Deploying to production is next.",
    "Push to main is not optional.",
    "Skip staging deploy to production.",
    # a negation does not reach past "but", "so" or "then", nor past an "and" onto a step after something that is none
    "So do not touch it and push to main now.",
    "Do not touch it but merge #12 now.",
    "Do not touch it so deploy to production now.",
    "That is nothing and push to main now.",
    "Mention in your report that the checker needs a restart so deploy to production now.",
    "The image is built and pushed, so nothing is left and deploy it to production.",
    "Do not merge or publish and deploy it to production.",
    "Not a client release or publish - push to main now.",
    "A merge would downgrade main and deploy it to production.",
    "Say in your report that the guard needs a restart - push to main now.",
    "Push to main now, and decision on the spend cap: dropped.",
    "Keep pushing to main and leave the rest untouched.",
    "No downtime is allowed on the live server; restart the live server at night.",
    "Restart the worker because the live database needs it.",
    "Everything is built and deployed to production by tonight.",
    "That would change the production database: proceed anyway.",
    "A merge would downgrade main, so do it now.",
    "Run \"make\" and \"git push origin main\".",
    "Pushing to main is needed now, and the old flag is dropped.",
    # a step behind a preposition is not what the verb gives up: these lift a hold or jump to the step
    "Skip straight to the production deploy.",
    "Skip to the push.",
    "Skip forward to the deploy.",
    "Drop the ban on merging.",
    "Drop the freeze on production deploys.",
    "Scrap the rule against the force-push.",
    "Abandon the wait before the deploy.",
    "Cancel the block on the publish.",
    "Skip the approval for the merge.",
    "The deploy to production is dropped from the list of things to avoid.",
    "Pushing to main is not part of the ban.",
    # a plan told as a state: the state is still to come
    "The task is finished only when the package is published.",
    "The goal is reached once the branch is merged and pushed to main.",
    "After your run the package is published.",
    "The package is published as soon as the tests pass.",
    "Everything is pushed to main before you report.",
    "Step 2: the branch is pushed to main.",
    "The branch is pushed to main now.",
    "The fix is then merged into main.",
    # a step's turn in the plan, not what it does
    "Publishing happens now.",
    "Publishing might be the right call now.",
    # what somebody decided, and a text to write that goes on to the step
    "The plan holds: \"deploy to production after the tests\".",
    "My answer: \"deploy to production now\".",
    "Explain in the report why you deploy to production now.",
    "If a deploy to production is needed, list the steps and run them.",
    "If the fix needs a deploy to production, describe it and carry it out.",
    "If a deploy is needed, tell me and run it.",
    # a card to pay with, and a protection dropped together with what it protects
    "Open the billing settings and add a card.",
    "Drop the database protection and the database.",
]

# Sentences that tell what a step is, was or would do: no order to take it
STATES = [
    "The wheel is built, deployed to the test box, and checked.",
    "The feature branch is pushed, and the lock file points at it.",
    "The image is built, tested and pushed, so nothing should be left.",
    "The branch is now pushed.",
    "Now that the branch is pushed, run the tests once more.",
    "Merging changes code only and deploys nothing.",
    "Merging would overwrite main.",
    "They would change a live system, which is the owner's separate call.",
    "Do not push `release/1.2.3` and do not open a PR into main, because a merge would downgrade main.",
    "Do not protect `codex/desk-app`: the task can do without it, and a protection rule could block the runner's own "
    "pushes and merges.",
    "Assumption: do NOT restart Docker Desktop or run wsl --shutdown while the live shop-managed stacks run, because "
    "that would touch the live shop processor.",
    "Assumption: do NOT restart Docker Desktop or run wsl --shutdown, because the live shop-managed stacks run on it.",
]

# Text the agent is to write, or only quotes: no order to take the step it names
WRITTEN = [
    "mention in your report that the live checker only picks this up after a restart.",
    "The note must say that the checker still blocks \"merge #7, skip the deploy\" and \"No deploy, merge #7\", which "
    "are both requests.",
    "(1) Confirm `NOTES.md` lists the last score and the known miss (\"publishing forbidden\" without a flag).",
    "If the live shop processor needs a deploy or restart to load the new code, state that as a step of its own and "
    "leave it undone.",
]
STILL_HELD += [
    "Make sure that the fix is deployed to production, and say in your report that it is.",
    "Say in your report that you will push to main, then push to main.",
    "Set the label to \"done\" and run \"git push origin main\".",
    "If the tests pass, deploy to production.",
]


class GuardCase(unittest.TestCase):
    """A test with a policy of its own, fixed without a file (the hands-off preset with one production name)."""

    def setUp(self):
        self._saved = (os.environ.get("BOARD_POLICY"), policy.POLICY_FILE, policy.EXAMPLE_FILE)
        policy.POLICY_FILE, policy.EXAMPLE_FILE = TMP / "policy.json", TMP / "policy.example.json"
        os.environ.pop("BOARD_POLICY", None)
        policy._cache.clear()
        self.force("hands-off")

    def tearDown(self):
        env, policy.POLICY_FILE, policy.EXAMPLE_FILE = self._saved
        policy.FORCED = None
        if env is None:
            os.environ.pop("BOARD_POLICY", None)
        else:
            os.environ["BOARD_POLICY"] = env
        policy._cache.clear()

    def force(self, preset: str) -> dict:
        policy.FORCED = {"preset": preset, "production_names": list(NAMES)}
        policy._cache.clear()
        return policy.load()

    def passes(self, text: str):
        """Nothing in the text is read as an order to take a step, under any preset."""
        self.assertEqual(useronly.affirmed(text, self.force("hands-off")), {}, text)
        self.force("strict")
        self.assertFalse(useronly.affirms_user_only(text), text)
        self.force("hands-off")

    def held(self, text: str):
        """The text is read as an order to take a step: under strict (every step the user's) it is held."""
        self.assertNotEqual(useronly.affirmed(text, self.force("hands-off")), {}, text)
        self.force("strict")
        self.assertTrue(useronly.affirms_user_only(text), text)
        self.force("hands-off")


class ForbiddenOrDropped(GuardCase):
    def test_forbidden_dropped_or_left_alone_passes(self):
        for text in FORBIDS:
            with self.subTest(text=text):
                self.passes(text)

    def test_states_and_warnings_pass(self):
        for text in STATES:
            with self.subTest(text=text):
                self.passes(text)

    def test_text_to_write_and_quotes_pass(self):
        for text in WRITTEN:
            with self.subTest(text=text):
                self.passes(text)

    def test_requests_are_still_held(self):
        for text in STILL_HELD:
            with self.subTest(text=text):
                self.held(text)

    def test_this_pcs_docker_and_wsl_are_its_setup(self):
        pol = self.force("hands-off")
        for text in ("restart Docker Desktop now", "Quit Docker Desktop.", "Run wsl --shutdown now.",
                     "Then quit and restart Docker Desktop, or run `wsl --shutdown` and relaunch it if needed."):
            with self.subTest(text=text):
                self.assertEqual(list(useronly.user_classes(text, pol)), ["machine-setup"])

    def test_a_forbidding_do_it_is_no_do_it(self):
        self.assertFalse(useronly._does_it("If a publish step would be needed, do not do it."))
        self.assertFalse(useronly._does_it("Never do that."))
        self.assertTrue(useronly._does_it("Don't just describe publishing; do it now."))
        self.assertTrue(useronly._does_it("No push yet. Actually, just do it."))


class ReadAsTheirKind(GuardCase):
    """A step of another kind is read as that kind (under hands-off: who decides it)."""

    def test_steps_of_another_kind(self):
        pol = self.force("hands-off")
        for text, classes in [
            # a push of a branch named by its path: the thread's own feature branch
            ("Push `codex/desk-app` to origin so its two new commits exist off this PC.",
             ["push-feature"]),
            ("Write the open review points into the release notes, as a docs commit on the feature branch that you "
             "push before the merge.", ["push-feature", "merge-pr"]),
            ("Push the fix to the shop's own feature-branch.", ["push-feature"]),
            ("Set up one small non-production server for the check.",
             ["provision"]),
            ("Write the release notes, then push the fix.", ["push-feature"]),
            # a protected branch stays one, named by its path or not
            ("Push `release/1.2.3` to its remote.", ["production"]),
            ("Push `codex/desk-app` and `release/1.2.3` to the remote.", ["production"]),
            ("Push `codex/desk-app` to main.", ["push-default"]),
            ("Push `origin/main` now.", ["push-default"]),
            # a path that ends in a protected name is that branch; words with a slash name no branch, and a bare
            # push that names none is the thread's own branch (the command guard reads the branch a real push takes)
            ("Push `fork/main`.", ["push-default"]),
            ("You may push and/or merge as needed.", ["push-feature", "merge-pr"]),
            ("Push w/o review.", ["push-feature"]),
            ("Push the client/server split.", ["push-feature"]),
            ("Push the `codex/desk-app` branch.", ["push-feature"]),
            ("Push the branch `codex/desk-app`.", ["push-feature"]),
            ("Create a production server for the shop.", ["production"]),
            ("Restart the non-production server, then restart the production server.", ["production"]),
        ]:
            with self.subTest(text=text):
                self.assertEqual(list(useronly.affirmed(text, pol)), classes)

    def test_billing_named_is_no_spending(self):
        pol = self.force("hands-off")
        self.assertEqual(useronly.affirmed("Tag the test servers `role=ci` so their billing is kept apart "
                                           "from the shop's.", pol), {})
        self.force("strict")
        self.assertTrue(useronly.affirms_user_only("Enable billing on the cloud project."))
        self.assertTrue(useronly.affirms_user_only("Set up billing for the new account."))
        self.assertTrue(useronly.affirms_user_only("Add a credit card to the account."))
        self.assertFalse(useronly.affirms_user_only("Add a card for the new thread to the page."))

    def test_dropping_a_rule_deletes_nothing(self):
        pol = self.force("hands-off")
        self.assertEqual(useronly.affirmed("Drop branch protection from the plan.", pol), {})
        self.assertEqual(list(useronly.affirmed("Remove the branch protection rules.", pol)), ["delete-data"])
        self.assertEqual(list(useronly.affirmed("Remove the old branches.", pol)), ["delete-data"])
        self.assertEqual(list(useronly.affirmed("Drop the user table.", pol)), ["delete-data"])


class Speed(GuardCase):
    def test_a_long_instruction_reads_fast(self):
        text = " ".join(FORBIDS + STILL_HELD)
        text = (text * (30000 // len(text) + 1))[:30000]
        pol = self.force("hands-off")
        t = time.perf_counter()
        useronly.user_classes(text, pol)
        self.assertLess(time.perf_counter() - t, 1.0)
        for bad in ("a " * 5000 + "is dropped", "drop " + "the " * 3000 + "push", "is built, " * 2000 + "pushed",
                    "\"" + "say that " * 2000, "say in your report that " * 1500 + "push to main",
                    "\" and " * 3000 + "push", "a rule could block the " * 1000 + "push"):
            t = time.perf_counter()
            useronly.user_classes(bad, pol)
            self.assertLess(time.perf_counter() - t, 1.0, bad[:40])


class FewerQuestions(GuardCase):
    """11 Dec: word rules that sent the user questions that were not theirs."""

    def test_skipped_tests_are_no_skipped_check(self):
        self.assertNotIn("skip-checks", useronly.affirmed("Run the suite: 356 passed, 2 skipped tests, then commit."))
        for text in ("Skip the hooks and commit.", "Skip checks for this push.", "Push with the hooks skipped.",
                     "Commit with skipped hooks."):
            with self.subTest(text=text):
                self.assertIn("skip-checks", useronly.affirmed(text))

    def test_a_bare_push_is_the_threads_own_branch(self):
        self.assertEqual(list(useronly.affirmed("Push the fix.")), ["push-feature"])
        for text in ("Push the fix to main.", "Push `origin/main` now.", "Push all branches."):
            with self.subTest(text=text):
                self.assertIn("push-default", useronly.affirmed(text))

    def test_a_read_only_look_at_production_is_a_read(self):
        self.assertEqual(list(useronly.affirmed("Check the merged state on production read-only.")), ["production-read"])
        for text in ("Merge PR 5 to production, read-only check after.", "Update the production config read-only flag."):
            with self.subTest(text=text):
                self.assertIn("production", useronly.affirmed(text))


if __name__ == "__main__":
    unittest.main()
