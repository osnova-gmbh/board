"""HTTP admission at actual SQLite inbox capacity, without substituted limits."""
import json
import socket
import subprocess

from test_relay_live import RelayBoard

# Filling or releasing the real 512-slot inbox is one fsynced SQLite commit per slot: ~15 s on an idle
# machine, so a loaded CI runner needs a budget well above the helper's 30 s default.
FILL_TIMEOUT_S = 240


class SendCapacity(RelayBoard):
    def setUp(self):
        super().setUp()
        # An actual registered process keeps the recipient busy, so accepted input
        # queues through the normal send path without executing a paid provider.
        self.worker = self.caller('T5')

    def fill(self, *, global_capacity=False):
        return self.evaluate('''
from board import actor, store, web
repository = store.board_store()
principal = actor.resolve(browser=True, peer='').id
count = web.GLOBAL_LIMIT if sys.argv[2] == 'global' else web.SENDER_LIMIT - 1
seqs = []
for i in range(count):
    sender = 'capacity:' + str(i // (web.SENDER_LIMIT - 1)) if sys.argv[2] == 'global' else principal
    seqs.append(repository.reserve('T5', sender, 'send', 'held-' + str(i),
                                   {'thread': 'T5', 'text': 'reserved ' + str(i)},
                                   web.SENDER_LIMIT, web.GLOBAL_LIMIT))
assert all(isinstance(seq, int) for seq in seqs)
print(json.dumps(seqs))
''', 'global' if global_capacity else 'sender', timeout=FILL_TIMEOUT_S)

    def release(self, seqs):
        self.assertEqual(self.evaluate('''
from board import store
repository = store.board_store()
for seq in json.loads(sys.argv[2]):
    repository.finish(seq, None)
print(json.dumps(True))
''', json.dumps(seqs), timeout=FILL_TIMEOUT_S), True)

    def send(self, text, key, *, expected=200):
        headers, raw = self.request('/api/send', {'thread': 'T5', 'text': text, 'by': 'you',
                                                 'via': 'typed', 'request_id': key}, expected=expected, bearer=True)
        return headers, json.loads(raw)

    def test_replay_precedes_actual_sender_capacity_and_conflicting_reuse_is_refused(self):
        _, receipt = self.send('accepted only once', 'stable')
        before = self.snapshot()
        seqs = self.fill()
        try:
            self.assertEqual(self.send('accepted only once', 'stable')[1], receipt)
            self.assertEqual(self.send('changed', 'stable', expected=409)[1],
                             {'error': 'idempotency_conflict'})
            headers, result = self.send('new', 'new', expected=429)
            self.assertEqual(result, {'error': 'backend_overloaded'})
            self.assertEqual(headers['Retry-After'], '1')
            self.assertEqual(self.snapshot(), before)
        finally:
            self.release(seqs)
        # Removing the actual reservations restores admission without restarting
        # or changing production constants, and replay still resolves to one ID.
        _, next_receipt = self.send('new', 'new')
        self.assertNotEqual(next_receipt['id'], receipt['id'])
        self.assertEqual(self.send('new', 'new')[1], next_receipt)
        messages = self.snapshot()['messages']
        self.assertEqual([m['id'] for m in messages], [receipt['id'], next_receipt['id']])

    def test_actual_global_capacity_refuses_without_mutating_thread_or_messages(self):
        before = self.snapshot()
        seqs = self.fill(global_capacity=True)
        try:
            headers, result = self.send('not admitted', 'global', expected=503)
            self.assertEqual(result, {'error': 'capacity_unavailable'})
            self.assertEqual(headers['Retry-After'], '1')
            self.assertEqual(self.snapshot(), before)
        finally:
            self.release(seqs)
        _, receipt = self.send('not admitted', 'global')
        self.assertEqual([m['id'] for m in self.snapshot()['messages']], [receipt['id']])


    def test_real_sqlite_writer_contention_refuses_cleanly_and_recovers(self):
        before = self.snapshot()
        locker = self.process(r'''
import sqlite3,sys
con=sqlite3.connect(sys.argv[1])
try:
    con.execute('BEGIN IMMEDIATE')
    print('locked',flush=True)
    sys.stdin.readline()
finally:
    con.rollback()
    con.close()
''', str(self.data / 'board.db'))
        self.assertEqual(self.line(locker).strip(), 'locked')
        try:
            # WAL readers remain real and available while an actual other writer
            # owns the transaction; admission fails without inventing a receipt.
            self.request('/api/state')
            headers, result = self.send('after contention', 'contention', expected=503)
            self.assertEqual(result, {'error': 'capacity_unavailable'})
            self.assertEqual(headers['Retry-After'], '1')
            self.assertEqual(self.snapshot(), before)
        finally:
            locker.stdin.write('release\n')
            locker.stdin.flush()
            locker.wait(timeout=10)
        _, receipt = self.send('after contention', 'contention')
        self.assertEqual([m['id'] for m in self.snapshot()['messages']], [receipt['id']])

    def test_real_slow_replay_reader_does_not_block_other_state_changes(self):
        text = 'Large real replay payload. ' + 'x' * (10 * 1024 * 1024)
        _, first = self.send(text, 'slow-reader')
        body = json.dumps({'thread': 'T5', 'text': text, 'by': 'you', 'via': 'typed', 'request_id': 'slow-reader'}).encode()
        with socket.socket() as connection:
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            connection.settimeout(60)
            connection.connect(('127.0.0.1', self.port))
            head = (f'POST /api/send HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n'
                    f'Origin: {self.origin}\r\nAuthorization: Bearer {self.bearer}\r\n'
                    f'Content-Length: {len(body)}\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n')
            connection.sendall(head.encode() + body)
            self.assertTrue(connection.recv(1, socket.MSG_PEEK))
            try:
                self.request('/api/threads/rename', {'thread': 'T6', 'title': 'changed while replay waits'})
                self.assertEqual(self.snapshot()['threads']['T6']['title'], 'changed while replay waits')
            finally:
                # Closing the stalled client is real network fault injection; the
                # production app.Server suppresses only the expected hangup.
                connection.shutdown(socket.SHUT_RDWR)
        self.assertEqual(self.send(text, 'slow-reader')[1]['id'], first['id'])
        self.assertEqual([m['id'] for m in self.snapshot()['messages']], [first['id']])

    def test_offline_helper_budget_is_per_call_so_slow_inbox_fills_finish_but_hangs_still_fail(self):
        slow = 'import time; time.sleep(2); print(json.dumps("done"))'
        self.assertEqual(self.evaluate(slow, timeout=60), 'done')
        with self.assertRaises(subprocess.TimeoutExpired):
            self.evaluate(slow, timeout=0.5)

