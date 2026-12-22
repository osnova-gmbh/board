"""A Claude cloud thread's session that goes on after the board's own run of it ended: every stop and every done
reaches that session, on a real test board (production HTTP, a stand-in `claude` CLI that records each send), and
nothing goes to a session of another thread.

The case (22 Dec): a cloud thread's board run ended without a result while its session went on; a stop and marking
the thread done never reached the session, which worked on for about 30 minutes, pushed commits and opened a pull
request. Here T5 is that thread: idle, its last turn broke off, its session `session_01LOOSET5`. T6 is another cloud
thread whose last turn ended with its answer: nothing is ever sent to `session_01DONET6`."""
import http.client
import json
import time

from test_relay_live import RelayBoard

VIA = 'claude-desktop'
LOOSE, OTHER = 'session_01LOOSET5', 'session_01DONET6'
STOP_TEXT = 'BOARD STOP: this thread was stopped.'


def stamp(ago_s=0):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - ago_s))


class CloudSessionOutlivesRun(RelayBoard):
    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        for tid, sid in (('T5', LOOSE), ('T6', OTHER)):
            seed['threads'][tid].pop('hold', None)
            seed['threads'][tid].update(status='need', run='idle', cloud=True, cloudProvider='claude', engine='claude',
                                        cloudSid=sid, batch='B1')
        seed['messages'] += [
            {'id': 'm5', 'thread': 'T5', 'state': 'failed', 'text': 'build it', 'principal': 'board', 'at': stamp(1800),
             'answeredAt': stamp(1700), 'brokeOff': True,
             'answer': 'the run ended without an answer. press play to continue it.'},
            {'id': 'm6', 'thread': 'T6', 'state': 'answered', 'text': 'build it', 'principal': 'user', 'at': stamp(1800),
             'answeredAt': stamp(1700), 'answer': 'Done.\nDONE: built\nLEFT: nothing'},
        ]
        name = self._testMethodName
        if 'done_thread' in name:
            seed['threads']['T5']['status'] = 'done'
        if 'unresolved' in name:
            seed['messages'][-2].update(state='answered', brokeOff=False, answer='half way')
            seed['threads']['T5']['needs'] = ('Cloud request unresolved: the remote turn may still be running. '
                                              'Submission is blocked until a supported observer verifies a matching '
                                              'remote result.')

    def sign(self, path, body):
        return self.evaluate('from board import relay; print(json.dumps(relay.sign(relay.driver_key(sys.argv[2]), '
                             'sys.argv[2],"POST",sys.argv[3],sys.argv[4].encode())))', VIA, path, json.dumps(body))

    def relayed(self, path, body, expected=200):
        client = http.client.HTTPConnection('127.0.0.1', self.port, timeout=60)
        headers = {'Origin': self.origin, 'Content-Type': 'application/json', 'X-Board-Relay': self.sign(path, body)}
        try:
            client.request('POST', path, json.dumps(body), headers)
            response = client.getresponse()
            result = json.loads(response.read())
            self.assertEqual(response.status, expected, result)
            return result
        finally:
            client.close()

    def page(self, path, body):
        _, raw = self.request(path, body)
        return json.loads(raw)

    def sends(self, want, wait=30):
        """The stand-in CLI's sends into a cloud session, once there are `want` of them (or the time is up)."""
        deadline = time.monotonic() + wait
        while True:
            rows = ([json.loads(line) for line in self.calls.read_text(encoding='utf-8').splitlines()]
                    if self.calls.exists() else [])
            found = [r for r in rows if r['kind'] == 'cloud-send']
            if len(found) >= want or time.monotonic() > deadline:
                return found
            time.sleep(0.1)

    def assert_stopped_once(self, source):
        [sent] = self.sends(1)
        self.assertEqual(sent['session'], LOOSE)
        self.assertTrue(sent['text'].startswith(STOP_TEXT), sent['text'])
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            rows = [e for e in self.decisions() if e['decision'] == 'cloud-stop' and e['thread'] == 'T5']
            if rows:
                break
            time.sleep(0.1)
        self.assertTrue(rows and rows[-1]['sent'] and rows[-1]['session'] == LOOSE, rows)
        self.assertEqual(rows[-1]['source'], source)
        time.sleep(1.5)
        self.assertEqual(len(self.sends(0, wait=0)), 1)                 # once, and never to T6's session
        self.assertEqual([r for r in self.sends(0, wait=0) if r.get('session') == OTHER], [])
        self.assertEqual([r for r in self.sends(0, wait=0) if r['kind'] == 'run'], [])     # no turn is started
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            t = self.snapshot()['threads']['T5']
            if t.get('cloudStopped'):
                break
            time.sleep(0.2)
        self.assertEqual(t['cloudStopped']['session'], LOOSE)
        return t

    def test_a_page_stop_reaches_a_session_that_outlived_its_run(self):
        self.page('/api/stop', {'thread': 'T5'})
        self.assert_stopped_once('user')
        self.page('/api/stop', {'thread': 'T5'})               # it took the stop: a second one sends nothing
        time.sleep(1.5)
        self.assertEqual(len(self.sends(0, wait=0)), 1)

    def test_a_relayed_stop_reaches_a_session_that_outlived_its_run(self):
        self.relayed('/api/stop', {'thread': 'T5'})
        self.assert_stopped_once('supervisor:' + VIA)

    def test_a_relayed_stop_order_reaches_a_session_that_outlived_its_run(self):
        out = self.relayed('/api/send', {'thread': 'T5', 'text': 'stop now', 'stop_order': True, 'why': 'on order'})
        self.assertFalse(out['stopped'])                       # no run of the board was going
        t = self.assert_stopped_once('supervisor:' + VIA)
        self.assertTrue(t['hold']['stop'])

    def test_an_orchestrator_thread_control_stop_reaches_a_session_that_outlived_its_run(self):
        orch = self.caller('ORCH')
        out = self.post_as(orch, '/api/control', {'op': 'stop', 'threads': ['T5'], 'why': 'stop it'})
        self.assertTrue(out['ok'], out)
        self.assert_stopped_once('orchestrator')

    def test_a_group_stop_reaches_only_the_session_that_outlived_its_run(self):
        self.relayed('/api/threads/hold', {'batch': 'B1', 'why': 'stopped on order', 'stop': True})
        self.assert_stopped_once('supervisor:' + VIA)          # T6's last turn ended with its answer: nothing to it

    def test_marking_it_done_on_the_page_reaches_a_session_that_outlived_its_run(self):
        self.page('/api/status', {'thread': 'T5', 'status': 'done', 'by': 'you'})
        t = self.assert_stopped_once('user')
        self.assertEqual(t['status'], 'done')

    def test_a_relayed_done_reaches_a_session_that_outlived_its_run(self):
        self.relayed('/api/status', {'thread': 'T5', 'status': 'done'})
        t = self.assert_stopped_once('supervisor:' + VIA)
        self.assertEqual(t['status'], 'done')

    def test_a_stop_of_a_done_thread_still_reaches_its_session(self):
        self.page('/api/stop', {'thread': 'T5'})
        t = self.assert_stopped_once('user')
        self.assertEqual(t['status'], 'done')
        self.assertIsNone(t.get('hold'))                       # a done thread is not held

    def test_a_stop_reaches_a_session_whose_cloud_request_is_unresolved(self):
        self.page('/api/stop', {'thread': 'T5'})
        self.assert_stopped_once('user')

    def test_a_thread_whose_last_turn_ended_with_its_answer_gets_nothing(self):
        self.page('/api/stop', {'thread': 'T6'})
        self.page('/api/status', {'thread': 'T6', 'status': 'done', 'by': 'you'})
        time.sleep(2)
        self.assertEqual(self.sends(0, wait=0), [])


if __name__ == '__main__':
    import unittest
    unittest.main()
