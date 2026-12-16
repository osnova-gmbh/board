"""HTTP admission at actual SQLite inbox capacity, without substituted limits."""
import json

from test_relay_live import RelayBoard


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
''', 'global' if global_capacity else 'sender')

    def release(self, seqs):
        self.assertEqual(self.evaluate('''
from board import store
repository = store.board_store()
for seq in json.loads(sys.argv[2]):
    repository.finish(seq, None)
print(json.dumps(True))
''', json.dumps(seqs)), True)

    def send(self, text, key, *, expected=200):
        headers, raw = self.request('/api/send', {'thread': 'T5', 'text': text, 'by': 'you',
                                                 'request_id': key}, expected=expected)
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
