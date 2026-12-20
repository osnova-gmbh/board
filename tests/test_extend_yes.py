"""Real grant, permission-peek and decision checks on an isolated Board data directory."""
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-extend-yes-"))
os.environ["BOARD_DATA"] = str(TMP)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, decisions, grants, permissions, policy, store

assert config.DATA == TMP


class ExtendYes(unittest.TestCase):
    def setUp(self):
        policy.FORCED = {"preset": "hands-off"}
        self.addCleanup(setattr, policy, "FORCED", None)
        store.state.clear()
        self.t = {"id": "T1", "goal": "release the packages", "cwd": str(TMP), "runId": "r1", "run": "running"}
        store.state.update(threads={"T1": self.t}, messages=[], permissions=[])

    def peek(self, command):
        return permissions.peek({"thread": "T1", "run": self.t["runId"], "tool": "Bash",
                                 "input": {"command": command}, "at": store.now()})

    def ask(self, cls, again=False):
        return decisions.ask_not_users(self.t, {"decision": "ask-user", "classes": cls,
                                              "ask_user": "May I take this step?"}, again=again)

    def test_held_approval_keeps_the_supervisor_in_the_reason_and_retry(self):
        self.t["askedClasses"] = ["publish"]
        by = "supervisor:remote-agent"
        self.assertEqual(grants.approve_held(self.t, "Yes", by), (["publish"], []))
        for again in (False, True):
            why = self.ask("publish", again=again)
            self.assertIn(by, why)
            note = decisions.returned_note({}, why)
            self.assertIn(by, note)
            self.assertNotIn("the user already said yes", note)
            self.assertNotIn("the user's yes", note)

    def test_held_cleanup_cannot_grant_owner_level_deletion(self):
        self.t["askedClasses"] = ["own-cleanup"]
        self.assertEqual(grants.approve_held(self.t, "Yes", "ORCH"), ([], ["own-cleanup"]))
        self.assertNotIn("own-cleanup", grants.current(self.t))

    def test_user_message_and_card_each_extend_to_further_steps_and_runs(self):
        for source in ("message", "card"):
            with self.subTest(source=source):
                grants.closed(self.t)
                self.t["runId"] = "r1"
                if source == "message":
                    self.t["askedClasses"] = ["publish"]
                    grants.user_spoke(self.t, "Yes", msg_id="u1")
                else:
                    permissions.card_answered({"thread": "T1", "run": "r1", "tool": "Bash", "state": "allowed",
                                               "input": {"command": "npm publish"},
                                               "policy": {"classes": ["publish"]}}, True)
                # Neither command is executed: Board classifies and records its actual permission decision.
                for run, command in (("r1", "npm publish"), ("r2", "npm publish --tag next"), ("r9", "npm publish")):
                    self.t["runId"] = run
                    self.assertTrue(self.peek(command)["allow"])
                    self.assertIn("publish", grants.untouched(self.t))
                    self.assertTrue(self.ask("publish").startswith(decisions.SAID_YES))
                    self.assertTrue(self.ask("publish", again=True).startswith(decisions.SAID_YES))
                self.assertEqual(self.ask("production"), "", "a different kind still asks")
                self.assertFalse(self.peek("az webapp restart --name prod-app --resource-group rg")["allow"])

    def test_orchestrator_approval_extends_only_for_classes_it_controls(self):
        grants.step_allowed(self.t, "r1", ["merge-pr", "production", "rewrite-history"])
        for run in ("r1", "r2", "r9"):
            self.t["runId"] = run
            self.assertTrue(self.peek("gh pr merge 12 --merge")["allow"])
            self.assertFalse(self.peek("az webapp restart --name prod-app --resource-group rg")["allow"])
        self.assertNotIn("rewrite-history", grants.current(self.t))

    def test_sensitive_kinds_require_a_fresh_yes_after_each_step(self):
        for cls in grants.PER_STEP:
            with self.subTest(cls=cls):
                grants.closed(self.t)
                # Use the strict class tier where credentials and small spend are user-only.
                policy.FORCED = {"preset": "hands-off", "classes": {cls: policy.U}}
                self.t["runId"] = "r1"
                self.t["askedClasses"] = [cls]
                grants.user_spoke(self.t, "Yes", msg_id="u1")
                grants.used(self.t, [cls], "r1")
                self.assertEqual(grants.current(self.t).get(cls), "user", "commands of the approved step")
                self.assertEqual(self.ask(cls), "", "a further step still asks")
                self.assertEqual(self.ask(cls, again=True), "")
                grants.renew(self.t, [cls])
                self.t["runId"] = "r2"
                self.assertNotIn(cls, grants.current(self.t))
                self.t["askedClasses"] = [cls]
                grants.user_spoke(self.t, "Yes", msg_id="u2")
                self.assertEqual(grants.current(self.t).get(cls), "user")

    def test_old_always_cards_cannot_bypass_sensitive_boundaries(self):
        policy.FORCED = {"preset": "strict"}
        for cls in grants.PER_STEP:
            with self.subTest(cls=cls):
                self.t["goAheads"] = {"user": {cls: {"at": store.now(), "always": True, "used": "old-run"}}}
                store.state["alwaysAllowed"] = {"classes": {cls: {"always": True}}}
                self.assertNotIn(cls, grants.current(self.t))
                self.assertEqual(permissions.always_kinds({"policy": {"classes": [cls]}}), [])

    def test_mixed_always_card_grants_sensitive_kind_only_for_this_step(self):
        permissions.card_answered({"thread": "T1", "run": "r1", "tool": "Bash", "state": "allowed",
                                   "input": {"command": "npm publish"},
                                   "policy": {"classes": ["publish", "production"]}}, True, always=True)
        self.assertEqual(grants.current(self.t).get("production"), "user")
        self.t["runId"] = "r2"
        self.assertNotIn("production", grants.current(self.t))
        self.assertEqual(grants.current(self.t).get("publish"), "user")

    def test_ordinary_approval_does_not_expire_after_a_day(self):
        grants.user_spoke(self.t, "Publish the package.", at="2020-01-01T00:00:00Z")
        self.t["runId"] = "r99"
        self.assertTrue(self.peek("npm publish")["allow"])

    def test_no_and_close_revoke_standing_approval(self):
        grants.user_spoke(self.t, "Publish the package.")
        self.assertTrue(self.peek("npm publish")["allow"])
        self.t["askedClasses"] = ["publish"]
        grants.user_spoke(self.t, "No")
        self.assertFalse(self.peek("npm publish")["allow"])
        grants.user_spoke(self.t, "Publish the package.")
        grants.closed(self.t)
        self.assertFalse(self.peek("npm publish")["allow"])
