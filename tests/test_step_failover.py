"""Command approvals share course-decision continuity, while keeping every permission guard."""
import json
import os
import pathlib
import sys
import tempfile
import unittest
from typing import Any
from unittest.mock import patch

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-step-failover-"))
os.environ["BOARD_DATA"] = str(TMP)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import agents, config, continuity, decider, permissions, policy, steps, store

assert config.DATA == TMP, "tests must never touch the real data folder"
LIMIT = ("", {"usage_limit": "unknown time", "error": "usage limit", "cost_usd": 0.02})
ALLOW = "STEP: allow\nREASON: the task's own pull request has passed its checks"
DENY = "STEP: deny\nREASON: the checks have failed\nSAY: Fix the failing checks first."


class StepFailover(unittest.TestCase):
    def setUp(self) -> None:
        store.state.clear()
        store.state.update(threads={}, messages=[], permissions=[], accounts={})
        store.procs.clear()
        steps._count.clear()
        self.cfg: dict[str, Any] = {"enabled": True, "order": {"decider": ["claude", "codex", "pi"]}}
        setting = config.setting
        self.patch(config, "setting", lambda name, default=None: self.cfg if name == "continuity" else setting(name, default))
        self.patch(agents, "agents_engine", lambda: "claude")
        self.patch(policy, "FORCED", {"preset": "hands-off"})
        self.patch(continuity, "over_cap", lambda name: False)
        self.patch(continuity, "model_unavailable", lambda name: False)
        self.patch(decider, "ENGINE", lambda prompt, cwd: LIMIT)
        self.calls: list[str] = []
        self.replies: dict[str, Any] = {"codex": (ALLOW, {"cost_usd": 0.13}), "pi": (ALLOW, {})}
        self.patch(decider, "FALLBACKS", {name: self.runner(name) for name in self.replies})
        self.answers: list[tuple[str, bool]] = []
        self.patch(permissions, "answer_file", lambda req, allow, message=None: self.answers.append((req["id"], allow)))
        self.patch(store, "save_and_push", lambda *a, **k: None)
        store.DECISIONS_LOG.unlink(missing_ok=True)
        self.thread = {"id": "T413", "title": "retry invoices", "cwd": str(TMP), "goal": "open the tested PR",
                       "status": "need", "run": "running", "runId": "r1"}
        store.state["threads"]["T413"] = self.thread
        store.procs["T413"] = object()  # approval occurs during a run, not between runs
        self.req: dict[str, Any] = {"id": "a" * 12, "thread": "T413", "run": "r1", "state": "deciding", "tool": "Bash",
                                    "input": {"command": "gh pr create"}, "policy": {"classes": ["flagged-step"]}}
        store.state["permissions"].append(self.req)

    def tearDown(self) -> None:
        store.procs.clear()

    def patch(self, obj: Any, name: str, value: Any) -> None:
        p = patch.object(obj, name, value)
        p.start()
        self.addCleanup(p.stop)

    def runner(self, name: str) -> Any:
        def run(prompt: str, cwd: str) -> Any:
            self.calls.append(name)
            self.assertIn("STEP:", prompt)
            self.assertEqual(cwd, str(TMP))
            reply = self.replies[name]
            if isinstance(reply, Exception):
                raise reply
            return reply
        return run

    def decide(self) -> None:
        steps.decide(self.req["id"])

    def logs(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines()]

    def test_claude_limit_uses_codex_during_running_command_and_counts_cost_once(self) -> None:
        self.decide()
        self.assertEqual((self.req["state"], self.calls, self.answers), ("allowed", ["codex"], [(self.req["id"], True)]))
        self.assertTrue(continuity.is_out("claude"))
        logs = self.logs()
        self.assertEqual(sum(float(d.get("cost_usd") or 0) for d in logs), 0.15)
        self.assertEqual(logs[-1]["cost_in"], "engine-fallback")
        self.assertEqual(logs[-2]["inputs"], {"run": "r1", "request": self.req["id"]})

    def test_codex_real_denial_is_final_and_does_not_try_pi(self) -> None:
        self.replies["codex"] = DENY, {}
        self.decide()
        self.assertEqual((self.req["state"], self.calls), ("denied", ["codex"]))
        self.assertIn("Fix the failing checks", self.req["message"])

    def test_primary_real_denial_never_fails_over(self) -> None:
        self.patch(decider, "ENGINE", lambda prompt, cwd: (DENY, {}))
        self.decide()
        self.assertEqual((self.req["state"], self.calls), ("denied", []))

    def test_known_out_claude_is_skipped_without_a_primary_call(self) -> None:
        continuity.mark_out({"engine": "claude", "kind": "limit", "when": "", "until": "2099-01-01T00:00:00Z"})
        primary = unittest.mock.Mock(side_effect=AssertionError("known-out Claude must not be called"))
        self.patch(decider, "run_engine_claude", primary)
        self.patch(decider, "ENGINE", decider.run_engine)
        self.decide()
        self.assertEqual((self.req["state"], self.calls), ("allowed", ["codex"]))
        primary.assert_not_called()

    def test_expired_limit_tries_primary_again(self) -> None:
        continuity.mark_out({"engine": "claude", "kind": "limit", "when": "", "until": "2000-01-01T00:00:00Z"})
        primary = unittest.mock.Mock(return_value=(ALLOW, {}))
        self.patch(decider, "run_engine_claude", primary)
        self.patch(decider, "ENGINE", decider.run_engine)
        self.decide()
        self.assertEqual((self.req["state"], self.calls), ("allowed", []))
        primary.assert_called_once()

    def test_bad_step_protocol_and_exception_move_to_next_configured_engine(self) -> None:
        for reply in [("DECISION: continue\nREASON: local", {}), RuntimeError("Codex unavailable")]:
            with self.subTest(reply=reply):
                self.req["state"] = "deciding"
                self.calls.clear()
                self.replies["codex"] = reply
                self.decide()
                self.assertEqual((self.req["state"], self.calls), ("allowed", ["codex", "pi"]))

    def test_all_engines_out_fail_closed_without_loop(self) -> None:
        self.replies.update(codex=LIMIT, pi=LIMIT)
        self.decide()
        self.assertEqual((self.req["state"], self.calls), ("denied", ["codex", "pi"]))
        self.assertEqual(self.answers, [(self.req["id"], False)])
        self.assertEqual(sum(float(d.get("cost_usd") or 0) for d in self.logs()), 0.06)

    def test_continuity_off_preserves_fail_closed_policy(self) -> None:
        self.cfg["enabled"] = False
        self.decide()
        self.assertEqual((self.req["state"], self.calls), ("denied", []))

    def test_fallback_user_only_class_stays_a_user_card(self) -> None:
        self.replies["codex"] = "STEP: user\nCLASS: production\nREASON: changes live invoices", {}
        self.decide()
        self.assertEqual((self.req["state"], self.calls, self.answers), ("waiting", ["codex"], []))
        self.assertEqual(self.req["policy"]["classes"], ["production"])

    def test_second_look_without_real_user_quote_stays_a_user_card(self) -> None:
        self.req["policy"] = {"check": True, "classes": ["production"]}
        self.replies["codex"] = "STEP: yes\nQUOTE: deploy the changes to production\nREASON: user approved", {}
        self.decide()
        self.assertEqual((self.req["state"], self.answers), ("waiting", []))

    def test_answered_request_is_not_overwritten_after_fallback(self) -> None:
        def answered(prompt: str, cwd: str) -> tuple[str, dict[str, Any]]:
            self.req["state"] = "denied"
            return ALLOW, {}
        self.patch(decider, "FALLBACKS", {"codex": answered})
        self.decide()
        self.assertEqual((self.req["state"], self.answers), ("denied", []))

    def test_command_worktree_reaches_decider_without_changing_thread_ownership(self) -> None:
        worktree = str(TMP / "isolated-worktree")
        self.req["cwd"] = worktree
        seen: list[tuple[str, str]] = []
        self.patch(decider, "ENGINE", lambda prompt, cwd: seen.append((prompt, cwd)) or (ALLOW, {}))
        self.decide()
        self.assertEqual(seen[0][1], worktree)
        self.assertIn("Actual command working folder (context only, not permission)", seen[0][0])
        self.assertIn(worktree, seen[0][0])
        self.assertEqual(self.thread["cwd"], str(TMP))
        self.assertEqual(self.req["state"], "allowed")

    def test_bad_or_network_command_folder_never_changes_decider_context(self) -> None:
        for cwd in [None, {}, 42, "", "\\\\server\\share"]:
            with self.subTest(cwd=cwd):
                self.assertEqual(steps.execution_cwd(dict(self.req, cwd=cwd), self.thread), str(TMP))


if __name__ == "__main__":
    unittest.main()
