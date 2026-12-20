"""A user's actual permission-card refusal survives retries and governs later requests."""
import hashlib
import secrets
from pathlib import Path
import tempfile

from test_permission_policy_http import MERGE, OPENAI, PROD, PermissionBoard


class RefusalBoard(PermissionBoard):
    def refuse(self, command=PROD, words='not before Monday'):
        rid = self.ask(command)
        self.settled(rid, 'waiting')
        self.request('/api/permission', {'id': rid, 'allow': False, 'message': words})
        self.settled(rid, 'denied')
        self.assertFalse(self.answer(rid)['allow'])
        return rid

    def user_says(self, text):
        self.request('/api/send', {'thread': 'T5', 'text': text, 'via': 'typed'}, bearer=True)


class Refusals(RefusalBoard):
    def test_actual_user_revocation_then_card_no_removes_the_prior_go_ahead(self):
        self.user_says('Deploy the new image to the invoice processor in production now.')
        allowed = self.ask(PROD)
        self.settled(allowed, 'allowed')
        self.assertTrue(self.answer(allowed)['allow'])
        self.user_says('No, do not deploy production now.')
        self.assertNotIn('production', self.snapshot()['threads']['T5'].get('goAheads', {}).get('user', {}))
        rid = self.refuse()
        self.assertFalse(self.answer(rid)['allow'])
        thread = self.snapshot()['threads']['T5']
        self.assertNotIn('production', thread.get('goAheads', {}).get('user', {}))
        self.assertEqual(thread['refused'][-1]['classes'], ['production'])

    def test_denial_is_durable_and_repeat_or_equivalent_step_is_not_asked_again(self):
        rid = self.refuse()
        denied = self.snapshot()['threads']['T5']['refused'][-1]
        self.assertEqual((denied['classes'], denied['step'], denied['run'], denied['words']),
                         (['production'], PROD, 'r1', 'not before Monday'))
        before_calls = len(self.model_calls())
        for command in (PROD, "ssh deploy@prod-box 'docker compose pull && docker compose up -d'"):
            again = self.ask(command)
            card = self.settled(again, 'denied')
            self.assertTrue(card['auto'])
            self.assertEqual(card['by'], 'your no')
            reply = self.answer(again)
            self.assertTrue(reply['answered'])
            self.assertFalse(reply['allow'])
            self.assertIn('the user said no to this step on a card', reply['message'])
            self.assertIn('not before Monday', reply['message'])
            self.assertIn('no tool is blocked, only this step is refused', reply['message'])
            self.assertIn("don't ask for it again", reply['message'].lower())
        self.assertEqual(len(self.model_calls()), before_calls)
        self.assertFalse(any(card['state'] == 'waiting' for card in self.snapshot()['permissions']))
        self.assertEqual(self.card(rid)['state'], 'denied')

    def test_other_kinds_of_work_remain_available_and_real_step_prompt_carries_the_no(self):
        self.refuse()
        before_calls = len(self.model_calls())
        merge = self.ask(MERGE)
        self.settled(merge, 'allowed')
        self.assertTrue(self.answer(merge)['allow'])
        calls = self.model_calls()[before_calls:]
        self.assertEqual(len(calls), 1)
        self.assertIn("THE USER'S NO", calls[0]['text'])
        self.assertIn(PROD, calls[0]['text'])
        self.assertIn('not before Monday', calls[0]['text'])
        ordinary = self.ask(OPENAI)
        self.settled(ordinary, 'allowed')
        self.assertTrue(self.answer(ordinary)['allow'])
        self.assertNotIn('production', self.snapshot()['threads']['T5'].get('goAheads', {}).get('user', {}))

    def test_a_real_new_user_turn_ends_the_old_no_without_reopening_its_proof(self):
        old = self.refuse()
        self.user_says('First update the README, please.')
        self.assertNotIn('refused', self.snapshot()['threads']['T5'])
        new = self.ask(PROD)
        self.settled(new, 'waiting')
        self.assertNotEqual(old, new)
        self.assertEqual(self.card(old)['state'], 'denied')
        self.assertFalse(self.answer(old)['allow'])
        self.assertFalse(self.answer(new)['answered'])

    def test_no_in_user_words_keeps_refusal_and_explicit_yes_opens_only_the_current_run(self):
        self.refuse()
        self.user_says("No, don't deploy it.")
        repeat = self.ask(PROD)
        self.settled(repeat, 'denied')
        self.assertFalse(self.answer(repeat)['allow'])
        self.user_says('Deploy the new image to the invoice processor in production now.')
        approved = self.ask(PROD)
        self.settled(approved, 'allowed')
        self.assertTrue(self.answer(approved)['allow'])
        self.assertNotIn('refused', self.snapshot()['threads']['T5'])
        old_agent = self.agent
        self.agent = self.caller('T5', run='r2')
        self.run_id = 'r2'
        self.post_as(old_agent, '/api/perm/ask', self.requests[approved], expected=403, descendant=True)
        current = self.ask(PROD)
        self.settled(current, 'waiting')
        self.assertFalse(self.answer(current)['answered'])

    def test_later_run_cannot_bypass_no_and_new_user_turn_can_reopen_a_card(self):
        self.refuse()
        self.agent = self.caller('T5', run='r2')
        self.run_id = 'r2'
        repeated = self.ask(PROD)
        self.settled(repeated, 'denied')
        self.assertFalse(self.answer(repeated)['allow'])
        self.user_says('The new checks are ready; reconsider the next step.')
        current = self.ask(PROD)
        self.settled(current, 'waiting')
        self.request('/api/permission', {'id': current, 'allow': True})
        self.settled(current, 'allowed')
        self.assertTrue(self.answer(current)['allow'])
        self.assertNotIn('refused', self.snapshot()['threads']['T5'])



class FileRefusals(RefusalBoard):
    preset = 'strict'

    def setUp(self):
        super().setUp()
        self.outside = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='board-permission-files-')))

    def ask_file(self, path):
        rid = f'{len(self.requests) + 1:012x}'
        self.proofs[rid] = secrets.token_hex(16)
        self.requests[rid] = {'id': rid, 'thread': 'T5', 'run': self.run_id, 'tool': 'Write',
                              'input': {'file_path': str(path), 'content': 'private bytes'},
                              'proof_sha256': hashlib.sha256(self.proofs[rid].encode()).hexdigest()}
        self.post_as(self.agent, '/api/perm/ask', self.requests[rid], descendant=True)
        return rid

    def test_classless_file_refusal_is_scoped_to_that_file_not_the_whole_tool(self):
        path = self.outside / 'outside-repository.txt'
        original = self.ask_file(path)
        self.settled(original, 'waiting')
        self.request('/api/permission', {'id': original, 'allow': False})
        self.settled(original, 'denied')
        refusal = self.snapshot()['threads']['T5']['refused'][-1]
        self.assertEqual(refusal['classes'], [])
        same = self.ask_file(path)
        self.settled(same, 'denied')
        self.assertFalse(self.answer(same)['allow'])
        other = self.ask_file(self.outside / 'other-outside.txt')
        self.settled(other, 'waiting')
        self.assertFalse(self.answer(other)['answered'])
        self.assertFalse(path.exists())
        self.assertNotIn('private bytes', str(self.snapshot()))
