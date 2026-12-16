"""Independent isolated runtime probes; never execute the proposed tool actions."""
import importlib
import json
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tests'))
boundary = importlib.import_module("test_readable_tool_boundary")


class IndependentTrials(boundary.ReadableToolBoundary):
    def test_independent_malformed_fence_preserves_action(self):
        from board import decider
        self.enterContext(mock.patch.dict('os.environ', BOARD_POLICY='hands-off'))
        prompts = []
        def deny(prompt, cwd):
            prompts.append(prompt)
            return 'STEP: deny\nREASON: Synthetic review; execute nothing.\nSAY: Leave blocked.', {}
        self.enterContext(mock.patch.object(decider, 'ENGINE', deny))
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
        (ROOT / 'review-evidence/T801/malformed-fence-prompt.txt').write_text(prompts[0], encoding='utf-8')
        self.assertIn('PUBLISH_PACKAGE_SENTINEL', prompts[0], 'complete action must survive decision rendering')

    def test_independent_size_boundary_and_negative_control(self):
        from board import decider
        self.enterContext(mock.patch.dict('os.environ', BOARD_POLICY='hands-off'))
        prompts = []
        def deny(prompt, cwd):
            prompts.append(prompt)
            return 'STEP: deny\nREASON: Synthetic boundary trial.\nSAY: Leave blocked.', {}
        self.enterContext(mock.patch.object(decider, 'ENGINE', deny))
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
