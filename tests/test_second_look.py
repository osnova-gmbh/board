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
HASH = "sha256sum /c/Users/me/.codex/auth.json"                         # T03, 9 Dec: read as reading out a key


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

    def test_a_misread_step_goes_through_once_without_a_card(self):
        what, rid = self.take(COHORT)
        self.assertEqual(what, "orchestrator")
        self.assertEqual(self.t["status"], "working", "no card, the row stays working")
        self.reply = "STEP: allow\nREASON: it runs the local release cohort check, nothing is deployed"
        steps.decide(rid)
        p = self.perm(rid)
        self.assertEqual((p["state"], p["by"]), ("allowed", "orchestrator"))
        self.assertIn("release cohort check", p["policy"]["why"])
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

    def test_live_systems_own_patterns_money_and_people_go_straight_to_the_user(self):
        for i, command in enumerate(("az containerapp update -n invoice-processor -g rg --image r/app:2",
                                     "cd /srv && docker restart shop-live",
                                     "sendmail bob@example.com < note.txt")):
            with self.subTest(command=command):
                self.assertEqual(self.take(command, rid=f"{i + 20:012x}")[0], "card", command)
        self.assertEqual(self.calls, [])

    def test_a_thread_about_a_live_system_gets_no_second_look(self):
        self.t["title"] = "invoice processor: your live finance agent"     # T07: its commands don't name it
        self.assertEqual(self.take(HASH)[0], "card")
        self.assertEqual(self.calls, [])

    def test_the_users_no_stands_without_a_second_look(self):
        what, rid = self.take(HASH)
        self.reply = "STEP: user\nREASON: it reads the sign-in file"
        steps.decide(rid)
        permissions.card_answered(self.perm(rid), False)
        what, _ = self.take(HASH, rid="c" * 12)
        self.assertEqual(what, "deny")
        self.assertEqual(len(self.calls), 1)


class StrictAsksEverything(SecondLook):
    PRESET = STRICT

    def test_strict_has_no_second_look(self):
        self.assertEqual(self.take(COHORT)[0], "card")
        self.assertEqual(self.calls, [])

    test_a_misread_step_goes_through_once_without_a_card = None          # type: ignore[assignment]
    test_a_step_that_really_is_the_users_is_their_card = None            # type: ignore[assignment]
    test_no_answer_or_a_deny_is_the_users_card = None                    # type: ignore[assignment]
    test_the_users_no_stands_without_a_second_look = None                # type: ignore[assignment]
    test_live_systems_own_patterns_money_and_people_go_straight_to_the_user = None  # type: ignore[assignment]
    test_a_thread_about_a_live_system_gets_no_second_look = None         # type: ignore[assignment]


if __name__ == "__main__":
    unittest.main()
