"""Actual decider replies, durable reasons and real worker dispatch."""
import time

from test_brakes_behavior import StateCase
from test_policy_decisions_real import PolicyDecisionBoard

STEP = 'MESSAGE: Wire the parser into cli.py, then run pytest tests/test_cli.py and report the result.'


class DecisionReasons(PolicyDecisionBoard):
    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        if self._testMethodName == 'test_wait_without_reason_still_uses_the_users_actual_park_ground':
            at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - 120))
            seed['messages'].insert(0, {'id': 'user-put-off', 'thread': 'T5', 'principal': 'user',
                                       'text': 'Leave the PyPI release for later, I will do it next week myself.',
                                       'at': at, 'state': 'answered'})

    def test_corrected_reason_dispatches_one_real_worker_and_records_both_replies(self):
        reason = 'local work inside the goal; nothing leaves the folder'
        thread, _ = self.decide(['DECISION: continue\n' + STEP,
                                 'DECISION: continue\nREASON: ' + reason + '\n' + STEP])
        prompts = self.records(self.prompts)
        self.assertEqual(len(prompts), 2)
        self.assertIn('had no REASON line', prompts[1]['text'])
        self.assertTrue(prompts[1]['text'].startswith(prompts[0]['text']))
        first, last = self.decisions()
        self.assertEqual((first['decision'], first['proposed'], last['decision']),
                         ('reason-returned', 'continue', 'continue'))
        self.assertIn('DECISION: continue', first['reply'])
        self.assertEqual(last['reason'], reason)
        self.assertEqual(thread['needs'], '')

    def test_wait_without_reason_still_uses_the_users_actual_park_ground(self):
        park = 'DECISION: park\nWAITS FOR: Your go-ahead to publish to PyPI.\nPUT OFF: Leave the PyPI release for later'
        thread, _ = self.decide([park, park], 'park')
        self.assertEqual(len(self.records(self.prompts)), 2)
        self.assertEqual(thread['parked']['on'], 'you')
        self.assertEqual(self.decisions()[-1]['reason'], 'the thread waits for: Your go-ahead to publish to PyPI.')
        self.assertNotIn('gave no reason', str(thread))

    def test_reasonless_unfounded_wait_is_returned_then_actual_work_continues(self):
        park = 'DECISION: park\nWAITS FOR: Nothing needed unless you want the CLI wired in.'
        _, messages = self.decide([park, park, park])
        self.assertEqual([d['decision'] for d in self.decisions()], ['reason-returned', 'park-returned', 'continue'])
        self.assertIn('Nothing in this thread waits for the user', messages[0]['text'])
        self.assertIn('Nothing in this thread waits for the user', self.records(self.calls)[0]['text'])

    def test_repeated_reasonless_instruction_uses_the_boards_real_left_line_fallback(self):
        reply = 'DECISION: continue\n' + STEP
        thread, messages = self.decide([reply, reply])
        self.assertEqual(len(self.records(self.prompts)), 2)
        expected = 'Do the next item from your LEFT line now (wire it into the CLI)'
        self.assertIn(expected, messages[0]['text'])
        self.assertIn(expected, self.records(self.calls)[0]['text'])
        self.assertIn('the engine chose "continue" and gave no reason', self.decisions()[-1]['reason'])
        self.assertEqual(thread['needs'], '')

    def test_returned_question_without_new_reason_runs_its_original_first_choice(self):
        ask = ('DECISION: ask-user\nREASON: the agent asks\n'
               'ASK USER: Should the helper be called parse_all or parse_many?\n'
               'OPTION: parse_all | Call the helper parse_all and rerun the tests\nOPTION: parse_many | Call it parse_many')
        _, messages = self.decide([ask, 'DECISION: continue\nMESSAGE: Call the helper parse_many and rerun the tests.'])
        self.assertEqual(len(self.records(self.prompts)), 2)
        self.assertIn('Call the helper parse_all and rerun the tests', messages[0]['text'])
        self.assertIn('Call the helper parse_all and rerun the tests', self.records(self.calls)[0]['text'])


class ReasonParsing(StateCase):
    def test_multiline_bold_and_empty_reason_fields_use_the_real_parser(self):
        parse = self.textrules.parse_decision
        under = parse('DECISION: park\nREASON:\nthe user put the rest off\nin their last message\n\n'
                      'WAITS FOR: Your word to go on.\n\nThat is all.')
        self.assertEqual(under['reason'], 'the user put the rest off in their last message')
        self.assertEqual(under['waits_for'], 'Your word to go on.')
        for line in ("**REASON:** production is the user's", "**REASON**: production is the user's",
                     "- REASON : production is the user's", "**REASON: production is the user's**",
                     "reason: production is the user's"):
            with self.subTest(line=line):
                self.assertEqual(parse('**DECISION:** ask-user\n' + line)['reason'], "production is the user's")
        self.assertEqual(self.brakes.norm_kind(parse('**DECISION: park**')['decision']), 'park')
        self.assertEqual(parse('DECISION: continue\nREASON:\n\nMESSAGE: Run the tests.')['reason'], '')
        decision = parse('DECISION: continue\nREASON: inside the goal\nMESSAGE: Run the tests.\nThen stop.')
        self.assertEqual((decision['reason'], decision['message']), ('inside the goal', 'Run the tests.'))

    def test_real_empty_reason_boundary_preserves_evidence(self):
        for none in ('', None, '-', 'n/a', '...', 'ok', '<the authority rule or the evidence, one line>', 'none', '?'):
            with self.subTest(reason=none):
                self.assertTrue(self.engine_decisions.empty_reason(none))
        for real in ("production is the user's", 'rule 4: fixing review findings', 'checks are green'):
            with self.subTest(reason=real):
                self.assertFalse(self.engine_decisions.empty_reason(real))
