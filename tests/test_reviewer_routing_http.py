"""Configured independent reviewer routing reaches a real read-only Codex child."""

import json
import os
from pathlib import Path

from fixtures.continuity.stand_in import make_python_cli
from test_policy_decisions_real import PolicyDecisionBoard


class ReviewerRouting(PolicyDecisionBoard):
    def prepare_environment(self, env):
        super().prepare_environment(env)
        self.receipt = self.data / "codex-review.json"
        provider = self.data / "codex.py"
        provider.write_text(
            f"""import json,pathlib,sys,time
if '--version' in sys.argv:
    print('codex-cli 99.0.0');sys.exit(0)
if '--help' in sys.argv:
    print('exec --json --sandbox');sys.exit(0)
text=sys.stdin.read()
receipt=pathlib.Path({str(self.receipt)!r})
temporary=receipt.with_suffix('.tmp')
temporary.write_text(json.dumps({{'argv':sys.argv[1:],'stdin':text,'cwd':str(pathlib.Path.cwd())}}),encoding='utf-8')
temporary.replace(receipt)
print(json.dumps({{'type':'thread.started','thread_id':'review-provider-session'}}),flush=True)
time.sleep(120)
""",
            encoding="utf-8",
        )
        env.update(
            BOARD_AGY=str(self.data / "absent-agy"),
            BOARD_PI=str(self.data / "absent-pi"),
        )
        make_python_cli(self.data / "codex-bin", provider, name="codex")
        for helper in ("codex-command-runner", "codex-windows-sandbox-setup"):
            make_python_cli(self.data / "codex-bin", provider, name=helper)
        env["BOARD_AGY"] = str(self.data / "absent-agy")
        env["PATH"] = str(self.data / "codex-bin") + os.pathsep + env["PATH"]
        settings = self.data / "settings.json"
        values = json.loads(settings.read_text(encoding="utf-8"))
        values.update(
            review_routing={"mode": "matrix", "matrix": {"claude": "codex"}}, codex_model_large="gpt-5.4", codex_effort_large="medium"
        )
        settings.write_text(json.dumps(values), encoding="utf-8")

    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        self.repo = self.data / "work"
        self.repo.mkdir()
        self.git(self.repo, "init", "-b", "main")
        source = self.repo / "parser.py"
        source.write_text("answer = 1\n", encoding="utf-8")
        self.git(self.repo, "add", "parser.py")
        self.git(self.repo, "commit", "-m", "parser baseline")
        source.write_text("".join(f"value_{i} = {i}\n" for i in range(300)), encoding="utf-8")
        seed["threads"]["T5"].update(cwd=str(self.repo), engine="claude")
        seed["threads"]["T5"].pop("kind")
        seed["messages"][0]["answer"] = (
            "Fixed parser, pytest: 5 passed. Live localhost HTTP returned 200.\n"
            "DONE: parser fixed\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes\nCHECKPOINT: none"
        )

    def test_real_measured_gate_uses_configured_independent_model_and_read_only_sandbox(self):
        self.reply_file.write_text(json.dumps(["DECISION: complete\nREASON: actual parser and CLI checks passed"]), encoding="utf-8")
        self.assertEqual(self.command(op="decide", thread="T5", message="previous-answer")["decision"], "review")
        call = self.until(lambda: json.loads(self.receipt.read_text(encoding="utf-8")) if self.receipt.exists() else None, bool)
        state = self.snapshot()
        tid, child = next((tid, t) for tid, t in state["threads"].items() if t.get("reviewOf") == "T5")
        self.addCleanup(self.request, "/api/stop", {"thread": tid})
        args = call["argv"]
        self.assertEqual((child["engine"], child["model"], child["effort"]), ("codex", "gpt-5.4", "medium"))
        self.assertEqual(args[args.index("-m") + 1], "gpt-5.4")
        self.assertIn("model_reasoning_effort=medium", args)
        self.assertEqual(args[args.index("-s") + 1], "read-only")
        self.assertEqual(args[-1], "-")
        self.assertIn("INDEPENDENT reviewer", call["stdin"])
        self.assertNotIn("INDEPENDENT reviewer", " ".join(args))
        self.assertTrue(self.repo.samefile(Path(call["cwd"])))
        self.assertTrue(child["reviewSeen"]["snapshot_digest"])
        self.assertEqual(state["threads"]["T5"]["waitingReview"], tid)
        self.assertEqual(state["threads"]["T5"]["gateStarts"], 1)
        self.assertFalse(state["threads"]["T5"].get("complete"))
