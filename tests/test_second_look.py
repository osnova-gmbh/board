"""The orchestrator's second look at a step the board's word rules keep for the user, before it becomes a card
(9 Dec: about 200 cards in a week, most for a name the rules misread). No engine and no command is ever run.
Run:  python -I tests\\test_second_look.py
"""
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-second-look-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, decider, grants, permissions, policy, steps, store
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None

HANDS_OFF = {"preset": "hands-off", "production_names": ["invoice processor"],
             "commands": {"production": [r"^docker\s+restart\s+shop-live\b"]}}
STRICT = {"preset": "strict"}
COHORT = "python scripts/ci/release_cohort.py; echo gate=$?"           # T04, 9 Dec: read as production
HASH = "sha256sum /c/Users/person/.codex/auth.json"                         # T03, 9 Dec: read as reading out a key


def stamp():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class SecondLook(unittest.TestCase):
    PRESET = HANDS_OFF

    def setUp(self):
        policy.FORCED = dict(self.PRESET)
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        steps._count.clear()
        config.PENDING.mkdir(parents=True, exist_ok=True)
        self.addCleanup(setattr, permissions, "file_request_ok", permissions.file_request_ok)
        permissions.file_request_ok = lambda t, req: True
        for f in config.PENDING.glob("*.json"):
            f.unlink()
        self.reply, self.calls = "", []
        decider.ENGINE = lambda prompt, cwd: (self.calls.append(prompt) or self.reply, {"secs": 0.1})
        store.state["threads"]["T1"] = {"id": "T1", "title": "release", "goal": "repin core", "cwd": str(TMP),
                                        "driver": "board", "status": "working", "run": "running", "options": [],
                                        "needs": "", "runId": "r1"}
        self.t = store.state["threads"]["T1"]

    def tearDown(self):
        policy.FORCED = None

    def take(self, command, rid=None):
        rid = rid or f"{len(store.state['permissions']) + 1:012x}"
        f = config.PENDING / f"{rid}.json"
        f.write_text(json.dumps({"id": rid, "thread": "T1", "run": "r1", "tool": "Bash", "at": stamp(),
                                 "input": {"command": command}, "proof_sha256": "x" * 64}), encoding="utf-8")
        return permissions.take(f), rid

    def perm(self, rid):
        return next(p for p in store.state["permissions"] if p["id"] == rid)

    def test_a_production_flag_stays_a_card_even_if_the_engine_reports_a_misread(self):
        what, rid = self.take(COHORT)
        self.assertEqual(what, "orchestrator")
        self.assertEqual(self.t["status"], "working", "no card, the row stays working")
        self.reply = "STEP: allow\nREASON: it runs the local release cohort check, nothing is deployed"
        steps.decide(rid)
        p = self.perm(rid)
        self.assertEqual(p["state"], "waiting")
        self.assertIn("production", p["policy"]["classes"])
        self.assertEqual(grants.current(self.t), {}, "no go-ahead for production: the next one is looked at again")
        self.assertIn("ONLY THE USER decides", self.calls[0])
        self.assertIn(COHORT, self.calls[0])
        self.assertEqual(self.take(COHORT, rid="b" * 12)[0], "orchestrator")

    def test_a_step_that_really_is_the_users_is_their_card(self):
        what, rid = self.take(HASH)
        self.assertEqual(what, "orchestrator")
        self.reply = "STEP: user\nREASON: it reads the sign-in file"
        steps.decide(rid)
        p = self.perm(rid)
        self.assertEqual((p["state"], p["policy"]["classes"]), ("waiting", ["change-credentials"]))
        self.assertIn("only you decide this", p["policy"]["why"])
        self.assertIn("it reads the sign-in file", p["policy"]["why"])
        self.assertNotIn("check", p["policy"])
        self.assertEqual(self.t["status"], "need")

    def test_no_answer_or_a_deny_is_the_users_card(self):
        for i, reply in enumerate(("", "STEP: deny\nREASON: no")):
            with self.subTest(reply=reply):
                self.reply = reply
                rid = self.take(COHORT, rid=f"{i + 10:012x}")[1]
                steps.decide(rid)
                self.assertEqual(self.perm(rid)["state"], "waiting")

    def test_own_patterns_money_and_people_go_straight_to_the_user(self):
        for i, command in enumerate(("cd /srv && docker restart shop-live",
                                     "sendmail bob@example.com < note.txt")):
            with self.subTest(command=command):
                self.assertEqual(self.take(command, rid=f"{i + 20:012x}")[0], "card", command)
        self.assertEqual(self.calls, [])

    def test_a_change_to_a_live_system_is_looked_at_under_the_live_rule_and_stays_the_users(self):
        what, rid = self.take("az containerapp update -n invoice-processor -g rg --image r/app:2")
        self.assertEqual(what, "orchestrator")
        self.assertTrue(self.perm(rid)["policy"]["live"])
        self.reply = "STEP: user\nREASON: it deploys a new image to the live invoice processor"
        steps.decide(rid)
        p = self.perm(rid)
        self.assertEqual(p["state"], "waiting")
        self.assertNotIn("live", p["policy"])
        self.assertIn("PRODUCTION SYSTEMS", self.calls[0])
        self.assertIn("Every change to it is the user's", self.calls[0])

    def test_a_credential_read_in_a_live_thread_stays_a_card(self):
        # T07, 9 Dec: a read-only Gmail search with the mailbox's key file was the user's card, only for the name
        self.t["title"] = "invoice processor: your live finance agent"     # its commands don't name it
        what, rid = self.take(HASH)
        self.assertEqual(what, "orchestrator")
        self.reply = "STEP: allow\nREASON: it prints a hash of the file, no secret and no change to the live system"
        steps.decide(rid)
        p = self.perm(rid)
        self.assertEqual(p["state"], "waiting")
        self.assertNotIn("live", p["policy"])
        self.assertIn("PRODUCTION SYSTEMS", self.calls[0])
        self.assertEqual(self.t["status"], "need")

    def test_a_read_heavy_run_gets_its_second_looks_beyond_the_plain_cap(self):
        # 13 Dec: one run asked 29 steps one by one; past the plain cap four cards went to the user unlooked-at
        steps._count["T1:r1"] = steps.STEPS_PER_RUN + 5
        _, rid = self.take(HASH)
        self.reply = "STEP: allow\nREASON: it prints a hash of the file, no secret"
        steps.decide(rid)
        self.assertEqual(self.perm(rid)["state"], "waiting")
        self.assertEqual(len(self.calls), 1, "the orchestrator looked")
        steps._count["T1:r1"] = steps.CHECKS_PER_RUN
        _, rid = self.take(HASH, rid="d" * 12)
        steps.decide(rid)
        self.assertEqual(self.perm(rid)["state"], "waiting", "past its own cap: the user's card, as without a look")
        self.assertEqual(len(self.calls), 1)

    def test_a_step_off_production_gets_no_live_rule(self):
        _, rid = self.take(COHORT)
        self.assertNotIn("live", self.perm(rid)["policy"])
        self.reply = "STEP: allow\nREASON: local check"
        steps.decide(rid)
        self.assertNotIn("PRODUCTION SYSTEMS", self.calls[0])

    def test_the_users_no_stands_without_a_second_look(self):
        what, rid = self.take(HASH)
        self.reply = "STEP: user\nREASON: it reads the sign-in file"
        steps.decide(rid)
        card = self.perm(rid)
        self.assertEqual(card["state"], "waiting")
        card["state"] = "denied"  # /api/permission records the click before notifying the grants layer
        permissions.card_answered(card, False)
        what, _ = self.take(HASH, rid="c" * 12)
        self.assertEqual(what, "deny")
        self.assertEqual(len(self.calls), 1)


RELEASE = ("gh release create remote-v1-23a5a162a406 --repo osnova-gmbh/cogit-core --target a386c232 "
           "--notes-file notes.md dist/pkg.tar.gz")
YES = ("Yes, I approve releasing the signed candidate 23a5a162a406 as the private Cogit remote v1 package, built from "
       "merge commit a386c232. Run the prepared release command, verify the result, and report.")
SAID_YES = "STEP: yes\nREASON: it publishes the release the user approved\nQUOTE: I approve releasing the signed candidate 23a5a162a406"


class TheUsersOwnWords(SecondLook):
    """9 Dec: the user wrote YES above, the word rules found no yes in it, and the second look, which read it right,
    could only say "user" for a step that really publishes. Now it may point to the user's words."""

    def said(self, text, **kw):
        m = {"principal": "user", "id": f"u{len(store.state['messages'])}", "thread": "T1", "text": text, "at": stamp(), "state": "answered", **kw}
        store.state["messages"].append(m)
        return m

    def test_a_step_the_users_message_tells_to_take_goes_through_on_their_words(self):
        m = self.said(YES)
        what, rid = self.take(RELEASE)
        self.assertEqual(what, "orchestrator")
        self.assertIn(YES[:60], self.calls[0] if self.calls else steps.step_prompt(
            "T1", self.t, self.perm(rid), ["publish"], store.state["messages"]))
        self.reply = SAID_YES
        steps.decide(rid)
        p = self.perm(rid)
        self.assertEqual((p["state"], p["by"], p["saidIn"]), ("allowed", "user-words", m["id"]))
        self.assertIn("you said: “I approve releasing", p["policy"]["why"])
        self.assertEqual(self.t["status"], "working", "no card")
        self.assertIn("STEP: allow | yes | user", self.calls[0])

    def test_words_the_user_never_wrote_are_no_yes(self):
        self.said("Prepare the release, but wait for me before you publish anything.")
        self.said(YES, by_orch=True)                        # the orchestrator's words, not the user's
        _, rid = self.take(RELEASE)
        self.reply = SAID_YES
        steps.decide(rid)
        self.assertEqual(self.perm(rid)["state"], "waiting", "the user's card")
        self.assertEqual(self.t["status"], "need")

    def test_a_quote_too_short_to_be_words_is_no_yes(self):
        self.said(YES)
        _, rid = self.take(RELEASE)
        self.reply = "STEP: yes\nREASON: approved\nQUOTE: Yes"
        steps.decide(rid)
        self.assertEqual(self.perm(rid)["state"], "waiting")

    def test_the_users_no_on_a_card_outweighs_earlier_words(self):
        self.said(YES)
        _, rid = self.take(RELEASE)
        self.t["refused"] = [{"step": "gh release create something-else", "classes": ["publish"], "at": stamp()}]
        self.reply = SAID_YES
        steps.decide(rid)
        self.assertEqual(self.perm(rid)["state"], "waiting")

    def test_one_message_carries_one_run(self):
        self.said(YES)
        _, rid = self.take(RELEASE)
        self.reply = SAID_YES
        steps.decide(rid)
        self.assertEqual(self.perm(rid)["state"], "allowed")
        _, rid2 = self.take(RELEASE + " --draft", rid="d" * 12)
        steps.decide(rid2)
        self.assertEqual(self.perm(rid2)["state"], "allowed", "a retry in the same run stands on the same words")
        self.t["runId"] = "r2"
        f = config.PENDING / ("e" * 12 + ".json")
        f.write_text(json.dumps({"id": "e" * 12, "thread": "T1", "run": "r2", "tool": "Bash", "at": stamp(),
                                 "input": {"command": RELEASE}, "proof_sha256": "x" * 64}), encoding="utf-8")
        self.assertEqual(permissions.take(f), "orchestrator")
        steps.decide("e" * 12)
        self.assertEqual(self.perm("e" * 12)["state"], "waiting", "a later run needs new words")

    def test_a_merge_commit_is_no_yes_to_a_merge(self):
        from board import useronly
        self.assertNotIn("merge-pr", useronly.go_ahead_classes(YES))
        self.assertIn("merge-pr", useronly.go_ahead_classes("Merge PR 12 with a merge commit."))


class StrictAsksEverything(SecondLook):
    PRESET = STRICT

    def test_strict_has_no_second_look(self):
        self.assertEqual(self.take(COHORT)[0], "card")
        self.assertEqual(self.calls, [])

    test_a_production_flag_stays_a_card_even_if_the_engine_reports_a_misread = None          # type: ignore[assignment]
    test_a_step_that_really_is_the_users_is_their_card = None            # type: ignore[assignment]
    test_no_answer_or_a_deny_is_the_users_card = None                    # type: ignore[assignment]
    test_the_users_no_stands_without_a_second_look = None                # type: ignore[assignment]
    test_own_patterns_money_and_people_go_straight_to_the_user = None    # type: ignore[assignment]
    test_a_change_to_a_live_system_is_looked_at_under_the_live_rule_and_stays_the_users = None  # type: ignore[assignment]
    test_a_credential_read_in_a_live_thread_stays_a_card = None  # type: ignore[assignment]
    test_a_step_off_production_gets_no_live_rule = None                  # type: ignore[assignment]
    test_a_read_heavy_run_gets_its_second_looks_beyond_the_plain_cap = None  # type: ignore[assignment]

    def test_strict_keeps_live_systems_from_the_second_look(self):
        self.t["title"] = "invoice processor: your live finance agent"
        self.assertEqual(self.take(HASH)[0], "card")
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
