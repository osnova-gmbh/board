"""A production name in policy.json may carry its own decider: {"name": "invoice processor", "decider":
"orchestrator"} opens that one system to the orchestrator while plain names keep the class's decider (production
steps in ai_org and cogit-saas-migrate stay the user's). No command is ever run.
Run:  python -I tests\\test_production_name_deciders.py
"""
import json
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-name-deciders-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, policy
assert config.DATA == TMP, "tests must never touch the real data folder"

OPENED = {"preset": "hands-off", "classes": {"production": "user"},
          "production_names": [{"name": "invoice processor", "decider": "orchestrator"}, "cogit-saas-migrate", "ai_org"]}
PLAIN = {"preset": "hands-off", "classes": {"production": "user"},
         "production_names": ["invoice processor", "cogit-saas-migrate", "ai_org"]}


class Base(unittest.TestCase):
    POLICY = OPENED

    def setUp(self):
        policy.FORCED = dict(self.POLICY)
        self.addCleanup(setattr, policy, "FORCED", None)

    def verdict(self, command):
        v = policy.command_verdict(command, str(TMP))
        return v.action, list(v.need)


class OneNameOpened(Base):
    def test_the_opened_system_goes_to_the_orchestrator(self):
        for command in ("docker restart invoice-processor-api", "kubectl rollout restart deployment/invoice-processor"):
            with self.subTest(command=command):
                self.assertEqual(self.verdict(command), ("orchestrator", ["production"]))

    def test_the_other_production_names_still_reach_the_user(self):
        for command in ("docker restart ai_org-api", "kubectl rollout restart deployment/cogit-saas-migrate",
                        "docker restart invoice-processor-api ai_org-api"):
            with self.subTest(command=command):
                self.assertEqual(self.verdict(command), ("user", ["production"]))

    def test_the_word_production_itself_keeps_the_class_decider(self):
        self.assertEqual(self.verdict("kubectl rollout restart deployment/invoice-processor -n production"),
                         ("user", ["production"]))

    def test_the_names_and_their_deciders_load(self):
        pol = policy.load()
        self.assertEqual(pol["production_names"], ["invoice processor", "cogit-saas-migrate", "ai_org"])
        self.assertEqual(pol["name_deciders"], {"invoice processor": "orchestrator"})
        self.assertEqual(pol["problems"], [])
        self.assertTrue(policy.prod_name("restart the invoice-processor", pol), "still a production name")

    def test_a_decider_of_its_own_must_be_the_orchestrator_or_the_user(self):
        for bad in ({"name": "shop", "decider": "thread"}, {"name": "shop", "decider": "anyone"}, {"decider": "user"}):
            with self.subTest(entry=bad):
                policy.FORCED = {**OPENED, "production_names": [bad, "ai_org"]}
                pol = policy.load()
                self.assertEqual(pol["name_deciders"], {})
                self.assertTrue(any("production_names" in p for p in pol["problems"]))


class PlainNamesAsBefore(Base):
    POLICY = PLAIN

    def test_every_plain_name_keeps_the_class_decider(self):
        for command in ("docker restart invoice-processor-api", "docker restart ai_org-api"):
            with self.subTest(command=command):
                self.assertEqual(self.verdict(command), ("user", ["production"]))
        self.assertEqual(policy.load()["name_deciders"], {})


class ThePageKeepsADecider(unittest.TestCase):
    def test_saving_the_names_from_the_page_keeps_the_decider_of_a_name(self):
        raw = {"preset": "hands-off", "production_names": [{"name": "invoice processor", "decider": "orchestrator"}, "ai_org"]}
        f = TMP / "policy.json"
        f.write_text(json.dumps(raw), encoding="utf-8")
        saved = policy.POLICY_FILE, os.environ.pop("BOARD_POLICY", None)
        policy.POLICY_FILE = f
        self.addCleanup(setattr, policy, "POLICY_FILE", saved[0])
        if saved[1] is not None:
            self.addCleanup(os.environ.__setitem__, "BOARD_POLICY", saved[1])
        self.assertEqual(policy.save({"production_names": ["Invoice Processor", "ai_org", "shop"]}), "")
        written = json.loads(f.read_text(encoding="utf-8"))["production_names"]
        self.assertEqual(written, [{"name": "Invoice Processor", "decider": "orchestrator"}, "ai_org", "shop"])
        self.assertEqual(policy.load()["name_deciders"], {"invoice processor": "orchestrator"})


if __name__ == "__main__":
    unittest.main()
