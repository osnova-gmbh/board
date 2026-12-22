"""Turning the project's own hooks on is never skipping a check, and local work inside a brief is the orchestrator's to
allow. Built from the real decision lines of 22 Dec (fixtures/held_cards_20261222.jsonl): the step check said the
hooksPath step enabled hooks and bypassed nothing, and it still became the user's card; the orchestrator's next step
of editing AGENTS.md as the brief asked was held as "only you may approve". No engine and no command is ever run: the
engine's reply is the one it gave that day.
Run:  python -I tests/test_hooks_on_and_local_work.py
"""
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-hooks-on-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, decider, decisions, grants, permissions, policy, steps, store, textrules
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None

LINES = {d["case"]: d for d in (json.loads(line) for line in
         (HERE / "tests" / "fixtures" / "held_cards_20261222.jsonl").read_text(encoding="utf-8").splitlines())}
HOOKS = LINES["hooks-on"]
# the logged command ends in "…" inside the commit message: the same command, with that message closed
COMMAND = HOOKS["message"].split(' -m "', 1)[0] + ' -m "Keep a review\'s findings when a stop lands while they are being saved"'
REPLY = f"STEP: allow\nREASON: {HOOKS['reason']}"
# the orchestrator's held next step of T26, as its question quoted it, and two more of the same kind from the brief
LOCAL = [LINES["local-work"]["ask_user"].removeprefix("The orchestrator's next step needs your yes: ").removesuffix(" Go ahead?")
         .replace("…", "line stays short."),
         "Check the wording of docs/merge-queue.md against the brief and fix what reads wrong.",
         "Run uv run python -I scripts/pre_pr_check.py --light --touched and report its result."]


def stamp():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class HooksOn(unittest.TestCase):
    def setUp(self):
        policy.FORCED = {"preset": "balanced"}
        self.addCleanup(setattr, policy, "FORCED", None)
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        steps._count.clear()
        config.PENDING.mkdir(parents=True, exist_ok=True)
        self.addCleanup(setattr, permissions, "file_request_ok", permissions.file_request_ok)
        permissions.file_request_ok = lambda t, req: True
        for f in config.PENDING.glob("*.json"):
            f.unlink()
        self.repo = pathlib.Path(tempfile.mkdtemp(prefix="repo-", dir=TMP))
        (self.repo / ".githooks").mkdir()
        (self.repo / ".githooks" / "pre-push").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.reply, self.calls = REPLY, []
        decider.ENGINE = lambda prompt, cwd: (self.calls.append(prompt) or self.reply, {"secs": 0.1})
        store.state["threads"]["T34"] = {"id": "T34", "title": "review publish stop", "goal": "keep a review's findings",
                                         "cwd": str(self.repo), "driver": "board", "status": "working", "run": "running",
                                         "options": [], "needs": "", "runId": "78e87763"}
        self.t = store.state["threads"]["T34"]

    def take(self, command, rid=None):
        rid = rid or f"{len(store.state['permissions']) + 1:012x}"
        f = config.PENDING / f"{rid}.json"
        f.write_text(json.dumps({"id": rid, "thread": "T34", "run": "78e87763", "tool": "Bash", "at": stamp(),
                                 "cwd": str(self.repo), "input": {"command": command}, "proof_sha256": "x" * 64}),
                     encoding="utf-8")
        return permissions.take(f), rid

    def perm(self, rid):
        return next(p for p in store.state["permissions"] if p["id"] == rid)

    def test_the_rules_still_flag_every_hooks_path_write(self):
        self.assertEqual(policy.command_verdict(COMMAND, str(self.repo), {}, set()).classes, ["skip-checks"])

    def test_the_step_checks_yes_to_turning_hooks_on_stands(self):
        what, rid = self.take(COMMAND)
        self.assertEqual(what, "orchestrator", "the second look decides, as on 22 Dec")
        steps.decide(rid)
        p = self.perm(rid)
        self.assertEqual((p["state"], p["by"]), ("allowed", "orchestrator"), "no card for turning hooks on")
        self.assertIn("never fewer: that is not skipping a safety check", self.calls[0])
        self.assertNotIn("skip-checks", grants.current(self.t), "one command, no go-ahead for skipping checks")

    def test_pointing_hooks_elsewhere_stays_the_users_card(self):
        for bad in ("git config core.hooksPath /dev/null && git commit -q -m x",
                    "git config --global core.hooksPath .githooks",
                    "git config core.hooksPath ../other/hooks",
                    "git config core.hooksPath missing-folder",
                    "git config core.hooksPath .githooks && git commit --no-verify -q -m x"):
            with self.subTest(bad):
                self.assertFalse(policy.turns_hooks_on(bad, str(self.repo)))
                what, rid = self.take(bad)
                if what == "orchestrator":
                    steps.decide(rid)
                    self.assertEqual(self.perm(rid)["state"], "waiting", "the user's card, whatever the engine said")
                else:
                    self.assertIn(what, ("card", "deny"))

    def test_turning_hooks_on_is_recognised_only_inside_the_repository(self):
        self.assertTrue(policy.turns_hooks_on(COMMAND, str(self.repo)))
        self.assertTrue(policy.turns_hooks_on("git config core.hooksPath .githooks", str(self.repo)))
        self.assertFalse(policy.turns_hooks_on("git config core.hooksPath .githooks", ""))
        self.assertFalse(policy.turns_hooks_on("git status", str(self.repo)))


class LocalWorkIsTheOrchestrators(unittest.TestCase):
    def setUp(self):
        policy.FORCED = {"preset": "balanced"}
        self.addCleanup(setattr, policy, "FORCED", None)

    def test_local_next_steps_of_the_brief_need_no_yes_of_the_users(self):
        for step in LOCAL:
            with self.subTest(step[:40]):
                self.assertEqual(grants.missing({"id": "T26"}, step), {})

    def test_the_decision_prompt_says_local_work_is_the_orchestrators(self):
        for words in ("editing a file in the thread's own folder that its brief asks to change (AGENTS.md too)",
                      "the light pre-PR check", "checking a doc's wording", "name no class of the user's for them",
                      "git config core.hooksPath .githooks) skips no check"):
            self.assertIn(words, decisions.LOCAL_WORK)
        store.state.clear()
        store.state.update({"threads": {"T26": {"id": "T26", "title": "neutral provider names", "goal": "fold the rule in",
                                                "cwd": str(TMP), "status": "working", "run": "idle", "options": [],
                                                "needs": ""}}, "messages": [], "permissions": []})
        report = LINES["local-work"]["inputs"]
        answer = (f"DONE: {report['done']}\nLEFT: {report['left']}\nNEEDS YOU: nothing\nGOAL REACHED: yes\n"
                  "CHECKPOINT: none")
        m = {"id": "m1", "thread": "T26", "text": "go", "at": stamp(), "state": "answered", "answer": answer,
             "startedAt": stamp(), "answeredAt": stamp()}
        store.state["messages"].append(m)
        relayed = {"id": "m2", "thread": "T26", "text": "Yes, count it as mine.", "at": stamp(), "state": "answered",
                   "principal": "supervisor:claude-desktop", "relay": "claude-desktop"}
        store.state["messages"].append(relayed)
        built = decisions.engine_prompt("T26", store.state["threads"]["T26"], m, textrules.parse_summary(answer),
                                        store.state["messages"], [])
        self.assertIn(decisions.LOCAL_WORK, built)
        self.assertIn("(supervisor:claude-desktop): Yes, count it as mine.", built)
        self.assertIn("never that the user did", built)
        prompt = (HERE / "prompts" / "orchestrator-prompt.md").read_text(encoding="utf-8")
        self.assertIn("Local work inside a thread's brief", prompt)
        self.assertIn("never hold it for the user", prompt)
        self.assertIn("counts as the user's for that thread", prompt)


if __name__ == "__main__":
    unittest.main()
