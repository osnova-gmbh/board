"""Registered orchestrator creation starts a real child under each policy preset."""
import json

from http_board import scratch_dir
from test_policy_decisions_real import PolicyDecisionBoard


class ThreadCreationBoard(PolicyDecisionBoard):
    preset = 'strict'

    def prepare_environment(self, env):
        super().prepare_environment(env)
        policy = self.data / 'policy.json'
        policy.write_text(json.dumps({'preset': self.preset, 'classes': {'start-thread': 'user'}}), encoding='utf-8')

    def check_creation(self):
        orch = self.caller('ORCH')
        work = self.enterContext(scratch_dir("board-creation-work-"))
        result = self.post_as(orch, '/api/threads/new', {
            'title': 'fix parser', 'goal': 'parser tests pass', 'cwd': str(work),
            'first_message': 'Fix the parser.', 'cloud': False, 'engine': 'claude', 'size': 'small'})
        tid = result['thread']
        self.addCleanup(self.request, '/api/stop', {'thread': tid})
        self.until(lambda: self.records(self.calls), lambda rows: any(row['kind'] == 'run' for row in rows))
        saved = self.snapshot()
        thread = saved['threads'][tid]
        [first] = [m for m in saved['messages'] if m['thread'] == tid]
        self.assertEqual(thread['run'], 'running')
        self.assertFalse(thread.get('held'))
        self.assertEqual(first['state'], 'running')
        self.assertTrue(first['from_agent'])
        proposed = [d for d in self.decisions() if d['decision'] == 'thread-proposed' and d['thread'] == tid]
        self.assertEqual(len(proposed), 1)
        self.assertFalse(proposed[0].get('held'))
        self.post_as(orch, '/api/send', {'thread': tid, 'text': 'Also run the linter.'})
        followup = [m for m in self.snapshot()['messages'] if m['thread'] == tid and m['id'] != first['id']]
        self.assertEqual(len(followup), 1)
        self.assertIn('Also run the linter.', followup[0]['text'])


class StrictCreation(ThreadCreationBoard):
    def test_registered_orchestrator_starts_and_can_message_the_new_thread(self):
        self.check_creation()


class BalancedCreation(ThreadCreationBoard):
    preset = 'balanced'

    def test_registered_orchestrator_starts_and_can_message_the_new_thread(self):
        self.check_creation()


class HandsOffCreation(ThreadCreationBoard):
    preset = 'hands-off'

    def test_registered_orchestrator_starts_and_can_message_the_new_thread(self):
        self.check_creation()
