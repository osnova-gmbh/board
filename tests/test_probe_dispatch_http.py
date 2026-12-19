"""Probe decisions must launch an actual owned child, never a recorded start call."""
import json
from pathlib import Path

from test_policy_decisions_real import PolicyDecisionBoard

SPAWN = ('DECISION: spawn\nREASON: needs evidence: does the parser handle UTF-16 files?\n'
         'SPAWN: utf16 check | scratch | whether the parser reads UTF-16 files | a tiny UTF-16 sample file and the parser output')


class ProbeDispatch(PolicyDecisionBoard):
    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        seed['threads']['T5'].pop('kind')

    def test_reasonless_probe_is_returned_then_local_work_runs_without_a_probe(self):
        reply = SPAWN.replace('REASON: needs evidence: does the parser handle UTF-16 files?', 'REASON:')
        self.decide([reply, reply])
        saved = self.snapshot()
        self.assertFalse(any(t.get('kind') == 'probe' for t in saved['threads'].values()))
        self.assertEqual(len(self.records(self.prompts)), 2)
        self.assertIn('had no REASON line', self.records(self.prompts)[1]['text'])
        self.assertIn('wire it into the CLI', self.records(self.calls)[0]['text'])

    def test_valid_probe_runs_in_its_real_scratch_folder_and_keeps_parent_waiting(self):
        self.reply_file.write_text(json.dumps([SPAWN, SPAWN]), encoding='utf-8')
        self.assertEqual(self.command(op='decide', thread='T5', message='previous-answer')['decision'], 'spawn')
        self.until(lambda: self.records(self.calls), lambda rows: any(r['kind'] == 'run' for r in rows))
        saved = self.snapshot()
        tid, child = next((tid, t) for tid, t in saved['threads'].items() if t.get('kind') == 'probe')
        self.addCleanup(self.request, '/api/stop', {'thread': tid})
        self.assertEqual(child['spawned_by'], 'T5')
        self.assertEqual(child['run'], 'running')
        self.assertTrue(Path(child['cwd']).is_dir())
        self.assertTrue(Path(child['cwd']).resolve().is_relative_to(self.data.resolve()))
        self.assertNotEqual(child['cwd'], str(self.data))
        [call] = [r for r in self.records(self.calls) if r['kind'] == 'run']
        self.assertEqual(Path(call['cwd']), Path(child['cwd']))
        self.assertIn('UTF-16', call['text'])
        self.assertEqual(saved['threads']['T5']['waitingProbe'], tid)
        self.assertEqual(saved['threads']['T5']['needs'], f'waiting for probe {tid}')
        self.assertTrue(child['probeScratch'])
        self.assertEqual(saved['threads']['T5']['lastDecision']['words'], 'probe')
        self.assertIn('End with RESULT / EVIDENCE / CONFIDENCE lines', call['text'])
        self.assertNotEqual(saved['threads']['T5']['run'], 'running')
        self.assertEqual(self.decisions()[-1]['probe'], tid)
        self.assertEqual(self.command(op='decide', thread='T5', message='previous-answer')['decision'], 'continue')
        again = self.snapshot()
        self.assertEqual([k for k, t in again['threads'].items() if t.get('kind') == 'probe'], [tid])
        self.assertEqual(again['threads']['T5']['waitingProbe'], tid)
        self.assertEqual(len([r for r in self.records(self.calls) if r['kind'] == 'run']), 1)

    def test_outside_folder_probe_is_refused_and_the_parent_does_read_only_checks_itself(self):
        reply = SPAWN.replace('| scratch |', f'| {self.data.parent} |')
        _, messages = self.decide([reply])
        self.assertFalse(any(t.get('kind') == 'probe' for t in self.snapshot()['threads'].values()))
        self.assertIn('whether the parser reads UTF-16 files', messages[0]['text'])
        self.assertIn('read-only checks', messages[0]['text'])
        self.assertIn('no probe', self.decisions()[-1]['reason'])
