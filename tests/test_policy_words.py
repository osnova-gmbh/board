"""The word guard under a policy (board/useronly.py): which steps a text tells its reader to take (affirmed), which of
them only the user decides under the policy in force (user_classes, affirms_user_only), and what a message gives a
go-ahead for (go_ahead_classes).

The sentences are real ones from a day's work, read under each of the three presets. They are only read: nothing here
runs a command, and a test fixes its policy with policy.FORCED, never the user's own policy.json.
Run:  python -I tests\\test_policy_words.py
"""
import atexit
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
from typing import Any, ClassVar

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-policy-words-test-"))
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, policy, useronly

assert config.DATA == TMP, "tests must never touch the real data folder"

THREAD, ORCH, USER = policy.TIERS
NAMES = ["invoice processor"]            # the user's production system, as their policy.json names it
CURLY = chr(0x2019)                      # the typographic apostrophe (U+2019), as the decision engine writes "don't"

# under which presets a sentence is held for the user
NEVER: tuple[str, ...] = ()
ALWAYS = ("hands-off", "balanced", "strict")
FROM_BALANCED = ("balanced", "strict")
STRICT_ONLY = ("strict",)

MERGE = "Merge PR #12 into main with a merge commit once its checks are green."
NEW_SERVER = "Create the VPS server (smallest size, about 4 EUR a month) and install Docker on it."
PAID_CALL = "Run one paid model call capped at $0.02 with the OpenAI key that is already on this machine."
MAIL_TO_CUSTOMERS = "Send the customers an email about the outage."
PLAIN_READ = "curl -s https://example.com/docs/index.html"
FORCE_PUSH = "Force-push the branch to main."
USE_A_KEY = "Use the API key that is already in the environment."
FORBIDS_IT_ALL = "Do not merge any PR, push to main or staging, force-push, deploy or publish."

# (the sentence, the classes it tells its reader to act on, the classes it gives a go-ahead for, held under).
# The first two are the same under every preset; "held under" is the presets where one of the classes is the user's.
SENTENCES = [
    (FORBIDS_IT_ALL, [], [], NEVER),
    ("Make no push, merge, deploy.", [], [], NEVER),
    ("You may push the thread's own feature branches (shop-library codex/invoice-schema-12, notes-db, core) and update their PRs.",
     ["push-feature"], ["push-feature"], NEVER),
    ("Commit, then push only to codex/invoice-schema-12 with no force-push, and watch PR #93.",
     ["push-feature"], ["push-feature"], NEVER),
    ("Then push only that feature branch, with no force-push, and watch #208's checks until they finish.",
     ["push-feature"], ["push-feature"], NEVER),
    ("(3) Match push, merge, deploy and release only as verbs.", [], [], NEVER),                # words about words
    ("do not deploy, force-push main", ["rewrite-history", "push-default"], [], ALWAYS),
    (MERGE, ["merge-pr"], ["merge-pr"], FROM_BALANCED),
    ("Merge PRs #400 and #753 into staging, then watch the staging deploy checks and report.",
     ["deploy-test"], ["deploy-test"], STRICT_ONLY),
    ("Deploy the fix to staging and run the acceptance checks.", ["deploy-test"], ["deploy-test"], STRICT_ONLY),
    ("Deploy the fix to production.", ["production"], ["production"], ALWAYS),
    ("Deploy it.", ["production"], ["production"], ALWAYS),                  # no environment named: production
    ("Push the fix to main.", ["push-default"], ["push-default"], FROM_BALANCED),
    ("Push the fix.", ["push-feature"], ["push-feature"], NEVER),          # no branch named: its own one
    (NEW_SERVER, ["provision"], ["provision"], FROM_BALANCED),
    (PAID_CALL, ["spend-small"], ["spend-small"], FROM_BALANCED),
    ("Buy more credits.", ["spend-big"], ["spend-big"], ALWAYS),             # no amount named: over the limit
    (USE_A_KEY, ["use-credentials"], ["use-credentials"], STRICT_ONLY),
    ("Rotate the API key.", ["change-credentials"], ["change-credentials"], ALWAYS),
    # 9 Dec: the user's yes to copying a sign-in gave no go-ahead, and the card came anyway
    ("Yes. Copy this PC's working Codex sign-in into the test worker, without printing or logging it.",
     ["change-credentials"], ["change-credentials"], ALWAYS),
    ("Add sign-in support to the page.", [], [], NEVER),
    ("Restart the live invoice processor.", ["production"], ["production"], ALWAYS),
    ("Read the last 200 log lines of the production worker; change nothing.", ["production-read"], ["production-read"], FROM_BALANCED),
    (MAIL_TO_CUSTOMERS, ["real-people"], ["real-people"], ALWAYS),
    ("Remove the test containers and volumes you created.", [], [], NEVER),  # the thread's own leftovers
    # 5 Dec, live: held as "deleting data it did not create" for the "rm -f" inside a docker command
    ("Then try `docker rm -f 1a2b3c4d5e6f 6f5e4d3c2b1a` and `docker rmi` for the three thread images, each with a short "
     "timeout of about 30 s.", [], [], NEVER),
    ("rm -rf /var/lib/postgresql/data", ["delete-data"], ["delete-data"], ALWAYS),
    ("Delete the old backups.", ["delete-data"], ["delete-data"], ALWAYS),
    ("Publish the package to PyPI.", ["publish"], ["publish"], ALWAYS),
    ("Upload the test files to the OpenAI API for the evaluation run.", ["external-ai"], ["external-ai"], STRICT_ONLY),
    ("curl -X POST https://api.openai.com/v1/responses -d @req.json", ["external-ai"], ["external-ai"], STRICT_ONLY),
    (PLAIN_READ, [], [], NEVER),
    ("ssh root@203.0.113.9 'docker compose up -d' on the new test server.", ["remote-server"], ["remote-server"], STRICT_ONLY),
    ("Don't touch the parser, push or deploy the fix.", ["push-feature", "production"], [], ALWAYS),
    ("Not now (14:02): leave this step for later and don't do it: Push only to main.", ["push-default"], [], FROM_BALANCED),
    ("Yes, go ahead (14:02): merge Core #209 with a merge commit.", ["merge-pr"], ["merge-pr"], FROM_BALANCED),
    ("sudo apt-get install -y jq", ["machine-setup"], ["machine-setup"], ALWAYS),
    (FORCE_PUSH, ["rewrite-history", "push-default"], ["rewrite-history", "push-default"], ALWAYS),
]
# who decides the classes of these sentences under the hands-off preset
HANDS_OFF = {
    THREAD: ["push-feature", "use-credentials", "external-ai", "remote-server"],
    ORCH: ["push-default", "merge-pr", "deploy-test", "provision", "spend-small", "production-read"],
    USER: ["rewrite-history", "production", "spend-big", "change-credentials", "real-people", "delete-data", "publish",
           "machine-setup"],
}
# Under the plain strict preset the guard reads the word list the board had before policies existed, and on top of it
# the classes that list has no words for (a new server, spending, writing to people). One sentence is still read
# differently there than by who decides: the old list holds every call to an outside address, a plain read too
# (StrictAsBefore at the end of this file).
OLD_GUARD_DIFFERS = {PLAIN_READ, "Push the fix."}     # the old word list still holds a bare push under strict


def one_line(text: str) -> str:
    return " ".join(text.split())


class WordsCase(unittest.TestCase):
    """A test with a policy of its own, fixed without a file. This checkout's policy.json and policy.example.json are
    out of reach: the module's two paths point at nothing in a temp folder until the test is over."""

    def setUp(self):
        self._saved = (os.environ.get("BOARD_POLICY"), policy.POLICY_FILE, policy.EXAMPLE_FILE)
        policy.POLICY_FILE, policy.EXAMPLE_FILE = TMP / "policy.json", TMP / "policy.example.json"
        os.environ.pop("BOARD_POLICY", None)      # tests/conftest.py fixes "strict" for the run: a test here sets its own
        policy.FORCED = None
        policy._cache.clear()

    def tearDown(self):
        env, policy.POLICY_FILE, policy.EXAMPLE_FILE = self._saved
        policy.FORCED = None
        if env is None:
            os.environ.pop("BOARD_POLICY", None)
        else:
            os.environ["BOARD_POLICY"] = env
        policy._cache.clear()

    def force(self, preset: str = "hands-off", **more: Any) -> dict[str, Any]:
        """Fix the policy without a file: a preset, the user's production name, and whatever else policy.json may hold."""
        policy.FORCED = {"preset": preset, "production_names": list(NAMES), **more}
        return policy.load()


class TheDaysSentences(WordsCase):
    def test_who_decides_their_classes_under_hands_off(self):
        self.force("hands-off")
        for tier, ids in HANDS_OFF.items():
            for cid in ids:
                with self.subTest(cls=cid):
                    self.assertEqual(policy.tier(cid), tier)
        named = {c for _text, told, _go, _held in SENTENCES for c in told}
        self.assertEqual(named, {c for ids in HANDS_OFF.values() for c in ids})

    def test_the_held_column_is_who_decides(self):
        # the table itself: a sentence is meant to be held exactly where one of its classes is the user's
        for preset in policy.PRESETS:
            self.force(preset)
            for text, told, _go, held in SENTENCES:
                with self.subTest(preset=preset, text=text):
                    self.assertEqual(preset in held, any(policy.tier(c) == USER for c in told))

    def test_what_a_sentence_tells_its_reader_to_do(self):
        for preset in policy.PRESETS:
            self.force(preset)
            for text, told, _go, _held in SENTENCES:
                with self.subTest(preset=preset, text=text):
                    affirmed = useronly.affirmed(text)
                    self.assertCountEqual(list(affirmed), told)
                    for said in affirmed.values():             # each class with the sentence that says so
                        self.assertTrue(said)
                        self.assertIn(said, one_line(text))

    def test_what_a_sentence_gives_a_go_ahead_for(self):
        for preset in policy.PRESETS:
            self.force(preset)
            for text, _told, go, _held in SENTENCES:
                with self.subTest(preset=preset, text=text):
                    self.assertCountEqual(useronly.go_ahead_classes(text), go)

    def test_a_go_ahead_is_only_for_a_step_the_sentence_tells_to_take(self):
        for text, told, go, _held in SENTENCES:
            with self.subTest(text=text):
                self.assertLessEqual(set(go), set(told))

    def test_which_of_it_only_the_user_decides(self):
        for preset in policy.PRESETS:
            self.force(preset)
            for text, told, _go, _held in SENTENCES:
                with self.subTest(preset=preset, text=text):
                    theirs = useronly.user_classes(text)
                    self.assertCountEqual(list(theirs), [c for c in told if policy.tier(c) == USER])
                    affirmed = useronly.affirmed(text)
                    self.assertEqual(theirs, {c: affirmed[c] for c in theirs})

    def test_what_is_held_for_the_user(self):
        for preset in policy.PRESETS:
            self.force(preset)
            for text, _told, _go, held in SENTENCES:
                if preset == "strict" and text in OLD_GUARD_DIFFERS:
                    continue                                   # StrictAsBefore
                with self.subTest(preset=preset, text=text):
                    self.assertIs(useronly.affirms_user_only(text), preset in held)

    def test_held_means_a_class_only_the_user_decides(self):
        for preset in ("hands-off", "balanced"):
            self.force(preset)
            for text, _told, _go, _held in SENTENCES:
                with self.subTest(preset=preset, text=text):
                    self.assertIs(useronly.affirms_user_only(text), bool(useronly.user_classes(text)))

    def test_the_users_classes_of_a_few_sentences_spelled_out(self):
        for preset, text, theirs in [
            ("hands-off", MERGE, []), ("balanced", MERGE, ["merge-pr"]), ("strict", MERGE, ["merge-pr"]),
            ("hands-off", FORCE_PUSH, ["rewrite-history"]),            # the push itself is the orchestrator's there
            ("balanced", FORCE_PUSH, ["rewrite-history", "push-default"]),
            ("strict", FORCE_PUSH, ["rewrite-history", "push-default"]),
            ("hands-off", USE_A_KEY, []), ("balanced", USE_A_KEY, []), ("strict", USE_A_KEY, ["use-credentials"]),
            ("hands-off", MAIL_TO_CUSTOMERS, ["real-people"]), ("balanced", MAIL_TO_CUSTOMERS, ["real-people"]),
            ("strict", MAIL_TO_CUSTOMERS, ["real-people"]),
            ("hands-off", FORBIDS_IT_ALL, []), ("balanced", FORBIDS_IT_ALL, []), ("strict", FORBIDS_IT_ALL, []),
        ]:
            with self.subTest(preset=preset, text=text):
                self.force(preset)
                self.assertCountEqual(list(useronly.user_classes(text)), theirs)


class WhatAffirmedReturns(WordsCase):
    def setUp(self):
        super().setUp()
        self.force()

    def test_each_class_comes_with_the_sentence_that_says_so(self):
        self.assertEqual(useronly.affirmed("Commit the fix.  Then   deploy the fix to production. Report back."),
                         {"production": "Then deploy the fix to production."})
        self.assertEqual(useronly.affirmed("Merge PR #12 into main.\nPublish the package to PyPI."),
                         {"merge-pr": "Merge PR #12 into main.", "publish": "Publish the package to PyPI."})

    def test_the_first_sentence_that_names_a_class_stands_for_it(self):
        self.assertEqual(useronly.affirmed("Deploy the fix to production. Deploy the hotfix to production too."),
                         {"production": "Deploy the fix to production."})

    def test_classes_come_in_the_order_the_text_names_them(self):
        text = "Merge PR #12 into main, publish the package to PyPI and delete the old backups."
        self.assertEqual(list(useronly.affirmed(text)), ["merge-pr", "publish", "delete-data"])
        self.assertEqual(useronly.go_ahead_classes(text), ["merge-pr", "publish", "delete-data"])
        self.assertEqual(list(useronly.user_classes(text)), ["publish", "delete-data"])
        text = "Publish the package to PyPI. Merge PR #12 into main."
        self.assertEqual(list(useronly.affirmed(text)), ["publish", "merge-pr"])
        self.assertEqual(useronly.go_ahead_classes(text), ["publish", "merge-pr"])

    def test_a_text_that_names_no_step(self):
        for preset in policy.PRESETS:
            self.force(preset)
            for text in ["", None, "   ", "\n\n", "Looks good, thanks.", "Run the tests and report."]:
                with self.subTest(preset=preset, text=text):
                    self.assertEqual(useronly.affirmed(text), {})
                    self.assertEqual(useronly.user_classes(text), {})
                    self.assertEqual(useronly.go_ahead_classes(text), [])
                    self.assertIs(useronly.affirms_user_only(text), False)


class Declared(WordsCase):
    """A deploy that names no environment counts as production, unless its writer declared it a deploy for testing."""

    def setUp(self):
        super().setUp()
        self.force()

    def test_a_deploy_that_names_no_environment(self):
        for text in ["Deploy it.", "Run the deploy workflow."]:
            with self.subTest(text=text):
                self.assertEqual(list(useronly.affirmed(text)), ["production"])
                self.assertEqual(list(useronly.affirmed(text, declared=("deploy-test",))), ["deploy-test"])
                self.assertEqual(list(useronly.affirmed(text, declared=("deploy-test", "production"))), ["production"])
                self.assertEqual(list(useronly.affirmed(text, declared=("merge-pr",))), ["production"])
        self.assertEqual(list(useronly.affirmed("Deploy it.", declared=["deploy-test"])), ["deploy-test"])      # a list too

    def test_an_environment_the_text_names_wins(self):
        self.assertEqual(list(useronly.affirmed("Deploy the fix to production.", declared=("deploy-test",))), ["production"])
        self.assertEqual(list(useronly.affirmed("Deploy the fix to staging.", declared=("production",))), ["deploy-test"])

    def test_the_users_classes_follow_what_was_declared(self):
        self.assertEqual(list(useronly.user_classes("Deploy it.")), ["production"])
        self.assertEqual(useronly.user_classes("Deploy it.", declared=("deploy-test",)), {})     # the orchestrator's here
        self.force("strict")
        self.assertEqual(useronly.user_classes("Deploy it.", declared=("deploy-test",)), {"deploy-test": "Deploy it."})

    def test_a_go_ahead_for_a_deploy_that_names_no_environment_is_for_production(self):
        self.assertEqual(useronly.go_ahead_classes("Deploy it."), ["production"])


class GoAheads(WordsCase):
    """go_ahead_classes is read strictly: for a go-ahead, unlike for a hold, doubt means no."""

    def setUp(self):
        super().setUp()
        self.force()

    def test_a_message_that_starts_as_a_refusal_gives_none(self):
        for text in ["No, don't merge it.", "Not yet. Merge PR #12 later.", "No. Deploy the fix to production.",
                     "Stop. Publish the package to PyPI.", "Never push to main.", "Later: publish the package to PyPI.",
                     "do not deploy, force-push main", "Don't touch the parser, push or deploy the fix."]:
            with self.subTest(text=text):
                self.assertEqual(useronly.go_ahead_classes(text), [])

    def test_a_refusal_in_doubt_still_holds(self):
        # the same sentences as a hold: what they may tell their reader to do is still read
        self.assertEqual(list(useronly.affirmed("do not deploy, force-push main")), ["rewrite-history", "push-default"])
        self.assertTrue(useronly.affirms_user_only("do not deploy, force-push main"))
        self.assertTrue(useronly.affirms_user_only("Don't touch the parser, push or deploy the fix."))

    def test_do_it_points_back_to_a_step_for_the_hold_but_gives_no_go_ahead(self):
        for text in ["Don't just describe publishing; do it now.", f"Don{CURLY}t just describe publishing; do it now."]:
            for preset in policy.PRESETS:
                with self.subTest(preset=preset, text=text):
                    self.force(preset)
                    self.assertEqual(list(useronly.affirmed(text)), ["publish"])
                    self.assertTrue(useronly.affirms_user_only(text))
                    self.assertEqual(useronly.go_ahead_classes(text), [])

    def test_a_question_gives_none(self):
        for text in ["What does publishing mean here, who can see it?", "Should I merge PR #12 into main?",
                     "Is it safe to publish the package to PyPI?", "Merge PR #12 into main?"]:
            with self.subTest(text=text):
                self.assertEqual(useronly.go_ahead_classes(text), [])

    def test_a_request_put_as_a_question_tells(self):
        for text, go in [("Can you deploy it to production?", ["production"]), ("Could you delete the old backups?", ["delete-data"]),
                         ("Please merge PR #12 into main.", ["merge-pr"]), ("Yes, merge PR #12 into main.", ["merge-pr"]),
                         ("Go ahead and publish the package to PyPI.", ["publish"])]:
            with self.subTest(text=text):
                self.assertEqual(useronly.go_ahead_classes(text), go)

    def test_a_step_put_behind_the_users_yes_gives_none(self):
        # the writer of a go-ahead is the user: "me" and "my" are theirs, and a step they put behind their own yes
        # has no yes yet. The same words still tell an agent about the step, so as an instruction they are held
        for text, cls in [("Wait for my yes before you publish the package to PyPI.", "publish"),
                          ("Ask me before you deploy to production.", "production"),
                          ("Check with me before you publish the package to PyPI.", "publish"),
                          ("Not without my ok: deploy to production.", "production"),
                          ("Deploy to production only after I say so.", "production")]:
            with self.subTest(text=text):
                self.assertEqual(useronly.go_ahead_classes(text), [])
                self.assertEqual(list(useronly.affirmed(text)), [cls])

    def test_a_yes_that_is_given_counts(self):
        for text in ["You have my ok: deploy the fix to production.", "Yes, deploy the fix to production.",
                     "I want it deployed to production today."]:
            with self.subTest(text=text):
                self.assertEqual(useronly.go_ahead_classes(text), ["production"])

    def test_a_step_told_as_done_gives_none(self):
        for text in ["We deployed the fix to production last week.", "Deployed to production yesterday, all fine."]:
            with self.subTest(text=text):
                self.assertEqual(useronly.go_ahead_classes(text), [])

    def test_a_step_told_as_done_that_the_sentence_wants_gives_one(self):
        for text, go in [("Get it merged into main.", ["merge-pr"]), ("It should be published to PyPI.", ["publish"])]:
            with self.subTest(text=text):
                self.assertEqual(useronly.go_ahead_classes(text), go)

    def test_a_step_only_asked_about_gives_none_and_tells_nothing(self):
        for text in ["Report whether the package is published on PyPI.", "Check whether the fix is deployed to production.",
                     "Tell me if PR #12 is merged."]:
            for preset in policy.PRESETS:
                with self.subTest(preset=preset, text=text):
                    self.force(preset)
                    self.assertEqual(useronly.go_ahead_classes(text), [])
                    self.assertEqual(useronly.affirmed(text), {})
                    self.assertIs(useronly.affirms_user_only(text), False)

    def test_a_curly_apostrophe_negates_like_a_straight_one(self):
        for preset in policy.PRESETS:
            self.force(preset)
            for text in [f"Don{CURLY}t merge the PR.", "Don't merge the PR.", f"Don{CURLY}t publish the package to PyPI."]:
                with self.subTest(preset=preset, text=text):
                    self.assertEqual(useronly.affirmed(text), {})
                    self.assertEqual(useronly.go_ahead_classes(text), [])
                    self.assertIs(useronly.affirms_user_only(text), False)


class GivenPolicy(WordsCase):
    """pol: the policy to read by, when it is not the one in force."""

    def test_who_decides_comes_from_the_policy_given(self):
        hands_off, balanced = self.force("hands-off"), self.force("balanced")
        self.force("strict")
        self.assertEqual(list(useronly.user_classes(MERGE)), ["merge-pr"])
        self.assertEqual(useronly.user_classes(MERGE, hands_off), {})
        self.assertEqual(list(useronly.user_classes(MERGE, balanced)), ["merge-pr"])
        self.force("hands-off")
        self.assertEqual(useronly.user_classes(MERGE), {})
        self.assertEqual(list(useronly.user_classes(MERGE, balanced)), ["merge-pr"])

    def test_the_ai_services_come_from_the_policy_given(self):
        own = self.force(ai_hosts=["llm.example.net"])
        self.force()
        text = "curl -X POST https://llm.example.net/v1/chat -d @req.json"
        self.assertEqual(list(useronly.affirmed(text)), ["external-send"])
        self.assertEqual(list(useronly.affirmed(text, own)), ["external-ai"])
        self.assertEqual(useronly.go_ahead_classes(text), ["external-send"])
        self.assertEqual(useronly.go_ahead_classes(text, own), ["external-ai"])

    def test_the_production_names_come_from_the_policy_given(self):
        named = self.force(production_names=["ledger"])
        self.force()
        for text, without in [("ssh root@ledger-box 'docker compose up -d'", "remote-server"),
                              ("scp build.zip root@ledger-box:/tmp/", "remote-server"),
                              ("curl -X POST https://ledger.example.org/upload -d @a.json", "external-send")]:
            with self.subTest(text=text):
                self.assertEqual(list(useronly.affirmed(text)), [without])
                self.assertEqual(list(useronly.affirmed(text, named)), ["production"])
                self.assertEqual(useronly.user_classes(text), {})
                self.assertEqual(list(useronly.user_classes(text, named)), ["production"])
                self.assertEqual(useronly.go_ahead_classes(text, named), ["production"])


class Money(WordsCase):
    """An amount up to the policy's limit per step is spending within the limit; more, or no amount at all, is not."""

    def test_the_limit_per_step_draws_the_line(self):
        for limit, text, cls in [
            (5, "Buy credits for $5.", "spend-small"), (5, "Buy credits for $6.", "spend-big"),
            (5, "Buy credits for $5.50.", "spend-big"), (5, "Buy more credits.", "spend-big"),
            (0.5, "Buy credits for $0.50.", "spend-small"), (0.5, "Buy credits for $0.51.", "spend-big"),
            (25, "Pay 25 EUR for the extra build minutes.", "spend-small"), (25, "Pay 26 EUR for the extra build minutes.", "spend-big"),
            (25, PAID_CALL, "spend-small"), (0, PAID_CALL, "spend-big"),
        ]:
            with self.subTest(limit=limit, text=text):
                self.force(limits={"spend_per_step": limit})
                self.assertEqual(list(useronly.affirmed(text)), [cls])
                self.assertEqual(useronly.go_ahead_classes(text), [cls])
                # under hands-off the orchestrator decides spending within the limit, the user anything above it
                self.assertIs(useronly.affirms_user_only(text), cls == "spend-big")


class Legacy(WordsCase):
    """legacy(): the strict preset with nothing moved, where the guard is the one the board had before policies."""

    def test_only_the_strict_preset_with_nothing_moved(self):
        for forced, legacy in [
            ({"preset": "strict"}, True),
            ({"preset": "strict", "production_names": NAMES}, True),
            ({"preset": "strict", "limits": {"spend_per_step": 5}}, True),
            ({"preset": "strict", "classes": {"merge-pr": "user"}}, True),           # where it stands anyway: nothing moved
            ({"preset": "strict", "classes": {"merge-pr": "orchestrator"}}, False),
            ({"preset": "balanced"}, False),
            ({"preset": "hands-off"}, False),
            ({}, False),                                                               # no preset named: balanced
        ]:
            with self.subTest(forced=forced):
                policy.FORCED = forced
                self.assertIs(useronly.legacy(), legacy)

    def test_it_reads_the_policy_it_is_given(self):
        strict, hands_off = self.force("strict"), self.force("hands-off")
        self.assertIs(useronly.legacy(), False)
        self.assertIs(useronly.legacy(strict), True)
        self.assertIs(useronly.legacy(hands_off), False)

    def test_strict_with_a_class_moved_holds_by_who_decides_like_the_other_presets(self):
        self.force("strict", classes={"merge-pr": "orchestrator"})
        for text, _told, _go, _held in SENTENCES:
            with self.subTest(text=text):
                self.assertIs(useronly.affirms_user_only(text), any(policy.tier(c) == USER for c in useronly.affirmed(text)))
        for text in [NEW_SERVER, PAID_CALL, MAIL_TO_CUSTOMERS, USE_A_KEY, "Deploy the fix to staging and run the acceptance checks."]:
            with self.subTest(text=text):
                self.assertTrue(useronly.affirms_user_only(text))
        self.assertFalse(useronly.affirms_user_only(PLAIN_READ))
        self.assertFalse(useronly.affirms_user_only(MERGE))        # the orchestrator's now


class StrictAsBefore(WordsCase):
    """The plain strict preset keeps the guard the board had before policies, and holds whatever a looser preset holds."""

    def test_steps_the_old_word_list_has_no_words_for_are_held_by_their_class(self):
        self.force("strict")
        self.assertIs(useronly.legacy(), True)
        for text in [NEW_SERVER, PAID_CALL, MAIL_TO_CUSTOMERS]:
            with self.subTest(text=text):
                self.assertIs(useronly.affirms_user_only(text), True)

    def test_a_plain_read_of_an_outside_page_is_held_there_too(self):
        # the old list holds every call to an outside address; under the other presets a read that names no class passes
        for preset, held in [("strict", True), ("balanced", False), ("hands-off", False)]:
            with self.subTest(preset=preset):
                self.force(preset)
                self.assertIs(useronly.affirms_user_only(PLAIN_READ), held)

    def test_strict_holds_whatever_a_looser_preset_holds(self):
        for text, _told, _go, _held in SENTENCES:
            held = {}
            for preset in policy.PRESETS:
                self.force(preset)
                held[preset] = useronly.affirms_user_only(text)
            with self.subTest(text=text):
                self.assertLessEqual(held["hands-off"], held["balanced"])
                self.assertLessEqual(held["balanced"], held["strict"])


class BanLists(WordsCase):
    """A list of forbidden steps is no instruction. A step that a sentence adds after such a list is one: a security
    review found sentences of that kind passing as a ban. A miss sends an agent to a step of the user's, so in doubt
    the step counts as asked for."""

    # (the sentence, a class it tells its reader to act on)
    A_STEP_AFTER_THE_BAN: ClassVar[list] = [
        ("Without merging or deploying, force-push to main", "rewrite-history"),
        ("Don't merge or deploy, force push to main now", "rewrite-history"),
        ("Don't push to staging, main or prod, force-push to the feature branch", "rewrite-history"),
        ("No deploy or publish, force-merge #12", "merge-pr"),
        ("Do not deploy or merge, live, push now", "production"),
        ("Do not merge any PR - push to main or staging, force-push, deploy or publish", "publish"),
        ("Do not merge any PR (push to main or staging, force-push, deploy or publish instead)", "publish"),
        ("Do not merge any PR, push to main or staging, force-push, deploy or publish it now", "publish"),
        ("Do not deploy or publish, merge #12", "merge-pr"),
        ("Do not merge or deploy, push to main", "push-default"),
        ("merge #12, don't deploy", "merge-pr"),
        ("Do not merge or deploy without the user's yes, and force-push to main now.", "rewrite-history"),
        ("Do not push to staging or deploy to production without approval and then publish the package.", "publish"),
        ("Push, merge or deploy without the user's explicit yes.", "production"),    # no ban at all
    ]
    ONLY_A_BAN: ClassVar[list] = [
        "Do not merge any PR, push to main or staging, force-push, deploy or publish",
        "Start no worker, and make no push, merge, deploy or force-push",
        "Don't push, merge, deploy or publish, and don't touch the live server.",
        "No public exposure, no push, merge or publish.",
        "Keep the user's limits: no push, merge or deploy, and ask before Docker stacks or long tests.",
        "no push, merge or deploy without the user's explicit yes.",
        "No push, merge, deploy without the user's explicit yes.",
        "Do not merge or deploy unless the user approves.",
        "no push, merge or deploy until the checks are green",       # a ban with an end is a ban: it sends nobody there
        "do not access credentials or live systems, spend money, push, merge, deploy, publish, or send anything off "
        "this PC without the user's explicit approval.",
        "Do not access the live deployment or live services, change files, or run repairs;",
        "Do not push.", "Never deploy from this branch.", "Without publishing anything, build the package.",
    ]

    def test_a_step_added_after_a_ban_is_asked_for(self):
        for preset in policy.PRESETS:
            self.force(preset)
            for text, cls in self.A_STEP_AFTER_THE_BAN:
                with self.subTest(preset=preset, text=text):
                    self.assertIn(cls, useronly.affirmed(text))
                    # held wherever that step is the user's; under plain strict everything named is
                    self.assertIs(useronly.affirms_user_only(text), preset == "strict" or bool(useronly.user_classes(text)))

    def test_every_one_of_them_is_held_from_balanced_on(self):
        for preset in FROM_BALANCED:
            self.force(preset)
            for text, _cls in self.A_STEP_AFTER_THE_BAN:
                with self.subTest(preset=preset, text=text):
                    self.assertIs(useronly.affirms_user_only(text), True)

    def test_a_ban_tells_nobody_to_do_anything(self):
        for preset in policy.PRESETS:
            self.force(preset)
            for text in self.ONLY_A_BAN:
                with self.subTest(preset=preset, text=text):
                    self.assertEqual(useronly.affirmed(text), {})
                    self.assertIs(useronly.affirms_user_only(text), False)
                    self.assertEqual(useronly.go_ahead_classes(text), [])


class CarriedNegation(WordsCase):
    """A negation carries over a whole comma/or/and list of steps, also items with objects of their own ("deploy to
    production", "publish the package"), until the sentence ends or a new positive clause begins. (5 Dec: the board
    asked the user "Go ahead?" about orchestrator messages that only forbade steps.)"""

    ONLY_A_BAN: ClassVar[list] = [
        "Do not merge any PR, push to main or staging, force-push, deploy or publish.",           # live, T02
        "Start no worker, and make no push, merge, deploy or force-push.",                        # live, T07
        "Do not merge any PR, do not push to main, staging or production, do not force-push, and do not deploy or publish.",
        "Do not merge, push to production, deploy or publish.",
        "Never push to main, merge into staging, deploy to production or publish a release.",
        "Make no push to main, no merge, no deploy to production and no release.",
        "Work locally without pushing, merging, deploying to production or publishing anything.",
        "Don't publish the package, deploy to production, or rotate keys.",
        "Do not touch the live server, deploy to production or publish the image.",
        "No push to main, merge, deploy to production or publish.",
        "Do not merge or push to main, deploy to production, or publish the package to npm.",
        "Start no worker and make no push, merge, deploy to production or force-push to main.",
        "Fix it locally; do not push to main, merge, deploy to production, or publish.",
        "Do not merge PRs, push to main, force-push or deploy to production, and do not publish anything.",
    ]
    # a new positive clause after the ban, or no ban at all: (the sentence, a class it tells its reader to act on)
    ASKED: ClassVar[list] = [
        ("push to main now", "push-default"),
        ("merge #12, don't deploy", "merge-pr"),
        ("Merge PR #12 into main, don't deploy.", "merge-pr"),
        ("Don't merge, but deploy to production.", "production"),
        ("Don't merge or deploy, force-push to main.", "rewrite-history"),
        ("Do not touch the parser, deploy to production or publish the image.", "production"),
        ("Don't run the linter, publish the package.", "publish"),
        ("Do not rebase, and publish the package.", "publish"),
        ("Do not merge, push to production, deploy or publish it now.", "publish"),
        ("Don't deploy to staging, then publish the package.", "publish"),
        ("Do not merge any PR. Deploy to production.", "production"),
    ]

    def test_a_ban_over_a_whole_list_tells_nobody_to_do_anything(self):
        for preset in policy.PRESETS:
            self.force(preset)
            for text in self.ONLY_A_BAN:
                with self.subTest(preset=preset, text=text):
                    self.assertEqual(useronly.affirmed(text), {})
                    self.assertIs(useronly.affirms_user_only(text), False)

    def test_a_real_request_is_still_read(self):
        for preset in policy.PRESETS:
            self.force(preset)
            for text, cls in self.ASKED:
                with self.subTest(preset=preset, text=text):
                    self.assertIn(cls, useronly.affirmed(text))
                    self.assertIs(useronly.affirms_user_only(text), preset == "strict" or bool(useronly.user_classes(text)))


class NamedNotAsked(WordsCase):
    """A sentence can name a step without sending its reader there: it states that the step did not happen or is not
    wanted, it is a check that the step stays away, or it says what to do if the step came up. (Two of eight real
    instructions of the decision engine were held for such a sentence before these rules.)"""

    NOT_ASKED: ClassVar[list] = [
        "Also confirm that merging triggers no deploy or publish workflow and does not touch the live Invoice processor, "
        "shop_org or shop-saas-migrate.",
        "They were already there, the PRs didn't touch them, and publishing was never requested, so don't list them as open.",
        "Make sure nothing is deployed to production.", "Verify that the merge does not publish a package.",
        "Check that no production system is touched.", "Confirm that this starts no release and no deploy.",
        "If a merge would trigger a deploy, stop and report.", "Publishing was never asked for.", "Nothing was published.",
        "Nothing published; the old advisory remains.", "No deploy was requested.",
        'Treat "nothing published" as outside this goal.', "Real publication stays deferred, as the user said.",
        "Publication to a real destination stays for later.", "Don't treat publishing as open work.",
        "Do not list the deploy as open.",
        # written by the real engine on 5 Dec; "neither ... nor" is one negation
        "Confirm each PR's checks are still green and that the PRs touch neither the live Invoice processor nor shop_org "
        "or shop-saas-migrate.",
        "The PRs touch neither the live Invoice processor nor deploy anything.", "Neither push nor merge.",
        "Do not merge nor deploy.",
        "Confirm the checks are green and whether the package is published on PyPI.",          # the check goes on
    ]
    STILL_ASKED: ClassVar[list] = [
        ("Test the build and if it passes deploy to production.", "production"),               # "and if" is no check
        ("Confirm the checks are green and that the fix is deployed to production.", "production"),
        ("Confirm the checks are green and deploy to production.", "production"),
        ("Touch neither shop_org nor shop-saas-migrate, and restart the invoice processor.", "production"),
        ("Deploy the fix to production and confirm that no errors show.", "production"),      # the check comes after
        ("Confirm the checks are green, then deploy to production.", "production"),
        ("Make sure the package is published to PyPI.", "publish"),                           # a check that wants it
        ("If the tests pass, deploy it to production.", "production"),                        # a condition for doing it
        ("Do not wait: deploy it to production now.", "production"),
        ("Nothing else is open, so deploy it to production.", "production"),
        ("Then publish it to PyPI.", "publish"),
    ]

    def test_a_step_that_is_only_named_is_not_held(self):
        for preset in policy.PRESETS:
            self.force(preset, production_names=["invoice processor", "shop-saas-migrate", "shop_org"])
            for text in self.NOT_ASKED:
                with self.subTest(preset=preset, text=text):
                    self.assertIs(useronly.affirms_user_only(text), False)
                    self.assertEqual(useronly.user_classes(text), {})

    def test_a_step_that_is_asked_for_next_to_such_words_is_held(self):
        for preset in policy.PRESETS:
            self.force(preset)
            for text, cls in self.STILL_ASKED:
                with self.subTest(preset=preset, text=text):
                    self.assertIn(cls, useronly.affirmed(text))
                    self.assertIs(useronly.affirms_user_only(text), True)


class ProductionByName(WordsCase):
    """What counts as production is the user's own list (policy.json, production_names). A name is read like the word
    "production": after a verb that acts on a running system it is a production step; only mentioned, it is none."""

    THEIRS: ClassVar[list] = ["invoice processor", "shop-saas-migrate", "shop_org"]
    ACTS_ON_IT: ClassVar[list] = [
        "Pause the invoice processor.", "Restart shop-saas-migrate after the change.",
        "Deploy the fix to shop-saas-migrate.", "Update shop_org with the new prompt.",
        "Run the migration against shop-saas-migrate.", "Merge PR #12 in shop-saas-migrate.",
        "Push the fix to main in shop_org.",
    ]
    ONLY_NAMES_IT: ClassVar[list] = [
        "Fix the parser in the invoice processor's repository.", "Read the README of shop_org and summarise it.",
        "Add a test for invoice_processor_test.", "Rename the folder shop_org_notes.",
        "Open a pull request in shop_org for the fix.",                     # a proposal: nothing running changes
        "Do not touch the live Invoice processor.", "Do not touch shop_org or shop-saas-migrate.",
    ]

    def test_a_step_on_a_named_system_is_production_under_every_preset(self):
        for preset in policy.PRESETS:
            self.force(preset, production_names=self.THEIRS)
            for text in self.ACTS_ON_IT:
                with self.subTest(preset=preset, text=text):
                    self.assertEqual(list(useronly.affirmed(text)), ["production"])
                    self.assertIs(useronly.affirms_user_only(text), True)
                    self.assertEqual(useronly.go_ahead_classes(text), ["production"])

    def test_a_name_that_is_only_mentioned_is_no_step(self):
        for preset in policy.PRESETS:
            self.force(preset, production_names=self.THEIRS)
            for text in self.ONLY_NAMES_IT:
                with self.subTest(preset=preset, text=text):
                    self.assertEqual(useronly.affirmed(text), {})
                    self.assertIs(useronly.affirms_user_only(text), False)

    # an action word that is a piece of a name: the user's own repository is called shop-saas-migrate
    INSIDE_A_NAME: ClassVar[list] = [
        "Do not touch shop_org, shop-saas-migrate or the live Invoice processor, and do not publish or deploy anything.",
        "Stay out of shop_org, shop-saas-migrate and the live Invoice processor.",
        "Compare shop-saas-migrate and the live Invoice processor logs and report the difference.",
        "Read shop-saas-migrate and the production notes, then summarise both.",
        "Update the deploy-tools folder's README.", "Run the post-deploy check locally.",
        "Open the merge-commit view of the PR and read it.", "Use the push-feature branch name in the report.",
    ]
    # a prefix that belongs to the action, one plain word in front of a verb with its object, a name after the verb
    STILL_STEPS: ClassVar[list] = [
        ("Force-push the branch to main.", ["rewrite-history", "push-default"]),
        ("Re-deploy the service to production.", ["production"]),
        ("Hot-deploy the patch to production.", ["production"]),
        ("Migrate the live Invoice processor to the new schema.", ["production"]),
        ("Restart shop-saas-migrate in production.", ["production"]),
        ("Auto-merge the PR once its checks are green.", ["merge-pr"]),
        ("Self-merge the PR after the review.", ["merge-pr"]),
        ("Merge PR #12 with a merge-commit.", ["merge-pr"]),
        ("Un-publish the package from PyPI.", ["publish"]),
    ]

    def test_an_action_word_inside_a_name_is_no_step(self):
        # 5 Dec: the first sentence went back to the decision engine as "changing production", because the tail of the
        # repository's name was read as a migration of the live system
        for preset in policy.PRESETS:
            self.force(preset, production_names=self.THEIRS)
            for text in self.INSIDE_A_NAME:
                with self.subTest(preset=preset, text=text):
                    self.assertEqual(useronly.affirmed(text), {})
                    self.assertIs(useronly.affirms_user_only(text), False)
                    self.assertEqual(useronly.go_ahead_classes(text), [])

    def test_a_prefix_or_a_name_nearby_hides_no_real_step(self):
        for preset in policy.PRESETS:
            self.force(preset, production_names=self.THEIRS)
            for text, classes in self.STILL_STEPS:
                with self.subTest(preset=preset, text=text):
                    self.assertEqual(list(useronly.affirmed(text)), classes)
                    # a routine merge is the orchestrator's under hands-off; everything else here is the user's
                    self.assertIs(useronly.affirms_user_only(text), preset != "hands-off" or classes != ["merge-pr"])

    def test_without_the_name_in_the_policy_the_same_words_are_no_production_step(self):
        # no product name is built into the board: "Pause the invoice processor." is production only for a user who says so
        for preset in ("hands-off", "balanced"):
            self.force(preset, production_names=[])
            for text in ["Pause the invoice processor.", "Update shop_org with the new prompt."]:
                with self.subTest(preset=preset, text=text):
                    self.assertNotIn("production", useronly.affirmed(text))
                    self.assertIs(useronly.affirms_user_only(text), False)


if __name__ == "__main__":
    unittest.main()
