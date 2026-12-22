"""A failed reason-correction call exhausts real retries and persists an honest rest."""
import queue

from test_policy_decisions_real import PolicyDecisionBoard


class DecisionFailure(PolicyDecisionBoard):
    def prepare_environment(self, env):
        super().prepare_environment(env)
        script = self.data / 'provider.py'
        source = script.read_text(encoding='utf-8')
        old = "print(json.dumps({'result':reply,'is_error':False,'total_cost_usd':0.001}),flush=True)"
        assert old in source
        script.write_text(source.replace(old, "print(json.dumps(reply if isinstance(reply,dict) else "
                                         "{'result':reply,'is_error':False,'total_cost_usd':0.001}),flush=True)"),
                          encoding='utf-8')

    def line(self, proc):
        # The real production retry schedule is 20 + 60 + 180 seconds. This
        # fixture protocol deadline accommodates that schedule without changing it.
        try:
            line = proc._http_lines.get(timeout=330)
        except queue.Empty:
            self.fail('real retry schedule did not settle within 330 seconds')
        self.assertTrue(line, 'fixture process exited before responding')
        return line

    def test_failed_reason_correction_really_retries_then_rests_without_a_user_question(self):
        first = 'DECISION: continue\nMESSAGE: Wire the parser into cli.py and run the CLI tests.'
        failed = {'result': '', 'is_error': True, 'total_cost_usd': 0.001}
        thread, _ = self.decide([first, *([failed] * 4)], 'rest')
        prompts = self.records(self.prompts)
        self.assertEqual(len(prompts), 5)
        self.assertTrue(all('had no REASON line' in p['text'] for p in prompts[1:]))
        self.assertEqual(thread['needs'], '')
        self.assertIn('the decision engine failed', thread['limit']['why'])
        self.assertGreater(thread['limit']['until'], thread['limit']['at'])
        self.assertNotIn('gave no reason', str(thread))
        retries = [d for d in self.decisions() if d['decision'] == 'engine-retry']
        self.assertEqual([d['attempt'] for d in retries], [1, 2, 3, 4])
        self.assertEqual(self.decisions()[-1]['decision'], 'rest')
