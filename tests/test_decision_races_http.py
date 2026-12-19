"""Real user admission wins against a pending decider and an existing worker."""
from concurrent.futures import ThreadPoolExecutor

from test_policy_decisions_real import PolicyDecisionBoard


class DecisionRaces(PolicyDecisionBoard):
    def prepare_environment(self, env):
        super().prepare_environment(env)
        self.hold = self.data / 'hold-decider'
        script = self.data / 'provider.py'
        source = script.read_text(encoding='utf-8')
        source = source.replace('reply=queue.pop(0)',
                                'deadline=time.monotonic()+40\n'
                                f'    while pathlib.Path({str(self.hold)!r}).exists():\n'
                                "        if time.monotonic()>deadline:raise RuntimeError('decider not released')\n"
                                '        time.sleep(0.05)\n'
                                '    reply=queue.pop(0)')
        script.write_text(source, encoding='utf-8')

    def send_user_work(self):
        self.addCleanup(self.request, '/api/stop', {'thread': 'T5'})
        self.request('/api/send', {'thread': 'T5', 'text': 'Stop the parser work and write the README.',
                                   'via': 'typed'}, bearer=True)
        self.until(lambda: self.records(self.calls), lambda rows: any(row['kind'] == 'run' for row in rows))

    def test_existing_real_worker_prevents_a_second_decision_or_launch(self):
        self.send_user_work()
        result = self.command(op='decide', thread='T5', message='previous-answer')
        self.assertIsNone(result['decision'])
        self.assertEqual(self.records(self.prompts), [])
        self.assertEqual(len([r for r in self.records(self.calls) if r['kind'] == 'run']), 1)

    def test_real_user_message_supersedes_a_decider_reply_held_at_the_provider_boundary(self):
        self.hold.touch()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.command, op='decide', thread='T5', message='previous-answer')
            try:
                self.until(lambda: self.records(self.prompts), bool)
                self.send_user_work()
            finally:
                self.hold.unlink(missing_ok=True)
            self.assertEqual(pending.result(timeout=45)['decision'], 'superseded')
        calls = [r for r in self.records(self.calls) if r['kind'] == 'run']
        self.assertEqual(len(calls), 1)
        self.assertIn('write the README', calls[0]['text'])
        messages = [m for m in self.snapshot()['messages'] if m['id'] != 'previous-answer']
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]['principal'], 'user')
        self.assertFalse(messages[0].get('by_orch'))
        self.assertEqual(self.decisions()[-1]['decision'], 'superseded')
