"""A signed relay may close, reopen, continue, switch or retire a thread in its own name.

Real production HTTP server, real relay keys and signatures, OS-registered agent callers and the authoritative store."""
import hashlib
import json
import subprocess
import sys
import time

import test_relay_http as relay_http
from http_board import ROOT
from test_relay_live import RelayBoard

VIA = relay_http.VIA
BY = 'supervisor:' + VIA
ABANDON = '/api/threads/cloud-request/abandon'
ABANDON_BODY = {'thread': 'T5', 'run': 'r1', 'reason': 'stuck native request; remote state unknown',
                'acknowledge_remote_unknown': True}
CLOUD_CASES = ('test_signed_relay_retires_a_stuck_cloud_request_in_its_own_name',
               'test_unsigned_forged_and_agent_callers_cannot_retire_a_cloud_request')


ENGINE_CASES = ('test_signed_relay_says_an_engine_is_back_in_its_own_name',
                'test_unsigned_forged_and_agent_callers_cannot_say_an_engine_is_back')


class RelayPageActions(RelayBoard):
    sign = relay_http.RelayHTTP.sign
    relayed = relay_http.RelayHTTP.relayed

    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        if self._testMethodName == 'test_closed_queue_does_not_count_as_work':
            seed['threads']['T5'].update(status='done', cloud=True, engine='codex')
            seed['messages'].append({'id': 'old', 'thread': 'T5', 'state': 'queued',
                                     'principal': 'board', 'text': 'old follow-up'})
        if self._testMethodName in ENGINE_CASES:      # Codex marked out by a usage limit until days from now
            seed['accounts'] = {'codex': {'kind': 'limit', 'until': '2099-01-01T00:00:00Z', 'at': '2026-12-18T02:44:00Z'}}
        if self._testMethodName == 'test_signed_relay_clears_an_orphaned_thread_exclusion':
            seed['threads']['T5']['failovers'] = [{'from': 'cloud:codex', 'to': 'claude',
                                                   'at': '2026-12-18T02:44:00Z', 'until': '2099-01-01T00:00:00Z'}]
        if self._testMethodName in CLOUD_CASES:
            self.native_cloud_request(seed['threads']['T5'], seed['messages'])

    def native_cloud_request(self, thread, messages):
        """A native Codex cloud request whose local watcher is gone: the guard row is made by the real claim()."""
        guard = self.data / 'cloud-requests' / hashlib.sha256(b'T5').hexdigest()
        cfg = {'thread': 'T5', 'message': 'native-request', 'run': 'r1', 'session': 'remote', 'model': 'saved-model',
               'environment': 'saved-env', 'request_guard': str(guard)}
        child = subprocess.run([sys.executable, '-I', '-c', 'import json,sys; sys.path.insert(0, sys.argv[2]); '
                                'from board import cloudturns; cloudturns.claim(json.loads(sys.argv[1]))',
                                json.dumps(cfg), str(ROOT)], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(child.returncode, 0, child.stderr)
        watcher = self.evaluate('from board.db import SqliteBoardStore; from pathlib import Path; import hashlib; '
                                'row=SqliteBoardStore(Path(sys.argv[2])).get_active_cloud_guard(hashlib.sha256(b"T5").hexdigest()); '
                                'print(json.dumps(json.loads(row["payload_json"])["watcher_pid"]))', self.data / 'board.db')
        launch = self.data / 'runs' / 'T5-r1'
        launch.mkdir(parents=True)
        (launch / 'run.json').write_text(json.dumps({**cfg, 'codex': 'unused', 'standalone': False, 'cwd': str(self.data),
                                                     'text': 'work', 'stop_file': str(launch / 'stop')}), encoding='utf-8')
        log = self.data / 'logs' / 'T5-r1.jsonl'
        log.parent.mkdir(exist_ok=True)
        log.write_text('', encoding='utf-8')
        thread.update(cloud=True, engine='codex', cloudProvider='codex', cloudSid='remote', cloudPick='saved-model',
                      cloudModel='saved-model', cloudEnv='saved-env', cloudSessionEnv='saved-env', runId='r1',
                      pid=watcher, log=str(log))
        messages.append({'id': 'native-request', 'thread': 'T5', 'state': 'failed', 'text': 'work',
                         'answer': 'native stream disconnected', 'at': '2026-12-19T10:00:00'})

    def forged(self):
        return f'v1.{VIA}.{int(time.time())}.aabbccdd11223344.' + '0' * 64

    def refused_everywhere(self, path, body):
        """Unsigned, a wrong signature and a signed agent run are all refused, and nothing changes."""
        agent = self.caller('T6')                   # registering marks T6 running: compare after it
        before = self.snapshot()
        self.post_as(self.caller(), path, body, expected=403)
        self.relayed(path, body, header=self.forged(), expected=403)
        result = self.relayed(path, body, agent=agent, expected=403)
        self.assertIn('agent run the board started', result['error'])
        self.assertEqual(self.snapshot(), before)
        self.assertFalse([e for e in self.decisions() if e['decision'] == 'relayed'])
        self.assertTrue([e for e in self.decisions() if e['decision'] == 'relay-refused'])

    def by_user(self, tid):
        return [e for e in self.decisions() if e.get('thread') == tid and 'user' in (e.get('source'), e.get('by'))]

    def test_signed_relay_closes_a_thread_in_its_own_name(self):
        self.relayed('/api/status', {'thread': 'T5', 'status': 'done', 'by': 'you'})
        saved = self.snapshot()
        self.assertEqual(saved['threads']['T5']['status'], 'done')
        [entry] = [e for e in self.decisions() if e['decision'] == 'status-done']
        self.assertEqual((entry['thread'], entry['by'], entry['source'], entry['via']), ('T5', BY, BY, VIA))
        self.assertFalse(self.by_user('T5'))
        self.assertNotIn('answeredElsewhere', saved['threads']['ORCH'])      # not "the user answered it"

    def test_signed_relay_reopens_one_closed_card_in_its_own_name(self):
        self.relayed('/api/status', {'thread': 'T5', 'status': 'done'})
        before = self.snapshot()
        body = {'thread': 'T5', 'status': 'need', 'by': 'you', 'request_id': 'reopen-once'}
        self.relayed('/api/status', body)
        self.relayed('/api/status', body)
        saved = self.snapshot()
        card = saved['threads']['T5']
        self.assertEqual((card['status'], card['run'], card['complete']), ('need', 'idle', False))
        self.assertTrue(card['reopenedAt'])
        self.assertNotEqual(card['episodeId'], before['threads']['T5'].get('episodeId', 'T5'))
        self.assertEqual(saved['messages'], before['messages'])
        self.assertEqual(saved['threads']['ORCH'], before['threads']['ORCH'])
        self.assertFalse(self.calls.exists())
        [entry] = [e for e in self.decisions() if e['decision'] == 'status-reopen']
        self.assertEqual((entry['thread'], entry['by'], entry['source'], entry['via']), ('T5', BY, BY, VIA))
        self.assertFalse(self.by_user('T5'))
        self.relayed('/api/status', {'thread': 'T5', 'status': 'need'}, expected=409)
        self.assertEqual(self.snapshot(), saved)

    def test_reopen_cli_preserves_the_users_hold(self):
        self.relayed('/api/status', {'thread': 'T6', 'status': 'done'})
        held = self.snapshot()['threads']['T6']['hold']
        code, result = self.call('--via', 'codex', 'reopen', 'T6')
        self.assertEqual(code, 0, result)
        card = self.snapshot()['threads']['T6']
        self.assertEqual((card['status'], card['hold']), ('need', held))
        self.relayed('/api/continue', {'thread': 'T6'}, expected=409)
        self.assertFalse(self.calls.exists())

    def test_signed_relay_cannot_reset_open_cards_or_set_other_statuses(self):
        before = self.snapshot()
        for tid in ('T5', 'ORCH'):
            self.relayed('/api/status', {'thread': tid, 'status': 'need'}, expected=409)
        for status in ('working', 'paused', None, ['need']):
            self.relayed('/api/status', {'thread': 'T5', 'status': status}, expected=403)
        self.assertEqual(self.snapshot(), before)

    def test_unsigned_forged_and_agent_callers_cannot_reopen_a_thread(self):
        self.request('/api/status', {'thread': 'T5', 'status': 'done', 'by': 'you'})
        self.refused_everywhere('/api/status', {'thread': 'T5', 'status': 'need'})

    def test_closed_queue_does_not_count_as_work(self):
        full = json.loads(self.request('/api/state')[1])
        self.assertEqual(full['threads']['T5']['tab'], 'done')
        lazy = json.loads(self.request('/api/state?lazy=1')[1])
        self.assertEqual((lazy['tabCounts']['working'], lazy['tabCounts']['done']), (0, 1))
        self.assertNotIn('T5', lazy['threads'])
        self.assertEqual(self.snapshot()['messages'][0]['state'], 'queued')

    def test_unsigned_forged_and_agent_callers_cannot_close_a_thread(self):
        self.refused_everywhere('/api/status', {'thread': 'T5', 'status': 'done', 'by': 'you'})

    def test_signed_relay_continues_a_thread_in_its_own_name(self):
        self.addCleanup(self.request, '/api/stop', {'thread': 'T5'})
        self.relayed('/api/continue', {'thread': 'T5'})
        saved = self.snapshot()
        [msg] = [m for m in saved['messages'] if m['thread'] == 'T5']
        self.assertEqual((msg['text'], msg['principal'], msg['relay']), ('continue', BY, VIA))
        self.assertNotIn('from_agent', msg)
        [entry] = [e for e in self.decisions() if e['decision'] == 'continue']
        self.assertEqual((entry['thread'], entry['by'], entry['via']), ('T5', BY, VIA))
        self.assertFalse(self.by_user('T5'))

    def test_signed_relay_does_not_lift_the_users_hold_to_continue(self):
        before = self.snapshot()
        result = self.relayed('/api/continue', {'thread': 'T6'}, expected=409)
        self.assertIn('only the user', result['error'])
        self.assertEqual(self.snapshot()['threads']['T6'], before['threads']['T6'])

    def test_unsigned_forged_and_agent_callers_cannot_continue_a_thread(self):
        self.refused_everywhere('/api/continue', {'thread': 'T5'})

    def test_signed_relay_switches_a_threads_engine_in_its_own_name(self):
        self.relayed('/api/threads/engine', {'thread': 'T5', 'engine': 'claude', 'model': 'sonnet'})
        self.assertIn('sonnet', self.snapshot()['threads']['T5']['model'])
        [entry] = [e for e in self.decisions() if e['decision'] == 'engine']
        self.assertEqual((entry['thread'], entry['by'], entry['source']), ('T5', BY, BY))

    def test_unsigned_forged_and_a_work_threads_agent_cannot_switch_an_engine(self):
        self.refused_everywhere('/api/threads/engine', {'thread': 'T5', 'engine': 'claude', 'model': 'sonnet'})

    def test_signed_relay_retires_a_stuck_cloud_request_in_its_own_name(self):
        result = self.relayed(ABANDON, ABANDON_BODY)
        self.assertEqual((result['remote_status'], result['held'], result['submitted']), ('unknown', True, False))
        saved = self.snapshot()
        self.assertEqual((saved['threads']['T5']['hold']['by'], saved['threads']['T5']['hold']['stop']), (BY, True))
        [entry] = [e for e in self.decisions() if e['decision'] == 'cloud-request-abandoned']
        self.assertEqual((entry['thread'], entry['by'], entry['source']), ('T5', BY, BY))
        record = self.evaluate('from board.db import SqliteBoardStore; from pathlib import Path; import hashlib; '
                               's=SqliteBoardStore(Path(sys.argv[2])); th=hashlib.sha256(b"T5").hexdigest(); '
                               'row=s.get_cloud_run_record(th, hashlib.sha256(b"r1").hexdigest()); '
                               'print(json.dumps([s.has_active_cloud_guard(th), row["state"], json.loads(row["payload_json"])["by"]]))',
                               self.data / 'board.db')
        self.assertEqual(record, [False, 'abandoned', BY])
        self.assertFalse(self.by_user('T5'))

    def test_unsigned_forged_and_agent_callers_cannot_retire_a_cloud_request(self):
        self.refused_everywhere(ABANDON, ABANDON_BODY)
        self.assertTrue(self.evaluate('from board.db import SqliteBoardStore; from pathlib import Path; import hashlib; '
                                      'print(json.dumps(SqliteBoardStore(Path(sys.argv[2])).has_active_cloud_guard('
                                      'hashlib.sha256(b"T5").hexdigest())))', self.data / 'board.db'))

    def test_user_only_routes_stay_closed_to_a_signed_relay(self):
        before = self.snapshot()
        for path, body in (('/api/permission', {'id': 'p1', 'allow': True, 'always': True}),
                           ('/api/revoke', {'thread': 'T5'}),
                           ('/api/perm/answer', {'id': 'p1'}),
                           ('/api/policy', {'preset': 'hands-off'}),
                           ('/api/settings', {'agents': 'codex'}),
                           ('/api/accept-done', {'threads': {'T5': 'x'}}),
                           ('/api/stop-all', {}),
                           ('/api/resume-held', {}),
                           ('/api/threads/release', {'thread': 'T6'}),
                           ('/api/send', {'thread': 'T5', 'text': 'Allowed for this thread from now on: merge PR #1'})):
            with self.subTest(path=path):
                self.relayed(path, body, expected=403)
        self.assertEqual(self.snapshot(), before)

    def test_signed_relay_says_an_engine_is_back_in_its_own_name(self):
        result = self.relayed('/api/engines/back', {'engine': 'codex'})
        self.assertEqual((result['engine'], result['by']), ('codex', BY))
        self.assertNotIn('codex', self.snapshot().get('accounts') or {})
        [entry] = [e for e in self.decisions() if e['decision'] == 'engine-back']
        self.assertEqual((entry['engine'], entry['by']), ('codex', BY))
        self.relayed('/api/engines/back', {'engine': 'codex'}, expected=404)    # not marked out any more

    def test_signed_relay_clears_an_orphaned_thread_exclusion(self):
        self.assertNotIn('codex', self.snapshot().get('accounts') or {})
        result = self.relayed('/api/engines/back', {'engine': 'codex'})
        self.assertEqual(result['by'], BY)
        self.assertTrue(self.snapshot()['threads']['T5']['failovers'][0]['clearedAt'])
        self.relayed('/api/engines/back', {'engine': 'codex'}, expected=404)

    def test_unsigned_forged_and_agent_callers_cannot_say_an_engine_is_back(self):
        self.refused_everywhere('/api/engines/back', {'engine': 'codex'})

