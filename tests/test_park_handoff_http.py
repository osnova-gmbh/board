"""Repeated unfounded parking hands actual completed work to ORCH only once."""
from test_decision_admission_real import ANSWER
from test_policy_decisions_real import PolicyDecisionBoard


class ParkHandoff(PolicyDecisionBoard):
    def prepare_environment(self, env):
        super().prepare_environment(env)
        self.release = self.data / 'finish-worker'
        script = self.data / 'provider.py'
        source = script.read_text(encoding='utf-8')
        old = "time.sleep(120)\n        return 'Done.'"
        assert old in source
        source = source.replace('provider.work=work', "provider.CLOSING=''\n    provider.work=work")
        source = source.replace(old, 'deadline=time.monotonic()+60\n'
                                f'        while not pathlib.Path({str(self.release)!r}).exists():\n'
                                "            if time.monotonic()>deadline:raise RuntimeError('worker not released')\n"
                                '            time.sleep(0.05)\n'
                                f'        return {ANSWER!r}')
        script.write_text(source, encoding='utf-8')

    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        seed['threads']['T5'].pop('kind')

    def check_handoff(self, reply, instruction):
        _, messages = self.decide([reply] * 4)
        self.assertIn(instruction, messages[0]['text'])
        self.release.touch()
        saved = self.until(self.snapshot,
                           lambda state: state['threads']['T5'].get('parked', {}).get('on') == 'orchestrator')
        thread = saved['threads']['T5']
        self.assertEqual(thread['needs'], '')
        self.assertIn('wire it into the CLI', thread['handoff']['item'])
        self.assertEqual(len([r for r in self.records(self.calls) if r['kind'] == 'run']), 1)
        completed = next(m for m in saved['messages'] if m['id'] == messages[0]['id'])
        self.assertEqual(completed['state'], 'answered')
        self.assertIn('LEFT: wire it into the CLI', completed['answer'])

    def test_completed_real_worker_with_the_same_open_item_is_handed_off_without_second_launch(self):
        park = ('DECISION: park\nREASON: nothing needed\n'
                'WAITS FOR: Nothing needed unless you want the CLI wired in.')
        self.check_handoff(park, 'Nothing in this thread waits for the user')

    def test_model_completion_cannot_erase_the_real_workers_repeated_open_item(self):
        done = 'DECISION: complete\nREASON: the parser works and CLI wiring was never part of the task'
        self.check_handoff(done, 'The orchestrator finds the goal reached')
