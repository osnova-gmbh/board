"""Delivered assessment findings through real decisions, HTTP, queue and SQLite.

Sanitized task-brief examples, not retained production threads. No completion,
queue, storage, network or provider function is replaced. A real Windows-helper
dependency keeps negative-case continuations queued without launching providers.
"""
import importlib

from test_brakes_behavior import StateCase


TASK = ("Conduct a read-only assessment of the installed skills. Blocked findings are acceptable. "
        "Deliver evidence and findings. Do not modify code or settings.")
CLOSING = "\nDONE: assessment delivered\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
OFFLINE = ("Evidence: executed offline discovery; observed 10 enabled skills, 7 valid receipt pairs and 25 files matched pinned source.\n"
           "Evidence: executed pytest; observed 76 passed, 1 failed (evidence identifier mismatch).\n"
           "Finding: evidence identifier check failed at inventory.md:42; release remains unresolved.\n"
           "Release: HOLD.\nLive queue trial was not run: this is a read-only assessment." + CLOSING)
REPORTS = ("Delivered five reports: inventory.md, receipts.md, sources.md, tests.md, readiness.md.\n"
           "Evidence: inspected 5 reports; identified 4 gaps and 1 blocked finding.\n"
           "Finding: live queue verification was not performed; deployment access is absent.\nRelease: HOLD." + CLOSING)


class AssessmentCompletion(StateCase):
    def setUp(self):
        super().setUp()
        self.assessments = importlib.import_module('board.assessments')
        self.summaries = importlib.import_module('board.summaries')
        self.db = importlib.import_module('board.db')
        self.start_server()

    def report(self, answer=OFFLINE, task=TASK, **fields):
        t = self.store.state['threads']['T1']
        t.update(status='need', run='idle', **fields)
        msg = self.answered(answer=answer, text=task, principal='user')
        return t, msg

    def readback(self):
        self.store.save_and_push()
        self.store.flush()
        live = self.api('state')['threads']['T1']
        saved = self.db.SqliteBoardStore(self.data / 'board.db').read_state()
        self.assertIsNotNone(saved)
        self.assertEqual(live.get('complete'), saved['threads']['T1'].get('complete'))
        self.assertEqual(live['status'], saved['threads']['T1']['status'])
        return live, saved

    def test_offline_adverse_evidence_completes_assessment_without_releasing_subject(self):
        t, msg = self.report()
        # Diagnose both unchanged context-free predicates on the same real input.
        self.assertTrue(self.textrules.verification_gap(OFFLINE))
        self.assertFalse(self.engine_decisions.has_live_verification_proof(OFFLINE))
        self.assertTrue(self.assessments.delivered('T1', OFFLINE))
        self.assertEqual(self.engine_decisions.auto_accept_guard_violation('T1', t, OFFLINE), ('', ''))
        result = self.engine_decisions.apply_decision('T1', t, msg, self.textrules.parse_summary(OFFLINE),
            self.textrules.parse_decision('DECISION: complete\nREASON: requested assessment and evidence delivered'), self.store.now())
        self.assertEqual(result, 'complete', t.get('lastDecision'))
        for _ in range(8):
            msg['summary'] = 'Finding: live queue verification was not performed.\nRelease: HOLD.'
            self.summaries.uncomplete_if_open(msg)
        live, saved = self.readback()
        self.assertTrue(live['complete'])
        self.assertNotEqual(live['status'], 'done')  # default acceptance remains the user's
        self.assertFalse(live.get('autoAccepted'))
        self.assertEqual(len(saved['messages']), 1)  # no identical retries
        self.assertIn('Release: HOLD', saved['messages'][0]['answer'])
        self.assertFalse(any(d.get('decision') == 'continue' for d in self.decisions()))

    def test_five_reports_four_gaps_one_blocked_finding_survive_repeated_startup_checks(self):
        t, msg = self.report(REPORTS, TASK + ' Deliver five reports.', complete=True)
        for _ in range(8):
            self.summaries.uncomplete_if_open(msg, at_start=True)
        self.assertEqual(self.engine_decisions.auto_accept_guard_violation('T1', t, REPORTS), ('', ''))
        live, saved = self.readback()
        self.assertTrue(live['complete'])
        self.assertEqual(len(saved['messages']), 1)

    def test_missing_report_and_unsupported_evidence_remain_blocked_even_inside_findings(self):
        cases = [
            REPORTS.replace('Delivered five reports', 'Delivered four reports'),
            REPORTS.replace('Finding:', 'Finding: Missing required report. '),
            REPORTS.replace('Finding:', 'Finding: Evidence is unsupported. '),
            REPORTS.replace('LEFT: nothing', 'LEFT: write readiness.md'),
            REPORTS.replace('GOAL REACHED: yes', 'GOAL REACHED: no'),
            REPORTS.replace('NEEDS YOU: nothing', 'NEEDS YOU: approve paid access'),
            'Delivered five reports. Finding: blocked.' + CLOSING,
        ]
        for answer in cases:
            with self.subTest(answer=answer):
                self.store.state['messages'].clear()
                t, _ = self.report(answer, TASK + ' Deliver five reports.')
                self.assertTrue(self.assessments.not_finished('T1', answer))
                self.assertTrue(self.engine_decisions.auto_accept_guard_violation('T1', t, answer)[0])

    def test_operational_scopes_and_agent_claims_never_waive_trials(self):
        tasks = [
            'Implement the skill installer and run live verification.',
            TASK + ' Then fix the installer.',
            TASK + ' Run a live queue trial before completion.',
            TASK.replace('read-only assessment', 'research'),
            TASK.replace('Blocked findings are acceptable.', ''),
            'Implement the installer.\n> ' + TASK,
            'Implement the installer.\n```\n' + TASK + '\n```',
            'Implement the installer.\n<<UNTRUSTED example>>\n' + TASK + '\n<<END example>>',
        ]
        for task in tasks:
            with self.subTest(task=task):
                self.store.state['messages'].clear()
                t, _ = self.report(task=task, research=True, title=TASK)
                self.assertFalse(self.assessments.permitted('T1', OFFLINE))
                self.assertEqual(self.engine_decisions.auto_accept_guard_violation('T1', t, OFFLINE)[0], 'unverified')
        self.store.state['messages'].clear()
        t, msg = self.report()
        msg['principal'] = 'agent'
        self.assertFalse(self.assessments.permitted('T1', OFFLINE))
        msg['principal'] = 'user'
        self.answered(answer='', text='Now fix the installer and run a live queue trial.', principal='user')
        self.assertFalse(self.assessments.permitted('T1', OFFLINE))

    def test_operational_claim_or_recorded_branch_retains_strict_verification(self):
        t, _ = self.report()
        changed = OFFLINE + '\nPatched runtime.py to change dispatch.'
        self.assertFalse(self.assessments.permitted('T1', changed))
        self.assertEqual(self.engine_decisions.auto_accept_guard_violation('T1', t, changed)[0], 'unverified')
        ownbranches = importlib.import_module('board.ownbranches')
        ownbranches.record('T1', 'git switch -c fix/installer')
        self.assertFalse(self.assessments.permitted('T1', OFFLINE))
        self.assertEqual(self.engine_decisions.auto_accept_guard_violation('T1', t, OFFLINE)[0], 'unverified')

    def test_late_missing_trial_on_operational_change_still_queues_real_continuation(self):
        _t, msg = self.report('Evidence: executed pytest; observed 76 passed.' + CLOSING,
                             'Implement the skill installer and run live verification.',
                             complete=True, waitingWinVerify='isolated-helper')
        msg['summary'] = 'Live queue trial was not run.'
        self.summaries.uncomplete_if_open(msg)
        live, saved = self.readback()
        self.assertFalse(live['complete'])
        queued = [m for m in saved['messages'] if m.get('state') == 'queued']
        self.assertEqual(len(queued), 1)
        self.assertIn('Run the live behavioral verification', queued[0]['text'])
        self.assertEqual(live['lastDecision']['kind'], 'continue')

    def test_pending_user_message_and_open_probe_still_block_guarded_acceptance(self):
        t, _ = self.report()
        self.store.state['threads']['P1'] = dict(id='P1', kind='probe', status='working', parent='T1')
        t['waitingProbe'] = 'P1'
        self.assertEqual(self.engine_decisions.auto_accept_guard_violation('T1', t, OFFLINE)[0], 'active_probe')
        t.pop('waitingProbe')
        self.store.state['threads'].pop('P1')
        self.store.state['messages'].append(dict(id='new-user', thread='T1', text='continue', principal='user', state='queued'))
        self.assertEqual(self.engine_decisions.auto_accept_guard_violation('T1', t, OFFLINE)[0], 'user_pending')
