"""Permission caller identity, retries and refusals through real processes, HTTP and SQLite."""
import hashlib
import json
import time

from fixtures.continuity.stand_in import FAKE, make_python_cli

from http_board import HTTPBoard


class CallerIdentity(HTTPBoard):
    def prepare_seed(self, seed):
        for tid, thread in seed['threads'].items():
            thread['runId'] = 'main1' if tid == 'ORCH' else 'r1'

    def body(self, thread='T5', run='r1', **changes):
        return {'id': 'aa11bb22cc33', 'thread': thread, 'run': run, 'tool': 'Bash',
                'input': {'command': 'echo hi'}, 'at': '2026-12-13T00:00:00Z',
                'proof_sha256': hashlib.sha256(b'secret').hexdigest(), **changes}

    def test_run_descendant_retries_one_durable_question(self):
        caller = self.caller('T5')
        for _ in range(2):
            self.post_as(caller, '/api/perm/ask', self.body(), descendant=True)
        saved = self.snapshot()
        self.assertEqual([p['id'] for p in saved['permissions']], ['aa11bb22cc33'])
        self.assertFalse(any(e.get('decision') == 'agent-refused' for e in self.decisions()))

    def test_pid_and_start_time_identify_a_run_without_a_live_process_object(self):
        caller = self.caller('T5')
        # The independent server has only the persisted PID/start-time record, not
        # this parent interpreter's Popen object. A fresh reader sees that identity.
        saved = self.snapshot()['threads']['T5']
        self.assertEqual(saved['pid'], caller.pid)
        self.assertIsNotNone(saved['pidStarted'])
        self.post_as(caller, '/api/perm/peek', self.body(), descendant=True)

    def test_orchestrator_main_and_intake_are_both_named(self):
        main = self.caller('ORCH')
        intake = self.caller('ORCH', intake='intake1')
        for caller, run in ((main, 'main1'), (intake, 'intake1')):
            with self.subTest(run=run):
                self.post_as(caller, '/api/perm/peek', self.body('ORCH', run), descendant=True)
        saved = self.snapshot()['threads']['ORCH']
        self.assertEqual(saved['pid'], main.pid)
        self.assertEqual(saved['intakeLane']['cur']['pid'], intake.pid)

    def test_other_thread_is_refused_with_durable_reason(self):
        caller = self.caller('T6')
        self.caller('T5')
        self.post_as(caller, '/api/perm/peek', self.body(), expected=403, descendant=True)
        refused = [e['message'] for e in self.decisions() if e.get('decision') == 'agent-refused']
        self.assertTrue(any('thread T6' in message for message in refused), refused)
        self.assertFalse(self.snapshot()['permissions'])

    def test_stale_run_is_refused_with_durable_reason(self):
        caller = self.caller('T5')
        self.post_as(caller, '/api/perm/peek', self.body(run='oldrun'), expected=403, descendant=True)
        refused = [e['message'] for e in self.decisions() if e.get('decision') == 'agent-refused']
        self.assertTrue(any("not this thread's current one" in message for message in refused), refused)
        self.assertFalse(self.snapshot()['permissions'])

    def test_question_identity_cannot_be_taken_over_by_changed_proof_thread_or_run(self):
        caller = self.caller('T5')
        self.caller('T6')
        self.post_as(caller, '/api/perm/ask', self.body(), descendant=True)
        before = self.snapshot()['permissions']
        for change, expected in (({'proof_sha256': hashlib.sha256(b'other').hexdigest()}, 400),
                                 ({'thread': 'T6'}, 403), ({'run': 'other'}, 403)):
            with self.subTest(change=change):
                self.post_as(caller, '/api/perm/ask', self.body(**change), expected=expected, descendant=True)
                self.assertEqual(self.snapshot()['permissions'], before)


    def test_permission_retry_is_bound_to_real_execution_folder_and_command(self):
        caller = self.caller('T5')
        folder = self.data / 'worktree'
        folder.mkdir()
        original = self.body(cwd=str(folder))
        for body, expected in ((original, 200), (original, 200),
                               ({**original, 'cwd': str(self.data)}, 400),
                               ({**original, 'input': {'command': 'another command'}}, 400)):
            self.post_as(caller, '/api/perm/ask', body, expected=expected, descendant=True)
        [card] = self.snapshot()['permissions']
        self.assertEqual((card['cwd'], card['state']), (str(folder), 'waiting'))

    def test_invalid_execution_metadata_is_not_persisted(self):
        caller = self.caller('T5')
        for n, cwd in enumerate(({}, '', 'bad\x00folder', '//host/share')):
            self.post_as(caller, '/api/perm/ask', self.body(id=f'{n + 1:012x}', cwd=cwd), descendant=True)
        cards = self.snapshot()['permissions']
        self.assertEqual(len(cards), 4)
        self.assertTrue(all('cwd' not in card for card in cards))

    def test_forged_decision_fields_do_not_allow_a_permission(self):
        caller = self.caller('T5')
        self.post_as(caller, '/api/perm/ask', self.body(state='allowed', auto=True, by='policy', message='fine'),
                     descendant=True)
        [card] = self.snapshot()['permissions']
        self.assertEqual(card['state'], 'waiting')
        self.assertNotIn('by', card)
        self.assertNotIn('message', card)

    def test_missing_proof_cannot_create_a_card(self):
        caller = self.caller('T5')
        before = self.snapshot()
        self.post_as(caller, '/api/perm/ask', self.body(proof_sha256=''), expected=400, descendant=True)
        self.assertEqual(self.snapshot(), before)

    def test_unknown_other_stale_and_idle_callers_cannot_create_permission_cards(self):
        owner = self.caller('T5')
        other = self.caller('T6')
        unknown = self.caller()
        for caller, body in ((unknown, self.body()), (other, self.body()),
                             (owner, self.body(run='old')), (owner, self.body(thread='ORCH', run='main1'))):
            with self.subTest(body=body, pid=caller.pid):
                self.post_as(caller, '/api/perm/ask', body, expected=403, descendant=True)
                self.assertFalse(self.snapshot()['permissions'])


class IntakeStartup(HTTPBoard):
    def prepare_environment(self, env):
        # Exercise correction merging with an explicit batching window. Default user intake starts immediately.
        env['BOARD_INTAKE_SETTLE'] = '4'
        self.receipt = self.data / 'early-permissions.jsonl'
        control = self.data / 'provider.json'
        control.write_text(json.dumps({'dir': str(self.data / 'provider')}), encoding='utf-8')
        script = self.data / 'provider.py'
        script.write_text(f'''import http.client,json,os,runpy,sys
if '--mcp-config' in sys.argv:
    cfg=json.loads(sys.argv[sys.argv.index('--mcp-config')+1])['mcpServers']['board']['env']
    port=cfg['BOARD_PORT']
    c=http.client.HTTPConnection('127.0.0.1',int(port),timeout=60)
    body={{'thread':cfg['BOARD_THREAD'],'run':cfg['BOARD_RUN'],'tool':'Bash','input':{{'command':'echo hi'}}}}
    c.request('POST','/api/perm/peek',json.dumps(body),{{'Origin':'http://127.0.0.1:'+port,'Content-Type':'application/json'}})
    response=c.getresponse()
    record={{'run':cfg['BOARD_RUN'],'pid':os.getpid(),'status':response.status,'body':response.read().decode()}}
    c.close()
    with open({str(self.receipt)!r},'a',encoding='utf-8') as f:f.write(json.dumps(record)+'\\n')
runpy.run_path({str(FAKE)!r},run_name='__main__')
''', encoding='utf-8')
        env.update(BOARD_CLAUDE=make_python_cli(self.data / 'bin', script, name='claude'),
                   FAKE_CLAUDE_CTL=str(control), BOARD_SELF_UPDATE='0', BOARD_CLEANUP='0')

    def prepare_seed(self, seed):
        thread = seed['threads']['ORCH']
        thread.pop('hold')
        thread.update(engine='claude', kind='probe')

    def records(self):
        return [json.loads(line) for line in self.receipt.read_text(encoding='utf-8').splitlines()] if self.receipt.exists() else []

    def until(self, read, condition):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            value = read()
            if condition(value):
                return value
            time.sleep(0.05)
        self.fail(f'intake did not reach expected state: {value}')

    def test_actual_intake_child_can_ask_at_startup_next_to_the_busy_main_run(self):
        self.request('/api/send', {'thread': 'ORCH', 'text': 'Main work FAKE-SLOW 120', 'via': 'typed', 'request_id': 'main'}, bearer=True)
        self.until(self.records, bool)
        admitted = []
        for key, text in (('intake', 'Independent intake work FAKE-SLOW 120'),
                          ('correction', 'Correction to the independent intake task')):
            body = {'thread': 'ORCH', 'text': text, 'via': 'typed', 'request_id': key}
            _, raw = self.request('/api/send', body, bearer=True)
            receipt = json.loads(raw)
            self.assertTrue(receipt['queued'])
            self.assertEqual(receipt['message']['text'], text)
            self.assertEqual(receipt['thread']['id'], 'ORCH')
            self.assertEqual(json.loads(self.request('/api/send', body, bearer=True)[1])['id'], receipt['id'])
            admitted.append(receipt['id'])
        records = self.until(self.records, lambda rows: len(rows) == 2)
        self.assertEqual([row['status'] for row in records], [200, 200], records)
        saved = self.until(self.snapshot, lambda state: bool(state['threads']['ORCH'].get('intakeLane', {}).get('cur', {}).get('pid')))
        main = saved['threads']['ORCH']
        current = main['intakeLane']['cur']
        self.assertNotEqual(main['pid'], current['pid'])
        self.assertEqual({row['run'] for row in records}, {main['runId'], current['run']})
        roots = {main['runId']: main['pid'], current['run']: current['pid']}
        for record in records:
            chain = self.evaluate('from board import peers; print(json.dumps(peers.ancestry(int(sys.argv[2]))))', record['pid'])
            self.assertIsNotNone(chain)
            self.assertIn(roots[record['run']], chain)
            self.assertNotIn(next(pid for run, pid in roots.items() if run != record['run']), chain)
        self.assertEqual(sorted(message['state'] for message in saved['messages']), ['intake', 'merged', 'running'])
        by_id = {message['id']: message for message in saved['messages']}
        self.assertEqual(by_id[admitted[0]]['merged'], [admitted[1]])
        self.assertEqual(by_id[admitted[1]]['mergedInto'], admitted[0])
        provider_calls = [json.loads(line) for line in (self.data / 'provider' / 'calls.jsonl').read_text(encoding='utf-8').splitlines()]
        intake_prompts = [call['text'] for call in provider_calls if call['kind'] == 'run'
                          and 'Independent intake work' in call['text']]
        self.assertEqual(len(intake_prompts), 1)
        self.assertIn('Correction to the independent intake task', intake_prompts[0])
        self.request('/api/stop-all', {})
        self.until(self.snapshot, lambda state: not state['threads']['ORCH'].get('intakeLane', {}).get('cur'))
