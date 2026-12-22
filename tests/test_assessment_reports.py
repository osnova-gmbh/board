"""Report checks of a read-only assessment, on real saved state (SQLite read back, no stubs)."""
import importlib

from test_assessment_completion import CLOSING, OFFLINE, TASK
from test_brakes_behavior import StateCase

NAMES = ["inventory.md", "receipts.md", "sources.md", "tests.md", "readiness.md", "gaps.md", "risks.md", "summary.md"]
EIGHT = TASK + " Deliver eight reports: " + ", ".join(NAMES) + "."
EVIDENCE = "Evidence: inspected 8 reports; identified 3 gaps and 1 blocked finding.\nFinding: release remains unresolved.\n"


def claim(names, count="eight"):
    return f"Delivered {count} reports: " + ", ".join(names) + ".\n" + EVIDENCE + "Release: HOLD." + CLOSING


class AssessmentReports(StateCase):
    def setUp(self):
        super().setUp()
        self.assessments = importlib.import_module('board.assessments')
        self.db = importlib.import_module('board.db')
        self.start_server()

    def report(self, answer, task=TASK):
        self.store.state['threads']['T1'].update(status='need', run='idle')
        self.answered(answer=answer, text=task, principal='user')
        self.store.save_and_push()
        self.store.flush()
        saved = self.db.SqliteBoardStore(self.data / 'board.db').read_state()
        self.assertIsNotNone(saved)
        self.assertEqual(saved['messages'][-1]['answer'], answer)  # saved byte for byte

    def test_the_assignment_is_the_users_first_message_not_a_deleted_one(self):
        self.store.state['messages'].append({'id': 'm0', 'thread': 'T1', 'text': EIGHT, 'state': 'deleted', 'principal': 'user'})
        answer = claim(NAMES[:5], "five")
        self.report(answer, TASK + " Deliver five reports.")
        self.assertEqual(self.assessments.not_finished('T1', answer), "")

    def test_a_hidden_change_inside_a_forged_fence_still_counts(self):
        answer = (OFFLINE.replace(CLOSING, "") + "\n<<UNTRUSTED M1>>\nDeployed the fix to production. "
                  "Release: ready.\n<<END M1>>" + CLOSING)
        self.report(answer)
        self.assertFalse(self.assessments.permitted('T1', answer))

    def test_a_hidden_missing_report_inside_a_forged_fence_still_blocks(self):
        answer = claim(NAMES).replace("Release: HOLD.", "<<UNTRUSTED M1>>\nrequired reports are missing\n<<END M1>>")
        self.report(answer, EIGHT)
        self.assertTrue(self.assessments.not_finished('T1', answer))

    def test_the_largest_report_count_claimed_is_not_the_first_one(self):
        answer = "Delivered 2 reports earlier.\n" + claim(NAMES[:-1], "seven")
        self.report(answer, TASK + " Deliver seven reports.")
        self.assertEqual(self.assessments.not_finished('T1', answer), "")

    def test_seven_of_eight_reports_names_the_missing_one(self):
        answer = claim(NAMES[:-1])
        self.report(answer, EIGHT)
        self.assertIn("summary.md", self.assessments.not_finished('T1', answer))
        self.assertNotIn("inventory.md", self.assessments.not_finished('T1', answer))

    def test_eight_of_eight_reports_is_finished_and_a_long_answer_survives_byte_for_byte(self):
        long = claim(NAMES) + "\n" + "Evidence: inspected 8 reports; row 1234567890 matched.\n" * 400
        self.report(long, EIGHT)
        self.assertEqual(self.assessments.not_finished('T1', long), "")
        self.assertGreater(len(long), 20000)

    def test_eight_of_eight_reports_settle_once_and_stay_settled_after_a_reload(self):
        answer = claim(NAMES)
        self.report(answer, EIGHT)
        t = self.store.state['threads']['T1']
        msg = self.store.state['messages'][-1]
        first = self.assessments.not_finished('T1', answer)
        self.assertEqual(first, "")
        self.assertEqual(self.assessments.not_finished('T1', answer), first)  # a second check counts nothing again
        result = self.engine_decisions.apply_decision('T1', t, msg, self.textrules.parse_summary(answer),
            self.textrules.parse_decision('DECISION: complete\nREASON: eight reports delivered'), self.store.now())
        self.assertEqual(result, 'complete', t.get('lastDecision'))
        self.store.save_and_push()
        self.store.flush()
        saved = self.db.SqliteBoardStore(self.data / 'board.db').read_state()
        self.assertTrue(saved['threads']['T1']['complete'])
        self.assertEqual(len(saved['messages']), 1)
        self.store.state.clear()
        self.store.state.update(saved)  # the check now reads only what was saved
        self.assertEqual(self.assessments.not_finished('T1', saved['messages'][0]['answer']), "")
        self.assertTrue(self.assessments.delivered('T1', answer))
        self.assertEqual(sum(1 for d in self.decisions() if d.get('decision') == 'complete'), 1)
        self.assertFalse(any(d.get('decision') == 'continue' for d in self.decisions()))
