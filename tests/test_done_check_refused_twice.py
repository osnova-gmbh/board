"""Repeated done-check failures across guarded and engine continues."""
import subprocess

from real_decisions import RealDecisionCase

from board import decisions as board_decisions

UNPROVEN = ("Updated the handler to return HTTP 200.\nDONE: updated the handler\nLEFT: nothing\n"
            "NEEDS YOU: nothing\nGOAL REACHED: yes")
UNPROVEN_REWORDED = ("The handler now answers HTTP 200; the change is in.\nDONE: handler returns 200\nLEFT: nothing\n"
                     "NEEDS YOU: nothing\nGOAL REACHED: yes")
PROVEN = ("Ran pytest tests/test_a.py (8 passed, 0 failed) and verified HTTP 200 on the live server.\n"
          "DONE: verified\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes")
ENGINE = {"by_orch": True, "orch_kind": "continue", "orch_reason": "prove it live"}
SENT_ON = {"by_orch": True, "orch_kind": "continue",
           "orch_reason": "guarded auto-accept refused (unverified): report does not prove live execution or verification"}


class RefusedTwice(RealDecisionCase):
    def setUp(self):
        super().setUp()
        self.reply = "DECISION: continue\nREASON: prove it live\nMESSAGE: Run the live check of the handler and report its output."

    def test_the_second_refusal_after_the_boards_continue_goes_to_the_orchestrator(self):
        self.answered(answer=UNPROVEN, ago=600)
        kind = self.run_decide(self.answered(answer=UNPROVEN_REWORDED, **SENT_ON))
        self.assertEqual(kind, "handoff")
        self.assertEqual(self.engine_calls, [], "no engine call for a report refused the same way again")
        self.assertEqual(self.started, [])
        t = self.store.state["threads"]["T1"]
        self.assertFalse(t.get("complete"))
        self.assertEqual(t["handoff"]["why"], board_decisions.REFUSED_AGAIN[:200])
        self.assertEqual(t["parked"]["on"], "orchestrator")
        last = self.decisions()[-1]
        self.assertEqual((last["decision"], last["reason"]), ("handoff", board_decisions.REFUSED_AGAIN))
        pending = (self.store.state.get("orchEvents") or {}).get("pending") or []
        self.assertTrue(any(e["thread"] == "T1" and e["decision"] == "handoff" for e in pending), pending)

    def test_engine_continues_and_a_brake_rest_do_not_hide_the_second_refusal(self):
        self.answered(answer=UNPROVEN, ago=2400)
        self.answered(answer=UNPROVEN.replace("yes", "no"), ago=2100, **SENT_ON)
        self.log(ago=1800, decision="rest", rest="brake", reason="10 continues in a row")
        self.answered(answer=UNPROVEN_REWORDED.replace("yes", "no"), ago=300, **ENGINE)
        self.assertEqual(self.run_decide(self.answered(answer=UNPROVEN_REWORDED, **ENGINE)), "handoff")
        self.assertEqual(self.engine_calls, [])
        self.assertEqual(self.started, [])
        self.assertEqual([d["decision"] for d in self.decisions()].count("handoff"), 1)
        pending = self.store.state["orchEvents"]["pending"]
        self.assertEqual(sum(e["decision"] == "handoff" for e in pending), 1)

    def test_findings_repeated_after_an_engine_continue_are_handed_over_once(self):
        finding = "Findings:\nBlocked: sandbox access to the staging endpoint.\n"
        self.answered(answer=finding + UNPROVEN, ago=600)
        self.answered(answer=UNPROVEN.replace("yes", "no"), ago=300, **ENGINE)
        last = self.answered(answer=finding + UNPROVEN_REWORDED, **ENGINE)
        self.assertEqual(self.run_decide(last), "handoff")
        self.assertEqual(self.run_decide(last), "handoff")
        self.assertEqual(self.engine_calls, [])
        self.assertEqual([d["decision"] for d in self.decisions()], ["handoff"])
        self.assertEqual(self.decisions()[0]["reason"], board_decisions.REFUSED_AGAIN)

    def test_only_the_last_four_runs_count(self):
        self.answered(answer=UNPROVEN, ago=1200)
        for ago in (900, 600, 300):
            self.answered(answer=UNPROVEN.replace("yes", "no"), ago=ago, **ENGINE)
        self.assertEqual(self.run_decide(self.answered(answer=UNPROVEN_REWORDED, **ENGINE)), "continue")

    def test_new_commit_between_reports_allows_the_engine_to_continue(self):
        def git(*args):
            return subprocess.check_output(["git", *self.config.GIT_SAFE, "-C", str(self.data),
                                            "-c", "user.name=Board", "-c", "user.email=test@example.org",
                                            *args], text=True).strip()

        git("init", "-q")
        git("commit", "--allow-empty", "-qm", "base")
        self.answered(answer=UNPROVEN, ago=600)
        head = git("rev-parse", "HEAD")
        (self.data / "handler.py").write_text("status = 200", encoding="utf-8")
        git("add", "handler.py")
        git("commit", "-qm", "implement handler")
        last = self.answered(answer=UNPROVEN_REWORDED, continueHead=head, **ENGINE)
        self.assertEqual(self.run_decide(last), "continue")
        self.assertEqual(self.started[0]["continueHead"], git("rev-parse", "HEAD"))

    def test_new_evidence_in_an_intervening_report_breaks_the_loop(self):
        self.answered(answer=UNPROVEN, ago=600)
        self.answered(answer=PROVEN, ago=300, **ENGINE)
        self.assertEqual(self.run_decide(self.answered(answer=UNPROVEN_REWORDED, **ENGINE)), "continue")

    def test_cloud_commit_in_report_breaks_the_loop(self):
        self.answered(answer="Commit abcdef1. " + UNPROVEN, ago=600)
        last = self.answered(answer="Commit abcdef2. " + UNPROVEN_REWORDED, **SENT_ON)
        self.assertEqual(self.run_decide(last), "continue")

    def test_a_first_refusal_is_still_sent_on_once(self):
        self.answered(answer=PROVEN, ago=600)
        self.assertEqual(self.run_decide(self.answered(answer=UNPROVEN, **SENT_ON)), "continue")
        self.assertEqual(len(self.engine_calls), 1)
        self.assertEqual(len(self.started), 1)
        self.assertNotIn("handoff", self.store.state["threads"]["T1"])

    def test_a_run_the_user_started_is_decided_as_usual(self):
        self.answered(answer=UNPROVEN, ago=600)
        self.assertEqual(self.run_decide(self.answered(answer=UNPROVEN_REWORDED)), "continue")
        self.assertEqual(len(self.engine_calls), 1)
        self.assertNotIn("handoff", self.store.state["threads"]["T1"])

    def test_the_timed_accept_hands_a_twice_refused_report_over_instead_of_sending_it_back(self):
        settings = __import__("json").loads(self.config.SETTINGS_FILE.read_text(encoding="utf-8"))
        settings.update(auto_accept_complete=False, auto_accept_complete_after_minutes=1)
        self.config.SETTINGS_FILE.write_text(__import__("json").dumps(settings), encoding="utf-8")
        self.answered(answer=UNPROVEN, ago=900)
        last = self.answered(answer=UNPROVEN_REWORDED, ago=600, **SENT_ON)
        t = self.store.state["threads"]["T1"]
        t.update(status="need", complete=True, completedAt=last["answeredAt"], updated=last["answeredAt"], run="idle")
        self.store.save_and_push()
        before = len(self.store.state["messages"])
        self.assertEqual(self.engine_decisions.auto_accept_due(), [])
        self.assertEqual(len(self.store.state["messages"]), before, "no third send")
        self.assertEqual(self.started, [])
        t = self.store.state["threads"]["T1"]
        self.assertFalse(t.get("complete"))
        self.assertEqual(t["parked"]["on"], "orchestrator")
        self.assertEqual(self.decisions()[-1]["decision"], "handoff")
