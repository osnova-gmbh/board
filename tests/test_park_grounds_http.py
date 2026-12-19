"""Park grounds are checked against durable history before real worker dispatch."""
import time

from test_policy_decisions_real import PolicyDecisionBoard

PARK = "DECISION: park\nREASON: everything that is left waits\nWAITS FOR: {waits}\n"
CONTINUE = ('DECISION: continue\nREASON: local work inside the goal\n'
            'MESSAGE: Wire the parser into cli.py and run the CLI tests.')


class ParkGrounds(PolicyDecisionBoard):
    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        text = 'Looks good so far.'
        if self._testMethodName == 'test_actual_user_put_off_is_durable_without_granting_publication':
            text = 'Publication to a real destination stays for later, when approved facts and a destination exist.'
        at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - 120))
        seed['messages'].insert(0, {'id': 'user-ground', 'thread': 'T5', 'principal': 'user',
                                   'text': text, 'at': at, 'state': 'answered'})

    def test_actual_user_put_off_is_durable_without_granting_publication(self):
        reply = (PARK.format(waits='Real publication waits for your approved facts and a destination.') +
                 'CLASS: publish\nUSER SAID: publish | Publication to a real destination stays for later, '
                 'when approved facts and a destination exist.\n'
                 'PUT OFF: Publication to a real destination stays for later')
        thread, _ = self.decide([reply], 'park')
        self.assertEqual(thread['parked']['on'], 'you')
        self.assertNotIn('goAheads', thread)
        self.assertNotIn('user_said', self.decisions()[-1])
        self.assertEqual(len(self.records(self.prompts)), 1)

    def test_invented_user_quote_is_returned_before_a_real_worker_starts(self):
        reply = PARK.format(waits='Your go-ahead to merge.') + 'PUT OFF: wait until I say so please'
        thread, messages = self.decide([reply, CONTINUE])
        self.assertNotIn('parked', thread)
        self.assertIn('Wire the parser', messages[0]['text'])
        self.assertIn('YOUR LAST REPLY WAS NOT CARRIED OUT', self.records(self.prompts)[1]['text'])
        self.assertEqual([d['decision'] for d in self.decisions()], ['park-returned', 'continue'])

    def test_customer_dependency_is_persisted_without_launch(self):
        reply = PARK.format(waits="The customer's answer about the invoice format.") + 'PUT OFF: outside'
        thread, _ = self.decide([reply], 'park')
        self.assertEqual((thread['parked']['on'], thread['parked']['why']),
                         ('outside', 'it waits for something outside the thread'))

    def test_user_action_cannot_be_disguised_as_an_outside_dependency(self):
        reply = PARK.format(waits='Your merge of PR #12.') + 'PUT OFF: outside'
        thread, messages = self.decide([reply, CONTINUE])
        self.assertNotIn('parked', thread)
        self.assertEqual(len(self.records(self.prompts)), 2)
        self.assertIn('Wire the parser', messages[0]['text'])
