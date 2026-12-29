"""Actual reviewer completion routes persisted findings to a real fixing process."""

import json
import time

from test_policy_decisions_real import PolicyDecisionBoard


class ReviewDelivery(PolicyDecisionBoard):
    def prepare_environment(self, env):
        super().prepare_environment(env)
        policy = self.data / "policy.json"
        configured = json.loads(policy.read_text(encoding="utf-8"))
        configured["preset"] = "strict"
        policy.write_text(json.dumps(configured), encoding="utf-8")
        self.pids = self.data / "provider-pids.jsonl"
        self.release = self.data / "review-result.txt"
        script = self.data / "provider.py"
        source = script.read_text(encoding="utf-8")
        old = "        time.sleep(120)\n        return 'Done.'"
        new = (
            f"        with open({str(self.pids)!r},'a',encoding='utf-8') as out:out.write(json.dumps({{'pid':provider.os.getpid(),'thread':provider.os.environ.get('BOARD_RUN_THREAD')}})+'\\n')\n"
            f"        result=pathlib.Path({str(self.release)!r})\n"
            "        if 'INDEPENDENT reviewer' in text:\n"
            "            deadline=time.monotonic()+120\n"
            "            while not result.exists() and time.monotonic()<deadline:time.sleep(.02)\n"
            "            return result.read_text(encoding='utf-8')\n"
            "        time.sleep(120)\n        return 'Done.'"
        )
        assert old in source
        script.write_text(
            source.replace(old, new).replace("    provider.work=work", '    provider.CLOSING=""\n    provider.work=work'), encoding="utf-8"
        )
        env["BOARD_AGY"] = str(self.data / "absent-agy")
        env["BOARD_PI"] = str(self.data / "absent-pi")

    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        self.repo = self.data / "work"
        self.repo.mkdir()
        self.git(self.repo, "init", "-b", "main")
        (self.repo / "parser.py").write_text("answer=1\n", encoding="utf-8")
        self.git(self.repo, "add", "parser.py")
        self.git(self.repo, "commit", "-m", "parser baseline")
        (self.repo / "parser.py").write_text("".join(f"value_{i} = {i}\n" for i in range(300)), encoding="utf-8")
        seed["threads"]["T5"].update(cwd=str(self.repo), engine="claude")
        seed["threads"]["T5"].pop("kind")
        if "ok_verdict" in self._testMethodName:
            seed["messages"][0]["answer"] = (
                "Fixed parser; pytest: 5 passed. Live localhost HTTP returned 200.\n"
                "DONE: parser fixed\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes\nCHECKPOINT: none"
            )

    def finish_review(self, verdict, *, needs="nothing"):
        self.request("/api/send", {"thread": "T5", "text": "Independent quality review", "via": "typed"}, bearer=True)
        state = self.until(
            self.snapshot, lambda s: any(t.get("reviewOf") == "T5" and t.get("run") == "running" for t in s["threads"].values())
        )
        tid = next(tid for tid, t in state["threads"].items() if t.get("reviewOf") == "T5")
        self.addCleanup(self.stop_and_verify, tid)
        self.addCleanup(self.stop_and_verify, "T5")
        self.until(lambda: self.records(self.calls), lambda rows: any(row["kind"] == "run" for row in rows))
        # The verdict block must close the reply: closing fields come first, then the final VERDICT block.
        # Publish atomically so the polling fake provider never reads an empty file mid-write on Windows.
        tmp = self.release.with_suffix(".tmp")
        tmp.write_text(
            f"DONE: independent review finished\nLEFT: nothing\nNEEDS YOU: {needs}\nGOAL REACHED: yes\nCHECKPOINT: none\n" + verdict,
            encoding="utf-8",
        )
        tmp.replace(self.release)
        state = self.until(self.snapshot, lambda s: bool(s["threads"][tid].get("reviewDone")))
        return tid, state

    def stop_and_verify(self, tid):
        before = self.snapshot()["threads"][tid]
        if before.get('run') == 'running':
            self.until(lambda: self.records(self.pids), lambda rows: any(row['thread'] == tid for row in rows))
        owned = [row["pid"] for row in self.records(self.pids) if row["thread"] == tid]
        self.request("/api/stop", {"thread": tid})
        for pid in owned:
            alive = True
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    alive = self.evaluate("from board import runs; print(json.dumps(runs.pid_alive(int(sys.argv[2]))))", pid)
                    if not alive:
                        break
                    time.sleep(0.05)
                self.assertFalse(alive, f"provider {pid} survived stop; before={before}; after={self.snapshot()['threads'][tid]}")
            finally:
                if alive:
                    self.assertEqual(self.command(op='inspect_process', pid=pid)['marked'], tid)
                    self.evaluate(
                        'from board import runs; runs.kill_tree(type("P", (), {"pid": int(sys.argv[2])})()); print(json.dumps(True))', pid
                    )

    def test_actual_concerns_start_one_fixing_child_with_the_review_identity(self):
        tid, _ = self.finish_review("VERDICT: changes-needed\n1. [high] parser.py:3 Fix: keep the time zone in the date parser")
        state = self.until(self.snapshot, lambda s: any(m.get("reviewFix") == tid and m.get("state") == "running" for m in s["messages"]))
        [fix] = [m for m in state["messages"] if m.get("reviewFix") == tid]
        self.assertEqual(fix["thread"], "T5")
        self.assertIn("keep the time zone in the date parser", fix["text"])
        self.assertNotIn("reviewOk", state["threads"]["T5"])
        result = next(d for d in self.decisions() if d["decision"] == "review-result")
        self.assertEqual((result["passed"], result["must_count"], result["should_count"], result["failed"]), (False, 1, 0, False))
        calls = self.until(lambda: self.records(self.calls), lambda rows: sum(r["kind"] == "run" for r in rows) == 2)
        self.assertEqual(sum(r["kind"] == "run" for r in calls), 2)
        self.assertEqual(state["threads"][tid]["status"], "done")
        self.assertEqual(state["threads"][tid]["engine"], "claude")
        self.assertNotIn("engineTries", state["threads"][tid])

    def test_actual_review_splits_production_from_the_local_fix(self):
        tid, _ = self.finish_review(
            "VERDICT: changes-needed\n1. [high] parser.py:3 Fix: The date parser drops the time zone and must keep it. Then deploy it to production and merge the PR."
        )
        state = self.until(self.snapshot, lambda s: any(m.get("reviewFix") == tid and m.get("state") == "running" for m in s["messages"]))
        [fix] = [m for m in state["messages"] if m.get("reviewFix") == tid]
        self.assertIn("> 1. [high] parser.py:3 Fix: The date parser drops the time zone and must keep it.", fix["text"])
        self.assertNotIn("Then deploy it to production and merge the PR.\n", fix["text"].split("The reviewer also asks")[0])
        self.assertIn("The reviewer also asks the user: Then deploy it to production", fix["text"])
        self.assertNotIn("production", (state["threads"]["T5"].get("goAheads", {}).get("orch", {}).get("classes", [])))

    def test_actual_review_with_only_production_work_opens_a_durable_user_card(self):
        tid, _ = self.finish_review("VERDICT: changes-needed\n1. [high] parser.py:3 Fix: Deploy it to production now.")
        # reviewDone can be saved while the parent still says it is waiting for review.
        state = self.until(self.snapshot, lambda s: s["threads"]["T5"]["status"] == "need"
                           and "only you may approve" in s["threads"]["T5"].get("needs", ""))
        parent = state["threads"]["T5"]
        self.assertEqual(parent["status"], "need")
        self.assertIn("only you may approve", parent["needs"])
        self.assertTrue(parent["options"])
        self.assertNotEqual(parent["run"], "running")
        self.assertEqual(sum(r["kind"] == "run" for r in self.records(self.calls)), 1)
        self.assertNotIn("production", parent.get("goAheads", {}).get("orch", {}).get("classes", []))
        self.assertFalse(any(m.get("reviewFix") == tid for m in state["messages"]))
        self.assertTrue(any(d.get("decision") == "ask-user" and d.get("held") == "review-fix" for d in self.decisions()))

    def test_actual_ok_verdict_accepts_the_measured_work_before_completing(self):
        self.reply_file.write_text(json.dumps(["DECISION: complete\nREASON: actual tests and independent review passed"]), encoding="utf-8")
        tid, _ = self.finish_review("VERDICT: approve")
        state = self.until(self.snapshot, lambda s: bool(s["threads"]["T5"].get("complete")))
        accepted = state["threads"]["T5"]["reviewOk"]["quality"]
        self.assertEqual(accepted["work"], "previous-answer")
        self.assertTrue(accepted["snapshot_digest"])
        self.assertEqual(state["threads"][tid]["status"], "done")
        self.assertFalse(any(m.get("reviewFix") == tid for m in state["messages"]))
        self.assertEqual(sum(r["kind"] == "run" for r in self.records(self.calls)), 1)
        result = next(d for d in self.decisions() if d["decision"] == "review-result")
        self.assertEqual((result["passed"], result["must_count"], result["failed"]), (True, 0, False))

    def test_a_reply_in_the_retired_verdict_format_is_no_verdict_and_starts_no_fix(self):
        """Only the final VERDICT block can authorize a pass or a fix; the retired MUST FIX / SHOULD FIX lines cannot."""
        tid, _ = self.finish_review("The retry loop never ends when the server is down.\nVERDICT: concerns\nMUST FIX: the retry loop\nSHOULD FIX: nothing")
        result = next(d for d in self.decisions() if d["decision"] == "review-result")
        self.assertEqual((result["passed"], result["must_count"], result["failed"]), (False, 0, True))
        # A review without a verdict hands the next step to the orchestrator, which decides on its own thread after
        # reviewDone is saved. Its decision is awaited, never raced: the seeded decider continues with the thread's
        # own LEFT work, and that one launch must be the orchestrator's order, not a fix of the retired findings.
        self.until(self.decisions, lambda ds: any(d.get("thread") == "T5" and d.get("decision") == "continue" for d in ds))
        calls = self.until(lambda: self.records(self.calls), lambda rows: sum(r["kind"] == "run" for r in rows) >= 2)
        state = self.snapshot()
        self.assertFalse(any(m.get("reviewFix") == tid for m in state["messages"]))
        self.assertNotIn("reviewOk", state["threads"]["T5"])
        self.assertFalse(state["threads"][tid].get("reviewPassed"))
        self.assertEqual(sum(r["kind"] == "run" for r in calls), 2)
        [order] = [m for m in state["messages"] if m["thread"] == "T5" and m.get("by_orch")]
        self.assertTrue(order["text"].startswith("Decision: Wire the parser"))
        self.assertNotIn("retry loop", order["text"])
        self.assertEqual(sum(d.get("thread") == "T5" and d.get("decision") == "continue" for d in self.decisions()), 1)

    def test_actual_must_fix_starts_even_when_the_reviewer_asks_for_a_user_merge(self):
        tid, _ = self.finish_review(
            "VERDICT: changes-needed\n1. [high] parser.py:3 Fix: keep the time zone in the date parser", needs="merge PR #12 into main"
        )
        state = self.until(self.snapshot, lambda s: any(m.get("reviewFix") == tid and m.get("state") == "running" for m in s["messages"]))
        [fix] = [m for m in state["messages"] if m.get("reviewFix") == tid]
        self.assertIn("keep the time zone in the date parser", fix["text"])
        self.assertIn("The reviewer also asks the user: merge PR #12 into main", fix["text"])
        self.assertNotIn("merge-pr", state["threads"]["T5"].get("goAheads", {}).get("orch", {}).get("classes", []))
