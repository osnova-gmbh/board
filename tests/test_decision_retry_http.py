"""Real provider retry delays preserve exactly-once worker dispatch and durable logs."""
import queue
import time

from test_policy_decisions_real import PolicyDecisionBoard


class DecisionRetry(PolicyDecisionBoard):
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
        try:
            line = proc._http_lines.get(timeout=110)
        except queue.Empty:
            self.fail('two production retry intervals did not settle within 110 seconds')
        self.assertTrue(line, 'fixture process exited before replying')
        return line

    def test_two_empty_provider_replies_wait_then_launch_one_actual_worker(self):
        good = ('DECISION: continue\nREASON: local parser work is inside the goal\n'
                'MESSAGE: Wire the parser into cli.py, then run the CLI tests and report.')
        start = time.monotonic()
        self.decide(['', '', good])
        elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, 80, 'production retry delays were bypassed')
        self.assertEqual(len(self.records(self.prompts)), 3)
        records = self.decisions()
        retries = [row for row in records if row['decision'] == 'engine-retry']
        self.assertEqual([row['attempt'] for row in retries], [1, 2])
        self.assertTrue(all(row['error'] == 'claude gave no answer' for row in retries))
        self.assertEqual(records[-1]['decision'], 'continue')
        saved = self.snapshot()
        self.assertNotIn('deciding', saved['threads']['T5'])
        self.assertEqual(saved['threads']['T5']['needs'], '')
        self.assertFalse(any(row['decision'] == 'ask-user' for row in records))
        self.assertEqual(sum(row['kind'] == 'run' for row in self.records(self.calls)), 1)
