"""Current completion reports through decisions, rounds, HTTP and temporary SQLite."""
import importlib
import time

from test_brakes_behavior import StateCase


TASK = ('Conduct a read-only assessment. Adverse findings are acceptable. '
        'Deliver the evidence and release verdict. Do not modify code or settings.')
BODY = ('Evidence: inspected 5 reports; identified 4 gaps and 1 blocked finding.\n'
        'Finding: the assessed release lacks operational evidence.\nRelease: HOLD.\n'
        'DONE: assessment delivered\nNEEDS YOU: nothing\n')


class CompletionReports(StateCase):
    def setUp(self):
        super().setUp()
        self.rounds = importlib.import_module('board.plugins.core.orchestration.rounds')
        self.assessments = importlib.import_module('board.assessments')
        self.db = importlib.import_module('board.db')
        self.store.state['threads']['T2']['status'] = 'done'
        self.start_server()

    def report(self, left='No outstanding assessment work.', goal='YES — read-only assessment complete.'):
        answer = BODY + f'LEFT: {left}\nGOAL REACHED: {goal}'
        msg = self.answered(answer=answer, text=TASK, principal='user')
        return self.store.state['threads']['T1'], msg

    def decide(self, t, msg):
        return self.engine_decisions.apply_decision('T1', t, msg, self.textrules.parse_summary(msg['answer']),
            self.textrules.parse_decision('DECISION: complete\nREASON: the requested assessment is delivered'), self.store.now())

    def test_completion_report_survives_repeated_round_and_sqlite_readback(self):
        left = 'Nothing (skipped fixtures are unrelated to this scope)'
        t, msg = self.report(left)
        msg['answer'] = msg['answer'].replace('NEEDS YOU: nothing', 'NEEDS YOU: No action required')
        t.update(left=left, handoff={'msg': 'older-report', 'item': 'repeat completion wording'},
                 parked={'on': 'orchestrator'}, updated='2020-01-01T00:00:00Z')
        self.assertEqual(self.decide(t, msg), 'complete')
        self.assertNotIn('handoff', t)
        self.assertNotIn('parked', t)
        self.assertNotEqual(t['status'], 'done')  # manual closure remains manual
        for iteration in range(2):
            self.assertIsNone(self.rounds.run_round(force=True))
            self.store.flush()
            saved = self.db.SqliteBoardStore(self.data / 'board.db').read_state()
            live = self.api('state')['threads']['T1']
            self.assertTrue(saved['threads']['T1']['complete'])
            self.assertTrue(live['complete'])
            self.assertEqual(saved['orchRounds']['last']['waits_for_user'], 1)
            self.assertEqual(len(saved['messages']), 1)
            self.assertIn('Release: HOLD.', saved['messages'][0]['answer'])
            print(f'isolated runtime round {iteration + 1}: HTTP complete=true, SQLite complete=true, '
                  'manual acceptance pending, release HOLD retained, messages=1, no dispatch')

    def test_completion_scoped_empty_remainders_use_the_same_decision_path(self):
        for left in ('nothing', 'No outstanding assessment work.', 'Nothing within the original CLI task.'):
            with self.subTest(left=left):
                t, msg = self.report(left, 'Yes.')
                self.assertEqual(self.textrules.lines_say_open(msg['answer']), '')
                self.assertEqual(self.decide(t, msg), 'complete')

    def test_completion_explicit_empty_report_and_blocker_survive_http_and_sqlite(self):
        cases = [('Nothing. No remaining work or cleanup items.', 'Yes', 'complete'),
                 ('Nothing except pending verification', 'Yes', 'park')]
        for left, goal, expected in cases:
            with self.subTest(left=left):
                t, msg = self.report(left, goal)
                t['goal'] = 'Fix the parser and verify it through HTTP.'
                msg.update(text=t['goal'], answer=('Verified live against the local server: observed HTTP 200.\n'
                           f'DONE: parser fixed\nNEEDS YOU: nothing\nLEFT: {left}\nGOAL REACHED: {goal}'))
                guard = self.engine_decisions.auto_accept_guard_violation('T1', t, msg['answer'])
                self.assertEqual(bool(guard[0]), expected != 'complete', guard)
                self.assertEqual(self.decide(t, msg), expected)
                self.store.flush()
                saved = self.db.SqliteBoardStore(self.data / 'board.db').read_state()
                live = self.api('state')['threads']['T1']
                self.assertEqual(bool(live.get('complete')), expected == 'complete')
                self.assertEqual(bool(saved['threads']['T1'].get('complete')), expected == 'complete')
                self.assertIn(left, saved['messages'][-1]['answer'])
                self.assertNotEqual(live['status'], 'done')
                print(f'isolated completion flow: LEFT={left!r}; decision={expected}; '
                      f'HTTP complete={bool(live.get("complete"))}; SQLite agrees; manual acceptance retained')

    def test_completion_explicit_empty_report_cannot_hide_blockers(self):
        empty = 'Nothing. No remaining work or cleanup items.'
        for left in ('Nothing except pending verification', empty + ' But verification is pending.',
                     empty + ' Cleanup remains.', 'Nothing. No remaining work; cleanup items remain.',
                     'Nothing. No remaining work or cleanup items except temporary files.',
                     'Nothing. No remaining work or cleanup items until tests pass.'):
            with self.subTest(left=left):
                t, msg = self.report(left)
                self.assertTrue(self.textrules.lines_say_open(msg['answer']))
                self.assertTrue(self.engine_decisions.has_non_empty_left(t, msg['answer']))
                self.assertTrue(self.engine_decisions.auto_accept_guard_violation('T1', t, msg['answer'])[0])
        for prose in ('Live queue trial was not run.', 'Cleanup is still pending.'):
            with self.subTest(prose=prose):
                t, msg = self.report(empty)
                answer = prose + '\n' + msg['answer']
                self.assertTrue(self.textrules.not_finished(answer))
                t['goal'] = 'Fix the queue and verify it with a live trial.'
                msg.update(text=t['goal'], answer=answer)
                self.assertTrue(self.engine_decisions.auto_accept_guard_violation('T1', t, answer)[0])

    def test_completion_guard_uses_work_report_instead_of_review_summary(self):
        t, msg = self.report('nothing')
        t['left'] = 'nothing'
        self.assertEqual(self.engine_decisions.has_non_empty_left(t, msg['answer'], {'left': 'review commentary'}), '')
        self.assertEqual(self.engine_decisions.has_non_empty_left(t, 'no closing fields', {'left': 'missing report'}), 'missing report')
        t['left'] = 'still need e2e test'
        self.assertEqual(self.engine_decisions.has_non_empty_left(t, msg['answer']), 'still need e2e test')
        self.assertEqual(self.engine_decisions.has_non_empty_left(t, 'no closing fields'), 'still need e2e test')
        t['left'] = 'nothing'
        self.assertEqual(self.engine_decisions.has_non_empty_left(t, msg['answer'].replace('LEFT: nothing', 'LEFT: write report')), 'write report')

    def test_completion_negatives_and_qualified_remainders_stay_open(self):
        for left in ('No outstanding assessment work except citations.', 'Nothing within the original CLI task; tests still fail.',
                     'Nothing until the reviewer approves.', 'Nothing else; write the missing report.',
                     'No outstanding operational evidence.', 'Nothing for the original task.', 'Nothing within the initial task.', 'Nothing within the original CLI task, but release approval is pending.'):
            with self.subTest(left=left):
                _, msg = self.report(left)
                self.assertTrue(self.assessments.not_finished('T1', msg['answer']))
                self.assertTrue(self.engine_decisions.has_non_empty_left({}, msg['answer']))
        for goal in ('No', 'Not yet'):
            _, msg = self.report('nothing', goal)
            self.assertTrue(self.assessments.not_finished('T1', msg['answer']))
        _, msg = self.report()
        self.assertTrue(self.assessments.not_finished('T1', msg['answer'].replace('NEEDS YOU: nothing', 'NEEDS YOU: approve paid access')))
        operational = BODY.replace('Finding:', 'Live queue trial was not run.\nFinding:') + 'LEFT: nothing\nGOAL REACHED: Yes'
        self.assertTrue(self.textrules.not_finished(operational))

    def test_review_round_retires_stale_handoff_only_for_guarded_completion(self):
        t, msg = self.report('nothing')
        self.assertEqual(self.decide(t, msg), 'complete')
        t['handoff'] = {'msg': msg['id'], 'item': 'old wording request'}
        t['parked'] = {'on': 'orchestrator'}
        self.rounds.box()['seen']['T1'] = {'misses': 2, 'handoff': dict(t['handoff'])}
        with self.store.lock:
            self.assertTrue(self.rounds.reconcile_handoffs(time.time(), available_cloud=frozenset()))
        self.assertNotIn('handoff', t)
        self.assertTrue(t['complete'])
        t.update(complete=False, claimsDone=True, handoff={'msg': msg['id'], 'item': 'missing evidence'})
        with self.store.lock:
            self.rounds.reconcile_handoffs(time.time(), available_cloud=frozenset())
        self.assertIn('handoff', t)
        self.assertEqual(self.rounds.thread_items('T1', t, time.time())[0][0], 'handoff')
