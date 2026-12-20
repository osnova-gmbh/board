"""Private decider and summary prompts travel over actual child stdin, never argv."""
import json

from fixtures.continuity.stand_in import make_python_cli
from http_board import HTTPBoard


class ProviderStdin(HTTPBoard):
    def prepare_environment(self, env):
        self.receipt = self.data / 'provider-input.jsonl'
        source = self.data / 'provider.py'
        source.write_text(f'''import json,sys
sys.stdin.reconfigure(encoding="utf-8")
text=sys.stdin.read()
with open({str(self.receipt)!r},'a',encoding='utf-8') as out:
    out.write(json.dumps({{'argv':sys.argv[1:],'stdin':text}})+'\\n')
reply=json.dumps({{'title':'Checked result','subtitle':'Ready','summary':'Task: check.\\nReady.','open':'','buttons':[]}}) if 'summary-secret' in text else 'DECISION: complete\\nREASON: actual checks passed'
print(json.dumps({{'result':reply,'is_error':False,'total_cost_usd':0.001}}))
''', encoding='utf-8')
        env['BOARD_CLAUDE'] = make_python_cli(self.data / 'bin', source, name='claude')
        (self.data / 'settings.json').write_text(json.dumps({'agents': 'claude', 'continuity': {}}), encoding='utf-8')

    def test_private_decider_and_summary_text_reaches_only_stdin(self):
        prompts = ['decision-secret — $(private) & keep this private', 'summary-secret — $(private) & keep this private']
        result = self.evaluate('''
from board import decider, summaries
first, info = decider.run_engine_claude(sys.argv[2], sys.argv[4])
second = summaries.summary_note(sys.argv[3], 'T5')
print(json.dumps({'first':first,'error':info.get('error'),'second':second}))
''', *prompts, self.data)
        self.assertIn('DECISION: complete', result['first'])
        self.assertFalse(result['error'])
        self.assertEqual(result['second']['summary'], 'Task: check.\nReady.')
        calls = [json.loads(line) for line in self.receipt.read_text(encoding='utf-8').splitlines()]
        self.assertEqual([call['stdin'] for call in calls], prompts)
        for prompt, call in zip(prompts, calls, strict=True):
            self.assertNotIn(prompt, ' '.join(call['argv']))
