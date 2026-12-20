"""An actual card refusal constrains the real decider and its real worker launch.

The initial outstanding bridge request is persisted fixture input. Request admission,
caller authentication and proof binding have separate full HTTP coverage in
permission_refusals_http; this suite observes the real No-to-decision path.
"""
import hashlib
import secrets
import time

from test_permission_policy_http import PROD
from test_policy_decisions_real import PolicyDecisionBoard

ASK = ('DECISION: ask-user\nREASON: production is the user\'s\nCLASS: production\n'
       'ASK USER: Deploy the new image to production now?\n'
       'OPTION: Deploy | Deploy the new image to production.')
LOCAL = ('DECISION: continue\nREASON: the notes are still missing\n'
         'MESSAGE: Write the release notes into CHANGELOG.md and run the unit tests, then report what is left.')


class RefusalDecisions(PolicyDecisionBoard):
    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        self.proof = secrets.token_hex(16)
        self.rid = 'a' * 12
        seed['threads']['T5']['runId'] = 'r1'
        if self._testMethodName == 'test_held_question_of_a_refused_kind_is_dropped':
            seed['threads']['T5']['heldAsk'] = {'q': 'Deploy the new image to production.',
                                               'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                                               'why': 'earlier work', 'classes': ['production']}
        seed['permissions'] = [{'id': self.rid, 'thread': 'T5', 'run': 'r1', 'tool': 'Bash',
                                'input': {'command': PROD}, 'state': 'waiting',
                                'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                                'proof_sha256': hashlib.sha256(self.proof.encode()).hexdigest(),
                                'policy': {'classes': ['production'], 'why': 'production is user-only'}}]

    def setUp(self):
        super().setUp()
        self.request('/api/permission', {'id': self.rid, 'allow': False, 'message': 'not before Monday'})
        self.assertEqual(self.snapshot()['threads']['T5']['refused'][-1]['step'], PROD)
        import json
        proof = json.loads(self.request(f'/api/perm/answer?id={self.rid}&proof={self.proof}', auth=False)[1])
        self.assertTrue(proof['answered'])
        self.assertFalse(proof['allow'])

    def test_refused_command_is_not_launched_and_real_prompt_carries_user_no(self):
        reply = ('DECISION: continue\nREASON: the task asks for exactly this command\nCLASS: local-work\n'
                 f'MESSAGE: Run it again with the Bash tool: {PROD}')
        thread, _ = self.decide([reply] * 4, 'park')
        self.assertFalse(thread.get('askedClasses'))
        self.assertFalse(any(p['state'] == 'waiting' for p in self.snapshot()['permissions']))
        last = self.decisions()[-1]
        self.assertEqual(last['proposed'], 'continue')
        self.assertIn('you said no on its card', last['waits_for'])
        self.assertEqual(len(self.records(self.prompts)), 1)
        prompt = self.records(self.prompts)[0]['text']
        for text in ("THE USER'S NO", PROD, 'not before Monday', 'never ask the user about it again'):
            self.assertIn(text, prompt)

    def test_only_the_unrelated_remainder_reaches_a_real_worker(self):
        reply = ('DECISION: continue\nREASON: tests pass\nMESSAGE: Write the release notes into CHANGELOG.md and run '
                 'the unit tests. Then deploy the new image to production.')
        thread, messages = self.decide([self.slow(reply)] * 4)
        sent = messages[0]['text']
        self.assertIn('Write the release notes', sent)
        self.assertNotIn('Then deploy the new image', sent)
        self.assertIn('Leave out the step the user refused on a card', sent)
        self.assertNotIn('heldAsk', thread)
        calls = [row for row in self.records(self.calls) if row['kind'] == 'run']
        self.assertEqual(len(calls), 1)
        self.assertIn('Write the release notes', calls[0]['text'])
        self.assertNotIn('Then deploy the new image', calls[0]['text'])

    def test_repeated_question_is_returned_then_parked_without_launch(self):
        thread, _ = self.decide([ASK, ASK], 'park')
        prompts = self.records(self.prompts)
        self.assertEqual(len(prompts), 2)
        self.assertIn('asking a second time is not allowed', prompts[1]['text'])
        self.assertEqual([d['decision'] for d in self.decisions()][-2:], ['ask-returned', 'park'])
        self.assertIn('Your go-ahead for', self.decisions()[-1]['waits_for'])
        self.assertTrue(thread['needs'].startswith('Not finished: '))

    def test_returned_question_can_be_replaced_by_real_unrelated_work(self):
        self.decide([ASK, self.slow(LOCAL)])
        self.assertEqual(len(self.records(self.prompts)), 2)
        calls = [row for row in self.records(self.calls) if row['kind'] == 'run']
        self.assertEqual(len(calls), 1)
        self.assertIn('Write the release notes', calls[0]['text'])
        self.assertNotIn('Deploy the new image', calls[0]['text'])

    def test_held_question_of_a_refused_kind_is_dropped(self):
        reply = ('DECISION: park\nREASON: the user refused the deploy; nothing else is left\n'
                 'WAITS FOR: Your go-ahead for the production deploy.')
        thread, _ = self.decide([reply] * 4, 'park')
        self.assertEqual(len(self.records(self.prompts)), 1)
        self.assertNotIn('heldAsk', thread)
        self.assertFalse(thread.get('askedClasses'))
        self.assertEqual(thread['parked']['on'], 'you')
        self.assertIn('you said no to this step on a card', thread['parked']['why'])

    def test_actual_thread_close_clears_refusal_without_reopening_denied_proof(self):
        self.request('/api/status', {'thread': 'T5', 'status': 'done', 'by': 'you'})
        saved = self.snapshot()
        self.assertEqual(saved['threads']['T5']['status'], 'done')
        self.assertNotIn('refused', saved['threads']['T5'])
        self.assertNotIn('goAheads', saved['threads']['T5'])
        self.assertEqual(next(p for p in saved['permissions'] if p['id'] == self.rid)['state'], 'denied')
        self.request('/api/status', {'thread': 'T5', 'status': 'need', 'by': 'you'})
        reopened = self.snapshot()['threads']['T5']
        self.assertEqual(reopened['status'], 'need')
        self.assertNotIn('refused', reopened)
        self.assertFalse(self.records(self.calls))
