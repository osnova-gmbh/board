"""The real decision engine must gate actual child launch and persist its result."""
import json
import time

from fixtures.continuity.stand_in import FAKE, make_python_cli
from http_board import HTTPBoard

ANSWER = ('Fixed the parser.\nDONE: fixed the parser bug\nLEFT: wire it into the CLI\n'
          'NEEDS YOU: nothing\nGOAL REACHED: no\nCHECKPOINT: none\nOPTION: wire it | Wire it into the CLI')
REPLY = ('DECISION: continue\nREASON: authority rule 1: local work inside the goal\n'
         'MESSAGE: Wire the parser into cli.py (the --parse flag), then run pytest tests/test_cli.py '
         'and report the result. FAKE-SLOW 120')


class DecisionAdmission(HTTPBoard):
    def prepare_environment(self, env):
        self.calls = self.data / 'provider/calls.jsonl'
        self.prompts = self.data / 'decision-prompts.jsonl'
        self.reply_file = self.data / 'decision-replies.json'
        self.reply_file.write_text(json.dumps([REPLY]), encoding='utf-8')
        control = self.data / 'provider.json'
        control.write_text(json.dumps({'dir': str(self.calls.parent)}), encoding='utf-8')
        (self.data / 'settings.json').write_text(json.dumps({'agents': 'claude', 'continuity': {}}), encoding='utf-8')
        script = self.data / 'provider.py'
        script.write_text(f'''import importlib.util,json,os,pathlib,sys,time
sys.stdin.reconfigure(encoding="utf-8")
if '--output-format' in sys.argv and sys.argv[sys.argv.index('--output-format')+1]=='json':
    text=sys.stdin.read()
    if all(field in text for field in ('"title"','"subtitle"','"summary"','"buttons"')):
        summary=json.dumps({{'title':'Checked result','subtitle':'Ready','summary':'Task: check the result.\\nDone.','open':'','buttons':[]}})
        print(json.dumps({{'result':summary,'is_error':False,'total_cost_usd':0.001}}),flush=True)
        sys.exit(0)
    env={{k:os.environ[k] for k in ('CLAUDE_CODE_PROMPT_CACHE_TTL','FORCE_PROMPT_CACHING_5M','DISABLE_PROMPT_CACHING','CLAUDE_CODE_DISABLE_CLAUDE_MDS') if k in os.environ}}
    with open({str(self.prompts)!r},'a',encoding='utf-8') as f:f.write(json.dumps({{'text':text,'argv':sys.argv[1:],'env':env}})+'\\n')
    replies=pathlib.Path({str(self.reply_file)!r})
    queue=json.loads(replies.read_text(encoding='utf-8'))
    if not queue:raise RuntimeError('external model reply queue exhausted')
    reply=queue.pop(0)
    replies.write_text(json.dumps(queue),encoding='utf-8')
    print(json.dumps({{'result':reply,'is_error':False,'total_cost_usd':0.001}}),flush=True)
else:
    spec=importlib.util.spec_from_file_location('external_provider',{str(FAKE)!r})
    provider=importlib.util.module_from_spec(spec);spec.loader.exec_module(provider)
    def work(text,cwd,say):
        say('external provider is processing the turn')
        time.sleep(120)
        return 'Done.'
    provider.work=work
    provider.main()
''', encoding='utf-8')
        env.update(BOARD_CLAUDE=make_python_cli(self.data / 'bin', script, name='claude'),
                   FAKE_CLAUDE_CTL=str(control), BOARD_SELF_UPDATE='0', BOARD_CLEANUP='0')

    def prepare_seed(self, seed):
        cap = self.evaluate('from board import config; print(json.dumps(config.SPEND_CAP_PER_HOUR))')
        thread = seed['threads']['T5']
        thread.pop('hold')
        thread.update(engine='claude', kind='probe', goal='make the parser work', options=[], needs='')
        at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - 60))
        seed['messages'] = [{'id': 'previous-answer', 'thread': 'T5', 'text': 'go', 'state': 'answered',
                             'answer': ANSWER, 'at': at, 'startedAt': at, 'answeredAt': at, 'cost': cap * self.ratio}]

    def records(self, path):
        return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()] if path.exists() else []

    def until(self, read, condition):
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            value = read()
            if condition(value):
                return value
            time.sleep(0.05)
        self.fail(f'decision admission did not reach expected state: {value}')

    def check_admission(self, expected):
        self.decide_and_check(expected)

    def decide_and_check(self, expected):
        decision = self.command(op='decide', thread='T5', message='previous-answer')['decision']
        self.assertEqual(decision, expected)
        if expected == 'rest':
            saved = self.snapshot()
            self.assertNotEqual(saved['threads']['T5']['run'], 'running')
            self.assertTrue(saved['threads']['T5']['limit'])
            self.assertFalse(self.records(self.calls))
            self.assertFalse(self.records(self.prompts))
            self.assertEqual(len([m for m in saved['messages'] if m['thread'] == 'T5']), 1)
            self.assertTrue(any(event.get('decision') == 'rest' for event in self.decisions()))
            return
        calls = self.until(lambda: self.records(self.calls), lambda rows: any(row['kind'] == 'run' for row in rows))
        self.assertEqual(sum(row['kind'] == 'run' for row in calls), 1)
        saved = self.snapshot()
        sent = [message for message in saved['messages'] if message['id'] != 'previous-answer' and message['thread'] == 'T5']
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]['state'], 'running')
        self.assertTrue(sent[0]['by_orch'])
        self.assertTrue(sent[0]['text'].startswith('Decision: Wire the parser'))
        log = [entry for entry in self.decisions() if entry.get('thread') == 'T5' and entry.get('decision') == 'continue']
        self.assertEqual(len(log), 1)
        self.assertEqual((sent[0]['ref'], sent[0]['decider']), (log[0]['id'], 'engine'))
        self.assertRegex(log[0]['id'], r'^[a-z2-7]{8}$')
        self.assertIn('rule 1', log[0]['reason'])
        self.assertEqual(log[0]['inputs']['done'], 'fixed the parser bug')
        self.assertEqual(saved['threads']['T5']['lastDecision']['words'], 'continue')
        self.assertNotIn('deciding', saved['threads']['T5'])
        prompts = self.records(self.prompts)
        self.assertEqual(len(prompts), 1)
        for part in ('AUTHORITY', 'fixed the parser bug', 'LEFT: wire it into the CLI', 'Spent this hour', 'Earlier decisions'):
            self.assertIn(part, prompts[0]['text'])
        self.assertNotIn('OPTION: wire it', prompts[0]['text'])
        self.call = prompts[0]
        self.request('/api/threads/hold', {'thread': 'T5', 'why': 'end admission test', 'stop': True})
        self.until(self.snapshot, lambda state: state['threads']['T5']['run'] != 'running')


class BudgetAllows(DecisionAdmission):
    ratio = 1.0

    def test_at_cap_the_real_decision_launches_one_child(self):
        self.check_admission('continue')


    def test_decision_call_is_the_cheap_one_and_still_decides(self):
        """The engine call the board really started: the board's short system prompt (not Claude Code's own), only the
        read tools, the 5-minute prompt cache and no CLAUDE.md; its reply still parses into the decision that ran."""
        self.check_admission('continue')
        argv, env = self.call['argv'], self.call['env']
        system = argv[argv.index('--system-prompt') + 1]
        self.assertIn('Read, Grep and Glob', system)
        self.assertLess(len(system), 1000)
        self.assertEqual(argv[argv.index('--tools') + 1], 'Read,Grep,Glob')
        self.assertEqual(argv[argv.index('--allowedTools') + 1], 'Read,Grep,Glob')
        self.assertNotIn('--append-system-prompt', argv)
        self.assertNotIn('--max-turns', argv)                 # a decision may read the folder over several turns
        self.assertEqual(env, {'CLAUDE_CODE_PROMPT_CACHE_TTL': '5m', 'FORCE_PROMPT_CACHING_5M': '1',
                               'CLAUDE_CODE_DISABLE_CLAUDE_MDS': '1'})


class BudgetRests(DecisionAdmission):
    ratio = 1.1

    def test_over_cap_the_real_brake_prevents_decider_and_child_launch(self):
        self.check_admission('rest')
