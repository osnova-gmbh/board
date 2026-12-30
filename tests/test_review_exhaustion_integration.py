"""Empty review verdicts reach a durable decision through a real HTTP server, SQLite queue and reviewer processes.

Only the external model executable is a fixture. Dispatch, delivery, re-evaluation, git measurement and persistence
run unchanged. No live data or model service is used.
"""
import json
import time

from test_decision_admission_real import DecisionAdmission

REVIEW = "DECISION: review\nREASON: an independent quality verdict is still missing\nREVIEW: quality"
EMPTY = "I inspected the parser, but this reply ends before the verdict."


class ReviewExhaustion(DecisionAdmission):
    ratio = 0

    def prepare_environment(self, env):
        super().prepare_environment(env)
        self.review_kind = "security" if "security" in self._testMethodName else "quality"
        (self.data / "settings.json").write_text(json.dumps({"agents": "claude", "continuity": {
            "enabled": True, "order": {"review": ["claude"], "work": ["claude"]}, "quota_probes": False}}), encoding="utf-8")
        self.reply_file.write_text(json.dumps([REVIEW.replace("quality", self.review_kind)] * 20), encoding="utf-8")
        self.result = self.data / "review-result.txt"
        reply = "warning: --mode plan has no effect while slash command expansion is disabled." \
            if "plan_warnings" in self._testMethodName else EMPTY
        self.result.write_text(reply, encoding="utf-8")
        script = self.data / "provider.py"
        source = script.read_text(encoding="utf-8")
        old = "        time.sleep(120)\n        return 'Done.'"
        new = ("        if 'INDEPENDENT reviewer' in text:\n"
               f"            return pathlib.Path({str(self.result)!r}).read_text(encoding='utf-8')\n"
               "        time.sleep(120)\n        return 'Done.'")
        assert old in source
        script.write_text(source.replace(old, new).replace("    provider.work=work", '    provider.CLOSING=""\n    provider.work=work'),
                          encoding="utf-8")
        env.update(BOARD_AGY=str(self.data / "absent-agy"), BOARD_PI=str(self.data / "absent-pi"),
                   BOARD_CODEX=str(self.data / "absent-codex"))

    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        self.work_id = "previous-answer"
        self.repo = self.data / "work"
        self.repo.mkdir()
        self.git(self.repo, "init", "-b", "main")
        (self.repo / "parser.py").write_text("value = 1\n", encoding="utf-8")
        self.git(self.repo, "add", "parser.py")
        self.git(self.repo, "commit", "-m", "parser baseline")
        self.head = self.git(self.repo, "rev-parse", "HEAD").strip()
        (self.repo / "parser.py").write_text("".join(f"value_{i} = {i}\n" for i in range(300)), encoding="utf-8")
        seed["threads"]["T5"].update(cwd=str(self.repo), size="large")
        seed["threads"]["T5"].pop("kind")
        seed["messages"][0]["answer"] = (
            "Updated parser.py; pytest: 12 passed. Live HTTP returned 200.\n"
            "DONE: parser fixed\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes\nCHECKPOINT: quality")
        if "read_only" in self._testMethodName:
            (self.repo / "parser.py").write_text("value = 1\n", encoding="utf-8")
            seed["threads"]["T5"]["mode"] = "plan"
            seed["messages"][0].update(
                text="Read-only investigation: inspect parser.py and report the findings.",
                answer="Inspected parser.py; scan returned 0 findings.\n"
                       "DONE: investigation delivered\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes\nCHECKPOINT: quality")
        if "merged" in self._testMethodName:
            self.git(self.repo, "add", "parser.py")
            self.git(self.repo, "commit", "-m", "merged parser")
            self.head = self.git(self.repo, "rev-parse", "HEAD").strip()
            complete = "DECISION: complete\nREASON: parser.py is merged and tests pass, nothing remains"
            self.reply_file.write_text(json.dumps([complete] * 10), encoding="utf-8")
        if "stalled" in self._testMethodName:
            seed["threads"]["T5"]["reviewEmpty"] = {f"{self.review_kind}:{self.head}": 3}
            seed["messages"].append({"id": "spent-request", "thread": "T5", "review": self.review_kind, "state": "answered",
                                     "text": f"Independent {self.review_kind} review", "by_orch": True,
                                     "at": seed["messages"][0]["at"], "answeredAt": seed["messages"][0]["answeredAt"],
                                     "answer": f"No {self.review_kind} review started: 3 reviews of this work ended without a verdict."})
        if "reconciliation" in self._testMethodName:
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 300))
            seed["threads"]["T5"]["gateStarts"] = 2
            for msg in seed["messages"]:
                msg.update(at=stamp, answeredAt=stamp)
        if "completed_verdict" in self._testMethodName:
            seed["messages"][-1]["reviewThread"] = "T7"
            seed["threads"]["T7"] = dict(kind="review", reviewOf="T5", reviewKind="quality", reviewDone=True,
                                         status="done", reviewVerdict="changes-needed", reviewSeen={"head": self.head})
            seed["threads"]["T5"]["reviewFix"] = {"quality": {"must": "Reject invalid parser input"}}
        if self.review_kind == "security":
            # A prior quality pass must never substitute for the missing security verdict.
            seed["threads"]["T5"]["reviewOk"] = {"quality": {
                "work": self.work_id, "head": self.head, "verdict": "approve", "at": seed["messages"][0]["at"]}}
        if "no_progress" in self._testMethodName:
            for n in (1, 2):
                self.work_id = f"evidence-{n}"
                seed["messages"].append({**seed["messages"][0], "id": self.work_id, "by_orch": True,
                                         "principal": "decision-engine", "text": "Confirm the completed evidence."})
            stamp = seed["messages"][0]["at"]
            reason = "no progress: the same DONE twice in a row"
            seed["threads"]["T5"].update(
                limit={"rest": "stuck", "what": "decision", "msg": self.work_id, "until": stamp,
                       "decisionRevision": 0, "why": reason},
                parked={"on": "board", "why": reason, "at": stamp},
                lastDecision={"kind": "park", "words": "rests", "rest": "stuck", "source": "rule", "at": stamp})

    def reviews(self, state):
        return [t for t in state["threads"].values() if t.get("reviewOf") == "T5"]

    def handed_off(self):
        state = self.until(self.snapshot, lambda s: bool(s["threads"]["T5"].get("reviewLimit"))
                           and not s["threads"]["T5"].get("deciding"))
        thread = state["threads"]["T5"]
        self.assertIn("/api/threads/review-limit", thread["handoff"]["item"])
        self.assertEqual(thread["reviewLimit"]["emptyKey"], f"{self.review_kind}:{self.head}")
        self.assertFalse(thread.get("complete"))
        self.assertNotIn(self.review_kind, thread.get("reviewOk") or {})
        self.assertNotIn(self.review_kind, thread.get("gateAccepted") or {})
        self.assertFalse(thread.get("deciding"))
        # Persisting the handoff precedes the asynchronous decision worker releasing its admission slot.
        self.until(lambda: json.loads(self.request("/api/state")[1]),
                   lambda s: bool(s["threads"]["T5"].get("redecidable")))
        return self.snapshot()

    def decide(self):
        return self.command(op="decide", thread="T5", message=self.work_id)["decision"]

    def test_read_only_investigation_with_plan_warnings_reaches_one_decision(self):
        # A startup warning cannot approve an investigation or make its unchanged head eligible for another retry.
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(self.decide(), "review")
        state = self.handed_off()
        children = self.reviews(state)
        self.assertEqual(len(children), 3)
        self.assertTrue(all(child["mode"] == "plan" and child["reviewSeen"]["head"] == self.head for child in children))
        results = [d for d in self.decisions() if d.get("decision") == "review-result"]
        self.assertEqual([d["no_verdict"] for d in results], [1, 2, 3])
        self.assertTrue(all(d["failed"] and not d["passed"] for d in results))
        before, prompts = len(state["messages"]), len(self.records(self.prompts))
        for _ in range(2):
            self.assertEqual(self.decide(), "handoff")
        self.request("/api/redecide", {"threads": ["T5"]})
        state = self.handed_off()
        self.assertEqual(len(self.reviews(state)), 3)
        self.assertEqual(len(state["messages"]), before)
        self.assertEqual(len(self.records(self.prompts)), prompts)
        self.assertEqual(state["threads"]["T5"]["mode"], "plan")
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(sum(d.get("decision") == "handoff" for d in self.decisions()), 1)

    def test_security_scan_completion_without_verdict_reaches_one_decision(self):
        # A completed scan and closing summary are evidence, not an independent security verdict.
        self.result.write_text(
            "Inspected parser.py; security scan returned 0 findings. Scan classification: completed.\n"
            "DONE: security scan complete\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes\nCHECKPOINT: security",
            encoding="utf-8")
        quality = self.snapshot()["threads"]["T5"]["reviewOk"]["quality"]
        self.assertEqual(self.decide(), "review")
        state = self.handed_off()
        self.assertEqual(state["threads"]["T5"]["reviewLimit"]["kind"], "security")
        self.assertEqual(len(self.reviews(state)), 3)
        results = [d for d in self.decisions() if d.get("decision") == "review-result"]
        self.assertEqual([d["no_verdict"] for d in results], [1, 2, 3])
        self.assertTrue(all(d["failed"] and not d["passed"] for d in results))
        before, prompts = len(state["messages"]), len(self.records(self.prompts))
        for _ in range(2):
            self.assertEqual(self.decide(), "handoff")
        self.assertEqual(self.evaluate('from board import settle; print(json.dumps(settle.sweep()))'), [])
        state = self.handed_off()
        self.assertEqual(len(state["messages"]), before)
        self.assertEqual(len(self.reviews(state)), 3)
        self.assertEqual(len(self.records(self.prompts)), prompts)
        self.assertEqual(state["threads"]["T5"]["reviewOk"]["quality"], quality)
        self.assertEqual(sum(d.get("decision") == "handoff" for d in self.decisions()), 1)
        self.assertEqual(sum(e["decision"] == "handoff" for e in state["orchEvents"]["pending"]), 1)

    def test_stalled_merged_security_review_remains_unapproved(self):
        initial = self.snapshot()
        before = len(initial["messages"])
        quality = initial["threads"]["T5"]["reviewOk"]["quality"]
        self.assertEqual(self.git(self.repo, "diff", "--stat"), "")
        self.request("/api/redecide", {"threads": ["T5"]})
        state = self.handed_off()
        self.assertEqual(state["threads"]["T5"]["reviewLimit"]["kind"], "security")
        self.assertEqual(self.decide(), "handoff")
        settled = self.evaluate('from board import settle; print(json.dumps(settle.sweep()))')
        self.assertEqual(settled, [])
        state = self.handed_off()
        self.assertEqual(len(state["messages"]), before)
        self.assertEqual(self.reviews(state), [])
        self.assertEqual(self.records(self.prompts), [])
        self.assertEqual(state["threads"]["T5"]["reviewOk"]["quality"], quality)
        self.assertEqual(sum(d.get("decision") == "handoff" for d in self.decisions()), 1)

    def test_stalled_merged_work_routes_exhaustion_before_no_progress_pause(self):
        before = len(self.snapshot()["messages"])
        self.request("/api/redecide", {"threads": ["T5"]})
        state = self.until(self.snapshot, lambda s: bool(s["threads"]["T5"].get("reviewLimit")) or bool(self.reviews(s)))
        self.assertIn("reviewLimit", state["threads"]["T5"])
        self.handed_off()
        self.assertEqual(self.decide(), "handoff")
        state = self.handed_off()
        self.assertEqual(self.reviews(state), [])
        self.assertEqual(len(state["messages"]), before)
        self.assertNotIn("limit", state["threads"]["T5"])
        self.assertEqual(self.records(self.prompts), [])
        self.assertEqual(sum(d.get("decision") == "handoff" for d in self.decisions()), 1)

    def test_three_empty_verdicts_one_decision_and_a_new_head(self):
        self.assertEqual(self.decide(), "review")
        state = self.handed_off()
        self.assertEqual(len(self.reviews(state)), 3)
        results = [d for d in self.decisions() if d.get("decision") == "review-result"]
        self.assertEqual([d["no_verdict"] for d in results], [1, 2, 3])
        self.assertTrue(all(d["failed"] and not d["passed"] for d in results))
        before = len(state["messages"])
        for _ in range(2):
            self.assertEqual(self.decide(), "handoff")
        state = self.handed_off()
        self.assertEqual(len(state["messages"]), before)
        self.assertEqual(len(self.reviews(state)), 3)
        self.assertEqual(sum(d.get("decision") == "handoff" for d in self.decisions()), 1)
        self.assertEqual(sum(e["decision"] == "handoff" for e in state["orchEvents"]["pending"]), 1)
        # A new git head has a fresh empty-verdict budget. It may launch and record a real verdict.
        self.git(self.repo, "add", "parser.py")
        self.git(self.repo, "commit", "-m", "update parser")
        self.result.write_text("VERDICT: approve", encoding="utf-8")
        self.request("/api/redecide", {"threads": ["T5"]})
        state = self.until(self.snapshot, lambda s: bool(s["threads"]["T5"].get("reviewOk", {}).get("quality"))
                           and not s["threads"]["T5"].get("reviewLimit"))
        self.assertEqual(len(self.reviews(state)), 4)
        self.assertEqual(state["threads"]["T5"]["reviewOk"]["quality"]["verdict"], "approve")
        self.assertNotEqual(state["threads"]["T5"]["reviewOk"]["quality"]["head"], self.head)

    def test_stalled_exhaustion_is_repaired_by_normal_reevaluation(self):
        before = len(self.snapshot()["messages"])
        self.request("/api/redecide", {"threads": ["T5"]})
        self.handed_off()
        self.assertEqual(self.decide(), "handoff")
        state = self.handed_off()
        self.assertEqual(len(state["messages"]), before)
        self.assertEqual(self.reviews(state), [])
        self.assertEqual(sum(d.get("decision") == "handoff" for d in self.decisions()), 1)

    def test_stalled_exhaustion_is_repaired_by_periodic_reconciliation(self):
        before = len(self.snapshot()["messages"])
        self.assertEqual(self.command(op="reconcile")["picked"], ["T5"])
        state = self.handed_off()
        for _ in range(2):
            self.assertEqual(self.command(op="reconcile")["picked"], [])
        state = self.snapshot()
        self.assertEqual(state["threads"]["T5"]["gateStarts"], 2)
        self.assertEqual(len(state["messages"]), before)
        self.assertEqual(self.reviews(state), [])
        self.assertEqual(self.records(self.prompts), [])
        self.assertEqual(sum(d.get("decision") == "handoff" for d in self.decisions()), 1)

    def test_stalled_exhaustion_settle_reconciliation_never_repeats_work(self):
        before = len(self.snapshot()["messages"])
        self.assertEqual(self.command(op="reconcile", settle=True)["picked"], ["T5: review decision"])
        state = self.handed_off()
        for _ in range(2):
            self.assertEqual(self.command(op="reconcile", settle=True)["picked"], [])
        state = self.snapshot()
        self.assertEqual(state["threads"]["T5"]["gateStarts"], 2)
        self.assertEqual(len(state["messages"]), before)
        self.assertEqual(self.reviews(state), [])
        self.assertEqual(self.records(self.prompts), [])
        self.assertFalse(self.records(self.calls))
        self.assertEqual(sum(d.get("decision") == "handoff" for d in self.decisions()), 1)

    def test_stalled_completed_verdict_reconciliation_keeps_findings(self):
        before = self.snapshot()
        self.assertEqual(self.command(op="reconcile")["picked"], [])
        after = self.snapshot()
        self.assertEqual(after["threads"]["T5"], before["threads"]["T5"])
        self.assertEqual(after["messages"], before["messages"])
        self.assertEqual(after["threads"]["T5"]["reviewFix"]["quality"]["must"], "Reject invalid parser input")
        self.assertFalse(after["threads"]["T5"].get("complete"))
        self.assertFalse(self.records(self.prompts))

    def test_stalled_merged_work_reaches_the_same_decision_before_completion(self):
        self.assertEqual(self.git(self.repo, "diff", "--stat"), "")
        self.request("/api/redecide", {"threads": ["T5"]})
        self.handed_off()
        self.assertEqual(self.decide(), "handoff")
        state = self.handed_off()
        self.assertEqual(len(state["messages"]), 2)
        self.assertEqual(self.reviews(state), [])
        self.assertEqual(sum(d.get("decision") == "handoff" for d in self.decisions()), 1)
        # A routine settle must leave the explicit decision pending, even though tests and merge are reported green.
        settled = self.evaluate('from board import settle,store; print(json.dumps(settle.sweep()))')
        self.assertEqual(settled, [])
        self.assertFalse(self.snapshot()["threads"]["T5"].get("complete"))
        # The existing recovery endpoint remains actionable; acceptance requires this explicit decision.
        self.request("/api/threads/review-limit", {"thread": "T5", "decision": "accept", "why": "explicit test decision"})
        thread = self.snapshot()["threads"]["T5"]
        self.assertTrue(thread["complete"])
        self.assertNotIn("reviewLimit", thread)
        self.assertEqual(self.decide(), "complete")

