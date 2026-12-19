"""Real relay CLI, production HTTP, OS-registered callers and authoritative persistence."""
import json
import subprocess
import sys
import time

from fixtures.continuity.stand_in import make_claude
from http_board import HTTPBoard, ROOT

SCRIPT = ROOT / 'scripts' / 'relay.py'
REGISTERED_SCRIPT = r'''
import json,subprocess,sys
print('ready',flush=True)
for line in sys.stdin:
    result=subprocess.run(json.loads(line),capture_output=True,text=True,encoding='utf-8',timeout=40)
    print(json.dumps({'code':result.returncode,'out':result.stdout+result.stderr}),flush=True)
'''


class RelayBoard(HTTPBoard):
    def setUp(self):
        super().setUp()
        # Full app startup provisions this file; this focused production web fixture
        # invokes that actual provisioning function before running the standalone CLI.
        self.assertTrue(self.evaluate('from board import relay; relay.key(); print(json.dumps(relay.key_file().is_file()))'))

    def prepare_environment(self, env):
        self.calls = self.data / 'provider' / 'calls.jsonl'
        control = self.data / 'provider.json'
        control.write_text(json.dumps({'dir': str(self.calls.parent)}), encoding='utf-8')
        (self.data / 'settings.json').write_text(json.dumps({'agents': 'claude', 'continuity': {}}), encoding='utf-8')
        env.update(BOARD_CLAUDE=make_claude(self.data / 'bin'), FAKE_CLAUDE_CTL=str(control), BOARD_SELF_UPDATE='0')

    def prepare_seed(self, seed):
        seed['threads']['T5'].pop('hold', None)
        seed['threads']['T5']['engine'] = 'claude'

    def argv(self, *args, data=None):
        return [sys.executable, '-B', '-I', str(SCRIPT), '--port', str(self.port), '--data', str(data or self.data), *args]

    def call(self, *args, env=None, data=None):
        result = subprocess.run(self.argv(*args, data=data), env=env or self.env, capture_output=True,
                                text=True, encoding='utf-8', timeout=45)
        return result.returncode, result.stdout + result.stderr

    def rename(self, title='renamed'):
        return self.call('post', '/api/threads/rename', json.dumps({'thread': 'T5', 'title': title}))

    def as_a_run(self, tid):
        root = self.process(REGISTERED_SCRIPT)
        self.assertEqual(self.line(root).strip(), 'ready')
        self.command(op='register', thread=tid, pid=root.pid)
        command = self.argv('post', '/api/threads/rename', json.dumps({'thread': 'T5', 'title': 'by an agent'}))
        root.stdin.write(json.dumps(command) + '\n')
        root.stdin.flush()
        result = json.loads(self.line(root))
        self.assertEqual(result['code'], 1, result['out'])
        self.assertIn('403', result['out'])


class Live(RelayBoard):
    def test_the_users_own_process_is_accepted(self):
        status, out = self.rename()
        self.assertEqual(status, 0, out)
        self.assertEqual(self.snapshot()['threads']['T5']['title'], 'renamed')
        [entry] = [e for e in self.decisions() if e['decision'] == 'relayed']
        self.assertEqual((entry['via'], entry['message']), ('claude-desktop', '/api/threads/rename'))

    def test_a_driver_holding_only_its_own_key_is_accepted(self):
        status, key = self.call('driver-key', 'remote-agent')
        self.assertEqual(status, 0, key)
        expected = self.evaluate('from board import relay; print(json.dumps(relay.driver_key("remote-agent")))')
        self.assertEqual(key.strip(), expected)
        env = {**self.env, 'BOARD_RELAY_DRIVER_KEY': key.strip()}
        status, out = self.call('--via', 'remote-agent', 'post', '/api/threads/rename',
                                json.dumps({'thread': 'T5', 'title': 'remote'}), data=self.data / 'nowhere', env=env)
        self.assertEqual(status, 0, out)
        self.assertEqual(self.snapshot()['threads']['T5']['title'], 'remote')
        self.assertEqual([e['via'] for e in self.decisions() if e['decision'] == 'relayed'], ['remote-agent'])
        status, _ = self.call('--via', 'claude-desktop', 'post', '/api/threads/rename',
                              json.dumps({'thread': 'T5', 'title': 'x'}), data=self.data / 'nowhere', env=env)
        self.assertEqual(status, 1)
        self.assertEqual(self.snapshot()['threads']['T5']['title'], 'remote')

    def check_run_refused(self, tid):
        self.as_a_run(tid)
        self.assertEqual(self.snapshot()['threads']['T5']['title'], 'the work')
        refused = [e for e in self.decisions() if e['decision'] == 'agent-refused']
        self.assertTrue(refused)
        self.assertIn('relay signature', refused[-1]['message'])
        self.assertEqual(refused[-1]['thread'], tid)
        self.assertFalse([e for e in self.decisions() if e['decision'] == 'relayed'])

    def test_the_same_script_started_by_a_threads_run_is_refused(self):
        self.check_run_refused('T5')

    def test_and_by_the_orchestrators_run(self):
        self.check_run_refused('ORCH')

    def test_a_request_without_the_signature_is_a_sender_the_board_cant_name(self):
        self.post_as(self.caller(), '/api/threads/rename', {'thread': 'T5', 'title': 'stranger'}, expected=403)
        self.assertEqual(self.snapshot()['threads']['T5']['title'], 'the work')

    def test_a_non_ascii_signature_gets_an_answer_not_a_dropped_connection(self):
        # Execute the real signing and HTTP client in an independent user process.
        result = self.evaluate('import http.client; from board import relay; '
                               'good=relay.sign(relay.driver_key("claude-desktop"),"claude-desktop","POST","/api/threads/rename",b"{}"); '
                               'header=good.rsplit(".",1)[0]+"."+"é"*64; '
                               'client=http.client.HTTPConnection("127.0.0.1",int(sys.argv[2]),timeout=10); '
                               'client.request("POST","/api/threads/rename",b"{}",{"Origin":sys.argv[3],relay.HEADER:header}); '
                               'response=client.getresponse(); print(json.dumps([response.status,response.read().decode()])); client.close()',
                               self.port, self.origin)
        self.assertEqual(result[0], 403)
        self.assertIn('refused', result[1])

    def test_a_message_arrives_as_users_relayed_words_and_launches_a_real_child(self):
        text = 'Fix the findings, then report. FAKE-SLOW 60'
        status, out = self.call('send', 'T5', text)
        self.assertEqual(status, 0, out)
        self.addCleanup(self.request, '/api/stop', {'thread': 'T5'})
        deadline = time.monotonic() + 30
        while True:
            records = [json.loads(line) for line in self.calls.read_text(encoding='utf-8').splitlines()] if self.calls.exists() else []
            runs = [r for r in records if r['kind'] == 'run']
            if runs:
                break
            self.assertLess(time.monotonic(), deadline, 'provider did not receive the real relayed message')
            time.sleep(0.05)
        self.assertEqual(len(runs), 1)
        self.assertNotIn('The user wrote to you', runs[0]['text'])
        self.assertIn('Supervisor (claude-desktop), no user consent:', runs[0]['text'])
        messages = [m for m in self.snapshot()['messages'] if m['thread'] == 'T5']
        self.assertEqual(len(messages), 1)
        msg = messages[0]
        self.assertEqual((msg['text'], msg['relay'], msg['principal'], msg.get('from_agent')),
                         (text, 'claude-desktop', 'supervisor:claude-desktop', None))
        self.assertEqual(msg['state'], 'running')
        self.assertTrue(self.snapshot()['threads']['T5']['pid'])
