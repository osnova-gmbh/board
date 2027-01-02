"""Delivered assessment findings through real decisions, HTTP, queue and SQLite.

Sanitized task-brief examples, not retained production threads. No completion,
queue, storage, network or provider function is replaced. A real Windows-helper
dependency keeps negative-case continuations queued without launching providers.
"""
import importlib
import json
import subprocess

from http_board import scratch_dir
from test_brakes_behavior import StateCase
from test_relay_live import RelayBoard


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


class SupervisorAssessment(RelayBoard):
    def test_signed_dispatch_can_deliver_an_adverse_assessment(self):
        work = self.enterContext(scratch_dir('board-assessment-work-'))
        body = {'title': 'Read-only assessment', 'cwd': str(work), 'size': 'small',
                'first_message': TASK, 'cloud': False, 'engine': 'claude'}
        code, reply = self.call('--via', 'review-desk', 'post', '/api/threads/new', json.dumps(body))
        self.assertEqual(code, 0, reply)
        tid = json.loads(reply)['thread']
        initial = next(m for m in self.snapshot()['messages'] if m['thread'] == tid)
        self.assertEqual(initial['principal'], 'supervisor:review-desk')
        result = self.evaluate(
            'from board import assessments, decisions, store; '
            'store.state.update(store.load()); tid, answer = sys.argv[2:]; '
            'print(json.dumps([assessments.delivered(tid, answer), '
            'decisions.auto_accept_guard_violation(tid, store.state["threads"][tid], answer)]))', tid, OFFLINE)
        self.assertEqual(result, [True, ['', '']])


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
            msg['summary'] = self.summaries.note_from_reply(json.dumps({
                'summary': 'Finding: evidence identifier mismatch keeps release on HOLD.',
                'open': 'live queue verification was not performed',
            }))['summary']
            self.summaries.uncomplete_if_open(msg)
        live, saved = self.readback()
        self.assertTrue(live['complete'])
        self.assertNotEqual(live['status'], 'done')  # default acceptance remains the user's
        self.assertFalse(live.get('autoAccepted'))
        self.assertEqual(len(saved['messages']), 1)  # no identical retries
        self.assertIn('Release: HOLD', saved['messages'][0]['answer'])
        self.assertFalse(any(d.get('decision') == 'continue' for d in self.decisions()))

    def test_only_a_signed_supervisor_assignment_counts_besides_the_owners(self):
        cases = [({'principal': 'supervisor:review-desk'}, True),
                 ({'principal': 'user'}, True),
                 ({'principal': 'orchestrator', 'by_orch': True}, False),
                 ({'principal': 'agent:claude', 'from_agent': True}, False),
                 ({'principal': 'thread:T9', 'from_agent': True}, False),
                 ({'principal': 'supervisor:review-desk', 'from_agent': True}, False),
                 ({'principal': 'supervisor:review-desk', 'auto': True}, False),
                 ({'principal': 'supervisor:', 'relay': 'x'}, False),
                 ({'principal': 'supervisor:Not A Name'}, False)]
        self.report()
        for fields, expected in cases:
            with self.subTest(fields=fields):
                self.store.state['messages'].clear()
                self.answered(answer=OFFLINE, text=TASK, **fields)
                self.assertEqual(self.assessments.delivered('T1', OFFLINE), expected)

    def test_five_reports_four_gaps_one_blocked_finding_survive_repeated_startup_checks(self):
        t, msg = self.report(REPORTS, TASK + ' Deliver five reports.', complete=True)
        for _ in range(8):
            self.summaries.uncomplete_if_open(msg, at_start=True)
        self.assertEqual(self.engine_decisions.auto_accept_guard_violation('T1', t, REPORTS), ('', ''))
        live, saved = self.readback()
        self.assertTrue(live['complete'])
        self.assertEqual(len(saved['messages']), 1)

    def test_documented_subject_evidence_gap_and_failed_scan_are_valid_adverse_results(self):
        answer = ('**Evidence:** executed inventory scan; returned exit 1, access denied.\n'
                  '**Finding:** missing evidence identifier; installed-stack readiness remains unresolved.\n'
                  '**Release:** HOLD.' + CLOSING)
        t, msg = self.report(answer, complete=True)
        self.assertFalse(self.engine_decisions.has_live_verification_proof(answer))
        self.assertEqual(self.engine_decisions.auto_accept_guard_violation('T1', t, answer), ('', ''))
        self.summaries.uncomplete_if_open(msg, at_start=True)
        self.assertTrue(t['complete'])

    def test_performed_evidence_and_adverse_findings_need_no_special_report_labels(self):
        answer = ('Executed offline discovery: observed 10 enabled skills and 25 matched files.\n'
                  'pytest: 76 passed, 1 failed.\nFour findings remain unresolved.\nRelease remains on HOLD.' + CLOSING)
        t, msg = self.report(answer, complete=True)
        self.assertEqual(self.engine_decisions.auto_accept_guard_violation('T1', t, answer), ('', ''))
        self.summaries.uncomplete_if_open(msg)
        self.assertTrue(t['complete'])

    def test_missing_report_and_unsupported_evidence_remain_blocked_even_inside_findings(self):
        cases = [
            REPORTS.replace('Delivered five reports', 'Delivered four reports'),
            REPORTS.replace('Finding:', 'Finding: Missing required report. '),
            REPORTS.replace('Finding:', 'Finding: Report evidence is unsupported. '),
            REPORTS.replace('LEFT: nothing', 'LEFT: write readiness.md'),
            REPORTS.replace('GOAL REACHED: yes', 'GOAL REACHED: no'),
            REPORTS.replace('NEEDS YOU: nothing', 'NEEDS YOU: approve paid access'),
            'Delivered five reports. Finding: blocked.' + CLOSING,
            'Example: executed pytest; observed 76 passed. Delivered five reports.' + CLOSING,
        ]
        for answer in cases:
            with self.subTest(answer=answer):
                self.store.state['messages'].clear()
                t, _ = self.report(answer, TASK + ' Deliver five reports.')
                self.assertTrue(self.assessments.not_finished('T1', answer))
                self.assertTrue(self.engine_decisions.auto_accept_guard_violation('T1', t, answer)[0])

    def test_stale_note_with_missing_required_report_cannot_be_scoped_away(self):
        t, msg = self.report(REPORTS, TASK + ' Deliver five reports.', complete=True)
        msg['summary'] = 'Still open: live verification was not performed and required report is missing.'
        self.assertTrue(self.assessments.not_finished('T1', REPORTS, msg['summary']))
        self.summaries.uncomplete_if_open(msg, at_start=True)
        self.assertFalse(t['complete'])

    def test_incomplete_assessment_closing_stays_blocked_without_inventing_an_operational_trial(self):
        answer = OFFLINE.replace('GOAL REACHED: yes', 'GOAL REACHED: no')
        t, msg = self.report(answer)
        self.assertTrue(self.assessments.not_finished('T1', answer))
        self.assertEqual(self.assessments.verification_gap('T1', answer), '')
        self.assertTrue(self.engine_decisions.auto_accept_guard_violation('T1', t, answer)[0])
        result = self.engine_decisions.apply_decision('T1', t, msg, self.textrules.parse_summary(answer),
            self.textrules.parse_decision('DECISION: complete\nREASON: assessment delivered'), self.store.now())
        self.assertEqual(result, 'park')
        live, saved = self.readback()
        self.assertFalse(live.get('complete'))
        self.assertEqual(len(saved['messages']), 1)

    def test_operational_scopes_and_agent_claims_never_waive_trials(self):
        tasks = [
            'Implement the skill installer and run live verification.',
            TASK + ' Then fix the installer.',
            TASK + ' Run a live queue trial before completion.',
            TASK + ' Run a `live queue trial` before completion.',
            TASK + ' The live queue trial is mandatory.',
            TASK + ' Do not modify code, but run a live queue trial.',
            TASK + ' Document the findings and then deploy the system.',
            TASK + (' additional context' * 400) + '. Then fix the installer.',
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

    def test_operational_claim_retains_strict_verification(self):
        t, _ = self.report()
        changed = OFFLINE + '\nPatched runtime.py to change dispatch.'
        self.assertFalse(self.assessments.permitted('T1', changed))
        self.assertEqual(self.engine_decisions.auto_accept_guard_violation('T1', t, changed)[0], 'unverified')

    def test_document_only_report_branch_is_delivered_while_code_and_bad_ci_stay_blocked(self):
        reviewgate = importlib.import_module('board.plugins.core.orchestration.reviewgate')
        ownbranches = importlib.import_module('board.ownbranches')
        t, msg = self.report()
        repo = self.data / 'report-repo'
        repo.mkdir()
        def git(*args):
            return subprocess.check_output(['git', *self.config.GIT_SAFE, '-C', str(repo), *args],
                                           text=True, stderr=subprocess.DEVNULL).strip()
        git('init', '-b', 'main')
        (repo / 'runtime.py').write_text('COUNT = 1\n')
        git('add', '.')
        git('-c', 'user.name=Board Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'baseline')
        git('update-ref', 'refs/remotes/origin/main', git('rev-parse', 'HEAD'))
        git('switch', '-c', 'assessment-report')
        ownbranches.record('T1', 'git switch -c assessment-report')
        (repo / 'report.md').write_text(OFFLINE)
        git('add', 'report.md')
        git('-c', 'user.name=Board Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'assessment report')
        t.update(cwd=str(repo), worktreePath=str(repo))
        measure = reviewgate.work_of('T1', t)
        self.assertEqual(measure['paths'], ['report.md'])
        self.assertEqual(self.engine_decisions.auto_accept_guard_violation('T1', t, OFFLINE), ('', ''))
        # CI metadata is a sanitized external receipt, not a replaced GitHub client.
        green = reviewgate.judge({**measure, 'ci': 'green'}, OFFLINE)
        self.assertFalse(reviewgate.pending_checks(green, assessment=True))
        self.assertTrue(reviewgate.pending_checks(reviewgate.judge({**measure, 'ci': 'red'}, OFFLINE), assessment=True))
        result = self.engine_decisions.apply_decision('T1', t, msg, self.textrules.parse_summary(OFFLINE),
            self.textrules.parse_decision('DECISION: complete\nREASON: requested assessment delivered'), self.store.now())
        self.assertEqual(result, 'complete')
        live, saved = self.readback()
        self.assertTrue(live['complete'])
        self.assertEqual(len(saved['messages']), 1)
        (repo / 'runtime.py').write_text('COUNT = 2\n')
        self.assertEqual(self.engine_decisions.auto_accept_guard_violation('T1', t, OFFLINE)[0], 'unverified')
        code = reviewgate.judge({**reviewgate.work_of('T1', t), 'ci': 'green'}, OFFLINE)
        self.assertTrue(reviewgate.pending_checks(code, assessment=True))
        # The default manual policy must measure actual operations too. A good
        # source audit cannot cover for new code with mock-only runtime proof.
        mocked = ('Evidence: executed source audit; observed 25 matched files.\npytest: 76 passed.\n'
                  'Finding: The tests only use FakeRequest and stubbed handlers.' + CLOSING)
        msg = self.answered(answer=mocked, text='Continue assessment', principal='board', by_orch=True)
        t['complete'] = False  # a new work turn starts without the earlier completion proposal
        t['waitingWinVerify'] = 'isolated-helper'
        result = self.engine_decisions.apply_decision('T1', t, msg, self.textrules.parse_summary(mocked),
            self.textrules.parse_decision('DECISION: complete\nREASON: assessment delivered'), self.store.now())
        self.assertEqual(result, 'continue')
        self.assertFalse(t.get('complete'))
        self.assertIn('verification', t['lastDecision']['reason'])

    def test_measured_runtime_and_settings_edits_require_operational_proof_without_branch_record(self):
        t, _msg = self.report()
        repo = self.data / 'assessed-repo'
        repo.mkdir()
        def git(*args):
            return subprocess.check_output(['git', *self.config.GIT_SAFE, '-C', str(repo), *args],
                                           text=True, stderr=subprocess.DEVNULL).strip()
        git('init', '-b', 'main')
        (repo / 'runtime.py').write_text('COUNT = 1\n')
        (repo / 'board-settings.json').write_text('{"enabled": false}\n')
        git('add', '.')
        git('-c', 'user.name=Board Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'baseline')
        git('update-ref', 'refs/remotes/origin/main', git('rev-parse', 'HEAD'))
        t.update(cwd=str(repo), worktreePath=str(repo))
        for path, changed in [('runtime.py', 'COUNT = 2\n'), ('board-settings.json', '{"enabled": true}\n')]:
            with self.subTest(path=path):
                (repo / path).write_text(changed)
                self.assertEqual(self.engine_decisions.auto_accept_guard_violation('T1', t, OFFLINE)[0], 'unverified')
                git('restore', path)
        self.assertEqual(self.engine_decisions.auto_accept_guard_violation('T1', t, OFFLINE), ('', ''))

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

    def test_auto_accept_requires_enabled_policy_and_waits_for_permission_and_hold(self):
        t, msg = self.report(complete=True, completedAt=self.store.now(), updated=self.store.now())
        self.assertEqual(self.engine_decisions.auto_accept_due(), [])
        self.assertNotEqual(t['status'], 'done')
        self.config.SETTINGS_FILE.write_text(json.dumps({'auto_accept_complete': True}))
        self.store.state['permissions'].append(dict(id='approval', thread='T1', state='waiting'))
        self.assertEqual(self.engine_decisions.auto_accept_due(), [])
        self.store.state['permissions'].clear()
        t['hold'] = dict(by='user', why='wait for owner', stop=True)
        self.assertEqual(self.engine_decisions.auto_accept_due(), [])
        t.pop('hold')
        self.assertEqual(self.engine_decisions.auto_accept_due(), ['T1'])
        self.assertEqual(t['status'], 'done')
        self.assertTrue(t['autoAccepted'])
        self.assertIn('Release: HOLD', msg['answer'])
        self.summaries.uncomplete_if_open(msg, at_start=True)
        self.assertEqual(t['status'], 'done')
