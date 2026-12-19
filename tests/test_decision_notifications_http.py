"""A genuine user question may notify another thread through an actual worker."""
import json

from test_policy_decisions_real import PolicyDecisionBoard


class DecisionNotifications(PolicyDecisionBoard):
    def prepare_environment(self, env):
        super().prepare_environment(env)
        (self.data / 'policy.json').write_text(json.dumps({'preset': 'strict'}), encoding='utf-8')

    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        seed['threads']['T6'].pop('hold')
        seed['threads']['T6'].update(engine='claude', kind='probe')

    def test_genuine_user_choice_notifies_only_the_named_other_thread(self):
        reply = ('DECISION: ask-user\nREASON: business choice: which customer format\n'
                 'ASK USER: CSV or JSON export?\nOPTION: CSV | Use CSV\nOPTION: JSON | Use JSON\n'
                 'NOTIFY: T6 | T5 is waiting on the export format choice')
        self.reply_file.write_text(json.dumps([reply]), encoding='utf-8')
        self.addCleanup(self.request, '/api/stop', {'thread': 'T6'})
        self.assertEqual(self.command(op='decide', thread='T5', message='previous-answer')['decision'], 'ask-user')
        calls = self.until(lambda: self.records(self.calls), lambda rows: any(r['kind'] == 'run' for r in rows))
        [call] = [r for r in calls if r['kind'] == 'run']
        self.assertTrue(call['text'].startswith('Orchestrator (from T5): T5 is waiting on the export format choice'))
        saved = self.snapshot()
        self.assertIn('CSV or JSON export', saved['threads']['T5']['needs'])
        self.assertNotEqual(saved['threads']['T5']['run'], 'running')
        self.assertEqual(saved['threads']['T6']['run'], 'running')
        messages = [m for m in saved['messages'] if m['id'] != 'previous-answer']
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]['thread'], 'T6')
        self.assertEqual(messages[0]['state'], 'running')
        self.assertTrue(any(d['thread'] == 'T6' and d['decision'] == 'notify' for d in self.decisions()))
        live = json.loads(self.request('/api/state')[1])
        self.assertEqual(live['threads']['T5']['needs'], saved['threads']['T5']['needs'])
