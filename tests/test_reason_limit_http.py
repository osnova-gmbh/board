"""A real external provider limit on a returned decision waits without a user card."""
from test_policy_decisions_real import PolicyDecisionBoard


class DecisionLimit(PolicyDecisionBoard):
    def prepare_environment(self, env):
        super().prepare_environment(env)
        script = self.data / 'provider.py'
        source = script.read_text(encoding='utf-8')
        old = "print(json.dumps({'result':reply,'is_error':False,'total_cost_usd':0.001}),flush=True)"
        assert old in source
        script.write_text(source.replace(old, "print(json.dumps(reply if isinstance(reply,dict) else "
                                         "{'result':reply,'is_error':False,'total_cost_usd':0.001}),flush=True)"),
                          encoding='utf-8')

    def test_limit_on_the_reason_correction_persists_a_wait_without_worker_or_question(self):
        first = 'DECISION: continue\nMESSAGE: Wire the parser into cli.py and run the CLI tests.'
        limit = {'result': "You've hit your 5-hour limit · resets 4:30am (Europe/Berlin)",
                 'is_error': True, 'total_cost_usd': 0.001}
        thread, _ = self.decide([first, limit], 'limit-wait')
        self.assertEqual(len(self.records(self.prompts)), 2)
        self.assertEqual(thread['needs'], '')
        self.assertEqual({o['label'] for o in thread['options']}, {'continue', 'retry'})
        self.assertIn('4:30am', str(thread['limit']))
        self.assertEqual((thread['limit']['what'], thread['limit']['msg']), ('decision', 'previous-answer'))
        self.assertGreater(thread['limit']['until'], thread['limit']['at'])
        self.assertEqual(self.decisions()[-1]['decision'], 'limit-wait')
        self.assertNotIn('gave no reason', str(thread))
        self.assertFalse(any(p['state'] == 'waiting' for p in self.snapshot()['permissions']))
