"""Intentional instruction lint; these spelling contracts make no workflow claim."""

import importlib
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_real_http_lifecycle import BoardCase


class CIInstructionContracts(BoardCase):
    def test_ci_instructions_retain_postmerge_watch_and_recovery_contracts(self):
        policy = importlib.import_module("board.policy")
        prompts = importlib.import_module("board.prompts")
        root = Path(__file__).resolve().parents[2]
        thread = prompts.rules()
        orch = (root / "prompts/orchestrator-prompt.md").read_text(encoding="utf-8")
        rule = policy.REPO_STEPS["admin-merge"]["agent"]
        contracts = [
            (thread, "gh run list --branch main --limit 1"),
            (thread, "gh run watch"),
            (
                thread,
                "If that run was cancelled because a newer merge superseded it, watch the next run of main that "
                "contains your merge commit and report that result.",
            ),
            (thread, "merge main into your branch, push, wait for green, then merge"),
            (orch, "CI watch (board, HH:MM):"),
            (orch, "open a fix thread"),
            (orch, "gh run list --branch main --limit 1"),
            (
                orch,
                "if that run was cancelled because a newer merge superseded it, it watches the next run of main "
                "that contains its merge commit",
            ),
            (orch, "merge main into your branch, wait for green, then merge"),
            (rule, "be apart from it"),
            (rule, "merge main into your branch"),
        ]
        for text, phrase in contracts:
            with self.subTest(contract=phrase):
                self.assertIn(phrase, text)
