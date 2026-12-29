"""Independent reviews use real Git snapshots, persisted children and read-only CLI arguments."""
import json
import subprocess
from pathlib import Path

from test_policy_decisions_real import PolicyDecisionBoard


class ReviewerLaunch(PolicyDecisionBoard):
    def prepare_environment(self, env):
        super().prepare_environment(env)
        settings = self.data / 'policy.json'
        configured = json.loads(settings.read_text(encoding='utf-8'))
        configured['protected_setup'] = ', '.join(f'the protected deployment setup for service {i}' for i in range(600))
        settings.write_text(json.dumps(configured), encoding='utf-8')
        self.argv = self.data / 'review-argv.json'
        self.rules_receipt = self.data / 'review-rules.txt'
        self.cwd_receipt = self.data / 'review-cwd.txt'
        script = self.data / 'provider.py'
        source = script.read_text(encoding='utf-8').replace('provider.work=work',
            f'pathlib.Path({str(self.argv)!r}).write_text(json.dumps(sys.argv[1:]),encoding="utf-8")\n'
            f'    pathlib.Path({str(self.cwd_receipt)!r}).write_text(str(pathlib.Path.cwd()),encoding="utf-8")\n'
            f'    rules = pathlib.Path(sys.argv[sys.argv.index("--append-system-prompt-file")+1]).read_text(encoding="utf-8") if "--append-system-prompt-file" in sys.argv else sys.argv[sys.argv.index("--append-system-prompt")+1]\n'
            f'    pathlib.Path({str(self.rules_receipt)!r}).write_text(rules,encoding="utf-8")\n'
            '    provider.work=work')
        script.write_text(source, encoding='utf-8')
        env.update(BOARD_AGY=str(self.data / 'absent-agy'),
                   BOARD_PI=str(self.data / 'absent-pi'))

    def running_review(self, tid):
        """The provider logs its call before the board persists the child as running; wait for that state."""
        return self.until(self.snapshot, lambda state: state['threads'][tid]['run'] == 'running')

    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        self.repo = self.data / 'work'
        self.repo.mkdir()
        self.git(self.repo, 'init', '-b', 'main')
        (self.repo / 'parser.py').write_text('answer = 1\n', encoding='utf-8')
        self.git(self.repo, 'add', 'parser.py')
        self.git(self.repo, 'commit', '-m', 'initial parser')
        (self.repo / 'parser.py').write_text(''.join(f'value_{i} = {i}\n' for i in range(300))
                                               if 'gated' in self._testMethodName else 'answer = 2\n', encoding='utf-8')
        seed['threads']['T5'].update(cwd=str(self.repo), engine='codex', effort='xhigh' if 'user_requested' in self._testMethodName else 'low')
        seed['threads']['T5'].pop('kind')
        seed['messages'][0]['answer'] = ('Fixed the parser; pytest tests/test_parser.py: 5 passed. '
                'Live localhost HTTP smoke returned 200.\nDONE: parser fixed\nLEFT: nothing\nNEEDS YOU: nothing\n'
                'GOAL REACHED: yes\nCHECKPOINT: none\nprivate review marker — do not expose in argv')

    def test_user_requested_review_launches_a_fresh_read_only_child_without_spending_gate_start(self):
        self.request('/api/send', {'thread': 'T5', 'text': 'Independent quality review', 'via': 'typed'}, bearer=True)
        saved = self.until(self.snapshot, lambda state: any(t.get('reviewOf') == 'T5' for t in state['threads'].values()))
        tid, child = next((tid, t) for tid, t in saved['threads'].items() if t.get('reviewOf') == 'T5')
        self.addCleanup(self.request, '/api/stop', {'thread': tid})
        self.until(lambda: self.records(self.calls), lambda rows: any(r['kind'] == 'run' for r in rows))
        saved = self.running_review(tid)
        child = saved['threads'][tid]
        self.assertEqual(child['run'], 'running')
        args = json.loads(self.argv.read_text(encoding='utf-8'))
        self.assertEqual(args[args.index('--model') + 1], 'opus')
        self.assertEqual(args[args.index('--effort') + 1], 'xhigh')
        self.assertEqual(child['engine'], 'claude')
        self.assertEqual(child['reviewKind'], 'quality')
        self.assertEqual(child['model'], 'opus')
        self.assertEqual(saved['threads']['T5'].get('gateStarts', 0), 0)
        self.assertEqual(saved['threads']['T5']['waitingReview'], tid)
        self.assertTrue(self.repo.samefile(self.cwd_receipt.read_text(encoding='utf-8')))
        self.assertNotIn('--resume', args)
        self.assertNotIn(call_marker := 'private review marker — do not expose in argv', ' '.join(args))
        self.assertNotIn('--append-system-prompt', args)
        self.assertLess(len(subprocess.list2cmdline(args)), 32767)
        self.assertEqual(self.rules_receipt.read_text(encoding='utf-8'),
                         self.evaluate('from board import prompts; print(json.dumps(prompts.rules()))'))
        delivered = args[args.index('--append-system-prompt-file') + 1]
        self.assertTrue(self.data.resolve() in Path(delivered).resolve().parents)
        denied = args[args.index('--disallowedTools') + 1].split(',')
        self.assertTrue({'Write', 'Edit', 'MultiEdit', 'NotebookEdit'}.issubset(denied))
        self.assertTrue(child['reviewSeen']['snapshot_digest'])
        [call] = [r for r in self.records(self.calls) if r['kind'] == 'run']
        self.assertIn('INDEPENDENT reviewer', call['text'])
        self.assertIn(call_marker, call['text'])
        self.assertGreater(len(self.rules_receipt.read_text(encoding='utf-8')), 32767)

    def test_gated_completion_launches_the_real_reviewer_for_the_measured_git_snapshot(self):
        self.reply_file.write_text(json.dumps(['DECISION: complete\nREASON: parser and CLI checks pass']), encoding='utf-8')
        result = self.command(op='decide', thread='T5', message='previous-answer')
        self.assertEqual(result['decision'], 'review')
        self.until(lambda: self.records(self.calls), lambda rows: any(r['kind'] == 'run' for r in rows))
        saved = self.until(self.snapshot, lambda state: any(t.get('reviewOf') == 'T5' for t in state['threads'].values()))
        tid = next(tid for tid, t in saved['threads'].items() if t.get('reviewOf') == 'T5')
        self.addCleanup(self.request, '/api/stop', {'thread': tid})
        saved = self.running_review(tid)
        child = saved['threads'][tid]
        self.assertEqual(child['reviewLevel'], 'deep')
        self.assertEqual(child['reviewKind'], 'quality')
        self.assertTrue(child['reviewSeen']['snapshot_digest'])
        self.assertEqual(child['run'], 'running')
        self.assertEqual(saved['threads']['T5']['gateStarts'], 1)
        self.assertFalse(saved['threads']['T5'].get('complete'))
        args = json.loads(self.argv.read_text(encoding='utf-8'))
        self.assertEqual(args[args.index('--model') + 1], 'opus')
        self.assertEqual(args[args.index('--effort') + 1], 'low')

        decision = next(d for d in reversed(self.decisions()) if d['decision'] == 'review')
        self.assertEqual((decision['proposed'], decision['gate']['level'], decision['gate']['mode']),
                         ('complete', 'deep', 'full'))
        self.assertEqual((decision['gate']['code_files'], decision['gate']['code_lines']), (1, 301))
        self.assertIn('runs a quality review', decision['reason'])

    def test_small_measured_completion_needs_no_reviewer_or_worker(self):
        self.reply_file.write_text(json.dumps(['DECISION: complete\nREASON: parser and CLI checks pass']), encoding='utf-8')
        result = self.command(op='decide', thread='T5', message='previous-answer')
        self.assertEqual(result['decision'], 'complete')
        saved = self.snapshot()
        self.assertTrue(saved['threads']['T5']['complete'])
        self.assertFalse(any(t.get('reviewOf') == 'T5' for t in saved['threads'].values()))
        self.assertEqual(self.records(self.calls), [])
        self.assertEqual(self.decisions()[-1]['gate']['reviews'], [])
