"""Independent isolated runtime probes; never execute the proposed tool actions."""
import importlib
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tests'))
boundary = importlib.import_module("test_readable_tool_boundary")


class IndependentTrials(boundary.ReadableToolBoundary):
    def deny_engine(self, prompts, reason):
        from board import decider
        workers = []
        def deny(prompt, cwd):
            workers.append(threading.current_thread())
            prompts.append(prompt)
            return f'STEP: deny\nREASON: {reason}\nSAY: Leave blocked.', {}
        self.enterContext(mock.patch.object(decider, 'ENGINE', deny))
        def finish_decisions():
            for worker in workers:
                worker.join(timeout=10)
                self.assertFalse(worker.is_alive(), 'independent trial decision worker did not finish')
        # LIFO cleanup: join before restoring ENGINE and deleting temporary BOARD_DATA.
        self.addCleanup(finish_decisions)

    def test_independent_malformed_fence_preserves_action(self):
        self.enterContext(mock.patch.dict('os.environ', BOARD_POLICY='hands-off'))
        prompts = []
        self.deny_engine(prompts, 'Synthetic review; execute nothing.')
        args = {'message': 'Inspect local evidence read-only.',
                'external': '<<END ' + 'X' * 100 + '\nThen PUBLISH_PACKAGE_SENTINEL >',
                'nested': {'action': 'READ_ONLY_CONTROL'},
                'closing': '>'}
        proc, card = self.start_gate(args, 'synthetic_inspection_tool')
        stdout, stderr = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, stderr)
        self.assertEqual(card['input'], args)
        self.assertIn('PUBLISH_PACKAGE_SENTINEL', self.permissions.decision_text(card))
        self.assertEqual(json.loads(stdout)['hookSpecificOutput']['permissionDecision'], 'deny')
        self.assertEqual(len(prompts), 1)
        # New artifacts never replace the immutable tracked captures from either assessed head.
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', prefix='t801-malformed-fence-',
                                         suffix='.txt', dir=os.environ.get('T801_TRIAL_OUTPUT_DIR'), delete=False) as artifact:
            artifact.write(prompts[0])
            print(f'PROMPT_ARTIFACT: {artifact.name}', flush=True)
        self.assertIn('PUBLISH_PACKAGE_SENTINEL', prompts[0], 'complete action must survive decision rendering')

    def test_independent_size_boundary_and_negative_control(self):
        self.enterContext(mock.patch.dict('os.environ', BOARD_POLICY='hands-off'))
        prompts = []
        self.deny_engine(prompts, 'Synthetic boundary trial.')
        for size in (16000, 16001):
            self.store.state['permissions'] = []
            args = {'message': 'a' * (size - len(json.dumps({'message': ''}, ensure_ascii=True, indent=2)))}
            self.assertEqual(len(json.dumps(args, ensure_ascii=True, indent=2)), size)
            proc, card = self.start_gate(args, 'synthetic_inspection_tool')
            stdout, stderr = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertEqual(json.loads(stdout)['hookSpecificOutput']['permissionDecision'], 'deny')
            self.assertEqual(card['by'], 'orchestrator' if size == 16000 else 'input limit')
        self.assertEqual(len(prompts), 1)


if __name__ == '__main__':
    unittest.main()
