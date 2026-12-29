"""Closed rows stay Done and consistent across a real Board restart; open work keeps its own tab."""
import http.client
import json
import time
from typing import ClassVar

from http_board import ROOT
from test_relay_live import RelayBoard
from test_server_restart_http import FullBoard

OLD = '2026-12-18T02:00:00Z'


class ClosedRows(FullBoard):
    def prepare_seed(self, seed):
        th, msgs = seed['threads'], seed['messages']
        for tid in ('D1', 'D2', 'D3', 'D4', 'U', 'H', 'Q', 'P'):
            th[tid] = {'id': tid, 'title': tid, 'driver': 'board', 'cwd': str(self.data), 'status': 'need',
                       'run': 'idle', 'updated': OLD}
        for tid in ('D1', 'D2', 'D3', 'D4'):
            th[tid]['status'] = 'done'
        th['T5'].pop('hold')
        th['T5']['status'] = 'done'
        th['D1']['slotWait'] = {'msg': 'old', 'since': OLD}
        th['D4']['slotWait'] = {'msg': 'old4', 'since': OLD}
        th['U']['status'] = 'done'
        th['H']['hold'] = {'by': 'user', 'why': 'owner holds the review', 'stop': True}
        msgs.append({'id': 'old', 'thread': 'D1', 'state': 'queued', 'principal': 'board', 'text': 'old automatic notice', 'at': OLD})
        msgs.extend({'id': mid, 'thread': 'D1', 'state': 'queued', 'principal': principal, 'text': text, 'at': OLD}
                    for mid, principal, text in [('ci', 'orchestrator', 'old CI watch'),
                                                 ('review', 'thread:R1', 'old review notice'),
                                                 ('cloud', 'board', 'old cloud event')])
        msgs.append({'id': 'old2', 'thread': 'D2', 'state': 'queued', 'principal': 'board', 'text': 'old wait wake', 'at': OLD})
        msgs.append({'id': 'held1', 'thread': 'D3', 'state': 'held', 'principal': 'board', 'text': 'held notice', 'at': OLD})
        msgs.append({'id': 'del1', 'thread': 'D3', 'state': 'deleted', 'principal': 'board', 'text': 'deleted notice', 'at': OLD})
        msgs.append({'id': 'old4', 'thread': 'D4', 'state': 'queued', 'principal': 'board', 'text': 'old watch notice', 'at': OLD})
        msgs.append({'id': 'order', 'thread': 'D4', 'state': 'queued', 'principal': 'supervisor:codex', 'text': 'relayed supervisor order', 'at': OLD})
        msgs.append({'id': 'own', 'thread': 'U', 'state': 'queued', 'principal': 'user', 'text': 'owner input', 'at': OLD})
        msgs.append({'id': 'rev', 'thread': 'H', 'state': 'queued', 'principal': 'board', 'text': 'held review', 'at': OLD})
        seed['permissions'].append({'id': 'perm1', 'thread': 'P', 'state': 'waiting', 'tool': 'Bash', 'step': 'ls', 'at': OLD})

    def tabs(self):
        _, raw = self.request('/api/state')
        data = json.loads(raw)
        return {tid: t['tab'] for tid, t in data['threads'].items() if tid != 'ORCH'}   # the orchestrator is not counted

    def counts(self):
        _, raw = self.request('/api/state?lazy=1')
        return json.loads(raw)['tabCounts']

    def tab_of(self, tid):
        return self.tabs()[tid]

    def settle(self):
        self.until(lambda: self.tabs(), lambda tabs: tabs['P'] == 'need')
        time.sleep(3)         # past the start-up sweep

    def check_closed_and_open_rows(self):
        # open threads move between tabs on their own while the orchestrator decides: compare counts and tabs
        # taken together, and wait for a moment when the two reads agree
        def both():
            return self.tabs(), self.counts()

        def agree(pair):
            tabs, counts = pair
            return all(counts[tab] == sum(1 for v in tabs.values() if v == tab) for tab in ('working', 'done', 'paused'))

        tabs, counts = self.until(both, agree)
        self.assertEqual((tabs['T5'], tabs['D2'], tabs['D1'], tabs['D3']), ('done',) * 4)
        self.assertEqual(tabs['H'], 'paused')
        self.assertGreaterEqual(counts['done'], 2)
        by_id = {m['id']: m for m in self.snapshot()['messages']}
        self.assertEqual((by_id['old']['state'], by_id['held1']['state'], by_id['del1']['state']), ('queued', 'held', 'deleted'))
        self.assertTrue(all(by_id[mid]['state'] == 'queued' for mid in ('ci', 'review', 'cloud')))
        self.assertEqual(by_id['rev']['state'], 'queued')            # the owner's hold keeps the review queued
        saved = self.snapshot()['threads']
        self.assertEqual(saved['H']['hold']['by'], 'user')
        self.assertTrue(all(saved[t]['status'] == 'done' for t in ('T5', 'D1', 'D2', 'D3')))
        self.assertNotIn('slotWait', saved['D1'])

    def test_genuine_owner_input_on_a_closed_row_still_starts_and_reopens_it(self):
        self.settle()
        self.until(self.snapshot, lambda snap: {m['id']: m for m in snap['messages']}['own']['state'] != 'queued')
        self.assertNotEqual(self.tab_of('U'), 'done')

    def test_a_relayed_supervisor_order_starts_in_a_closed_row_and_a_board_notice_starts_nothing(self):
        self.settle()
        self.until(self.snapshot, lambda snap: {m['id']: m for m in snap['messages']}['order']['state'] != 'queued')
        by_id = {m['id']: m for m in self.snapshot()['messages']}
        self.assertEqual(by_id['old']['state'], 'queued')            # the old notice in a closed row never started
        self.assertTrue(by_id['order'].get('startedAt'))
        self.assertEqual(by_id['old4']['state'], 'stopped')
        self.assertFalse(by_id['old4'].get('startedAt'))

    def test_closed_idle_rows_hold_and_permission_stay_put_across_restart(self):
        self.settle()
        self.check_closed_and_open_rows()

        def instance():
            conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
            try:
                conn.request('GET', '/api/health')
                with conn.getresponse() as response:
                    if response.status == 503:
                        return None
                    self.assertEqual(response.status, 200)
                    return json.load(response)['instance']
            finally:
                conn.close()

        # Health identifies the serving instance. A socket-table lookup can
        # still show the old process while Windows tears down its connections.
        before = self.until(instance, bool)
        self.request('/api/restart', {})
        self.until(instance, lambda current: bool(current) and current != before)
        self.until(lambda: self.tabs(), lambda tabs: tabs['D2'] == 'done')
        time.sleep(3)
        self.check_closed_and_open_rows()

    def test_a_new_user_request_reopens_only_its_own_closed_row_and_running_work_counts(self):
        self.settle()
        self.request('/api/send', {'thread': 'D2', 'text': 'Main work FAKE-SLOW 60', 'via': 'typed', 'request_id': 'r1'})
        self.addCleanup(self.request, '/api/stop', {'thread': 'D2'})
        tabs = self.until(self.tabs, lambda t: t['D2'] == 'working')
        self.assertEqual(tabs['T5'], 'done')
        # The live tab can change before the background writer commits the stop.
        by_id = self.until(lambda: {m['id']: m for m in self.snapshot()['messages']},
                           lambda messages: messages['old2']['state'] != 'queued')
        self.assertEqual(by_id['old2']['state'], 'stopped')
        self.assertFalse(by_id['old2'].get('startedAt'))
        self.until(lambda: (self.tabs(), self.counts()), lambda pair: pair[1]['working'] == sum(1 for v in pair[0].values() if v == 'working'))
        self.request('/api/stop', {'thread': 'D2'})
        # a stop asks the run softly and ends it by force after 20 s: on a loaded runner that, and the board seeing the
        # run end, took longer than the 40 s every other wait here has (45 s in the full Windows suite)
        tabs = self.until(self.tabs, lambda t: t['D2'] != 'working', timeout=150)
        self.assertEqual(tabs['T5'], 'done')
        self.until(lambda: (self.tabs(), self.counts()), lambda pair: pair[1]['working'] == sum(1 for v in pair[0].values() if v == 'working'))


class RelayReopenOnAClosedBoard(FullBoard):
    """A signed relay reopen on the whole Board: one card moves, the owner's hold stays, no work starts."""

    def prepare_seed(self, seed):
        th = seed['threads']
        th['T5'].pop('hold')
        # an ask only the owner can answer: a reopened card with no ask is settled by the decision engine, which sends
        # a verify turn a few seconds in (sooner or later by machine speed) and would make "starts nothing" a race
        th['T5'].update(status='done', updated=OLD, needs='Owner: approve the deploy to production by hand.')
        th['T6'] = dict(th['T5'], id='T6', title='T6', hold={'by': 'user', 'why': 'owner holds it', 'stop': True})
        th['T7'] = dict(th['T5'], id='T7', title='T7')
        seed['messages'] += [
            {'id': 'old6', 'thread': 'T6', 'state': 'queued', 'principal': 'board', 'text': 'old automatic notice', 'at': OLD},
            {'id': 'old7', 'thread': 'T7', 'state': 'queued', 'principal': 'board', 'text': 'old automatic notice', 'at': OLD}]

    extra_env: ClassVar[dict[str, str]] = {'BOARD_SWEEP_AFTER_S': '1'}      # the queue sweep looks after a second of quiet, not twenty

    def relay(self, tid, text=None):
        import subprocess
        import sys
        argv = [sys.executable, '-B', '-I', str(ROOT / 'scripts' / 'relay.py'), '--port', str(self.port),
                '--data', str(self.data), '--via', 'codex']
        argv.extend(['reopen', tid] if text is None else ['send', tid, text])
        result = subprocess.run(argv, env=self.env, capture_output=True, text=True, encoding='utf-8', timeout=45)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def provider_started(self):
        return (self.data / 'provider' / 'calls.jsonl').exists()

    def test_signed_supervisor_send_reopens_and_delivers_its_order_before_an_old_notice(self):
        order = 'Follow this instruction from the supervisor'
        self.relay('T7', order)

        def messages():
            return {m['text']: m for m in self.snapshot()['messages'] if m['thread'] == 'T7'}

        delivered = self.until(messages, lambda ms: ms.get(order, {}).get('state') == 'answered')
        self.assertEqual(delivered[order]['principal'], 'supervisor:codex')
        self.assertEqual(delivered['old automatic notice']['state'], 'stopped')
        self.assertFalse(delivered['old automatic notice'].get('startedAt'))

    def test_reopening_one_closed_card_leaves_its_neighbours_and_the_hold_alone_and_starts_nothing(self):
        before = self.snapshot()
        self.relay('T5')
        time.sleep(4)              # past the start-up sweep and the first sweep after the reopen
        saved = self.snapshot()
        self.assertEqual(saved['threads']['T5']['status'], 'need')
        for tid in ('T6', 'T7'):
            self.assertEqual(saved['threads'][tid]['status'], 'done')
        self.assertEqual(saved['threads']['T6']['hold'], before['threads']['T6']['hold'])
        by_id = {m['id']: m for m in saved['messages']}
        self.assertEqual((by_id['old6']['state'], by_id['old7']['state']), ('queued', 'queued'))
        self.assertFalse(self.provider_started())
        tabs = {tid: t['tab'] for tid, t in json.loads(self.request('/api/state')[1])['threads'].items()}
        self.assertEqual((tabs['T6'], tabs['T7']), ('done', 'done'))

    def test_reopening_a_held_closed_card_keeps_the_owners_hold_and_its_queue_waiting(self):
        self.relay('T6')
        time.sleep(4)
        saved = self.snapshot()
        self.assertEqual(saved['threads']['T6']['hold']['by'], 'user')
        self.assertEqual(saved['threads']['T6']['status'], 'need')
        self.assertEqual(saved['threads']['T7']['status'], 'done')
        by_id = {m['id']: m for m in saved['messages']}
        self.assertEqual((by_id['old6']['state'], by_id['old7']['state']), ('queued', 'queued'))
        tabs = {tid: t['tab'] for tid, t in json.loads(self.request('/api/state')[1])['threads'].items()}
        self.assertEqual((tabs['T6'], tabs['T7']), ('paused', 'done'))
        self.assertFalse(self.provider_started())


class FreshMessagesReopenClosedRows(FullBoard):
    """A message sent, clicked, retried or continued now starts a closed row; a notice queued before the close does not."""

    extra_env: ClassVar[dict[str, str]] = {'BOARD_SWEEP_AFTER_S': '1'}

    def prepare_seed(self, seed):
        th, msgs = seed['threads'], seed['messages']
        th['T5'].pop('hold')
        for tid in ('BTN', 'RTRY', 'CONT', 'STALE'):
            th[tid] = {'id': tid, 'title': tid, 'driver': 'board', 'cwd': str(self.data), 'status': 'done',
                       'run': 'idle', 'updated': OLD}
        th['STALE']['slotWait'] = {'msg': 'stale1', 'since': OLD}
        msgs.append({'id': 'failed1', 'thread': 'RTRY', 'state': 'failed', 'principal': 'user', 'text': 'retry this work', 'at': OLD})
        msgs.append({'id': 'stale1', 'thread': 'STALE', 'state': 'queued', 'principal': 'orchestrator', 'text': 'old CI watch', 'at': OLD})

    def messages(self, tid):
        return {m['id']: m for m in self.snapshot()['messages'] if m['thread'] == tid}

    def answered_texts(self, tid, *texts):
        def seen(by_id):
            states = {m['text']: m['state'] for m in by_id.values()}
            return all(states.get(text) == 'answered' for text in texts)
        return self.until(lambda: self.messages(tid), seen)

    def test_an_owner_button_click_on_a_closed_row_starts_and_reopens_it(self):
        self.request('/api/send', {'thread': 'BTN', 'text': 'Pick the next step', 'via': 'button'})
        got = self.answered_texts('BTN', 'Pick the next step')
        sent = next(m for m in got.values() if m['text'] == 'Pick the next step')
        self.assertEqual((sent['principal'], sent['reopens']), ('board', True))
        self.assertNotEqual(self.snapshot()['threads']['BTN']['status'], 'done')

    def test_a_retry_of_a_failed_message_on_a_closed_row_starts_without_new_consent(self):
        self.request('/api/retry', {'id': 'failed1'})
        got = self.answered_texts('RTRY', 'retry this work')
        again = next(m for m in got.values() if m.get('retryOf') == 'failed1')
        self.assertEqual((again['principal'], again['reopens']), ('board', True))

    def test_an_owner_continue_on_a_closed_row_starts_it(self):
        self.request('/api/continue', {'thread': 'CONT'})
        got = self.until(lambda: self.messages('CONT'), lambda by_id: any(m['state'] != 'queued' for m in by_id.values()))
        sent = next(iter(got.values()))
        self.assertEqual((sent['text'], sent['principal'], sent['reopens']), ('continue', 'board', True))
        self.assertTrue(sent.get('startedAt'))

    def test_an_old_automatic_notice_alone_starts_nothing_in_a_closed_row(self):
        # A sweep clears the obsolete slot reservation. Wait for that write before inspecting the queue.
        saved = self.until(self.snapshot, lambda snap: 'STALE' in snap.get('threads', {})
                           and 'slotWait' not in snap['threads']['STALE'])
        self.assertEqual(saved['threads']['STALE']['status'], 'done')
        self.assertEqual({m['id']: m['state'] for m in saved['messages'] if m['thread'] == 'STALE'}, {'stale1': 'queued'})


class AgentSendsToClosedRows(RelayBoard):
    """The orchestrator's or another thread's message sent now reopens a closed row; its older queued notice does not."""

    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        for tid in ('ORC', 'PEER'):
            seed['threads'][tid] = {'id': tid, 'title': tid, 'driver': 'board', 'cwd': str(self.data), 'status': 'done',
                                    'run': 'idle', 'engine': 'claude', 'updated': OLD}
        seed['messages'].append({'id': 'staleorc', 'thread': 'ORC', 'state': 'queued', 'principal': 'orchestrator',
                                 'text': 'old orchestrator notice', 'at': OLD})

    def messages(self, tid):
        return {m['id']: m for m in self.snapshot()['messages'] if m['thread'] == tid}

    def until(self, read, predicate):
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            value = read()
            if predicate(value):
                return value
            time.sleep(.2)
        self.fail(f'not reached: {read()!r}')

    def test_a_fresh_orchestrator_or_thread_message_reopens_while_an_old_notice_stays_queued(self):
        peer = self.caller('T5')
        orch = self.caller('ORCH')
        self.post_as(orch, '/api/send', {'thread': 'ORC', 'text': 'Fresh orchestrator order'})
        self.post_as(peer, '/api/send', {'thread': 'PEER', 'text': 'Findings of the review in T5: fix it'})
        got = self.until(lambda: self.messages('ORC'), lambda by_id: any(m['text'] == 'Fresh orchestrator order' and m['state'] == 'answered' for m in by_id.values()))
        self.assertEqual(got['staleorc']['state'], 'stopped')
        self.assertFalse(got['staleorc'].get('startedAt'))
        peer_msgs = self.until(lambda: self.messages('PEER'), lambda by_id: any(m['state'] == 'answered' for m in by_id.values()))
        self.assertTrue(all(m['reopens'] for m in peer_msgs.values()))

