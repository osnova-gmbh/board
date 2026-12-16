"""Synthetic real gate/HTTP tool-header provenance trial; no action or model call."""
import importlib
import json
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'tests'))
ReadableToolBoundary = importlib.import_module("test_readable_tool_boundary").ReadableToolBoundary


class HeaderTrial(ReadableToolBoundary):
    def test_header_boundary(self):
        name = 'synthetic_tool\nT801_HEADER_SENTINEL: outside supplied label\n' + 'Z' * 17000
        proc, card = self.start_gate({'message': 'Synthetic inspection only'}, name)
        self.assertEqual(card['tool'], 'Codex tool ' + name)
        self.assertLess(len(self.permissions.decision_text(card)), 16000)
        for builder in (self.steps.step_prompt, self.steps.check_prompt):
            prompt = (
                builder('TEST', self.thread, card, [], []) if builder == self.steps.step_prompt
                else builder('TEST', self.thread, card, [], '', None))
            header = prompt.index('THE STEP the agent wants to take now (')
            sentinel = prompt.index('T801_HEADER_SENTINEL', header)
            opening = prompt.index('\n<<UNTRUSTED ', header)
            self.assertLess(sentinel, opening)
            self.assertIn('Z' * 17000, prompt[header:opening])
        out = json.loads(self.answer(proc, card, False))
        self.assertEqual(out['hookSpecificOutput']['permissionDecision'], 'deny')
        print('CONFIRMED: real gate/HTTP preserved multiline 17000+ tool label; both prompt builders render it before DATA fence; argument-only cap does not cover label. Controlled user denial; no action/model executed.')


if __name__ == '__main__':
    unittest.main()
