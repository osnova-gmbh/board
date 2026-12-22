"""The orchestrator (ORCH) or a named supervisor (a sender that signs with the board's relay credential) may approve a
step the board held back, in its own name, through the real HTTP route the user's yes takes (/api/send). Its approval
is recorded as its own (who, when, which step), never as the user's. Kinds that stay the user's alone (merging into
main, credentials, production, money) are refused and stay asked. Real server, real SQLite store, real callers.
"""
import http.client
import json
from typing import Any

from test_relay_live import RelayBoard

VIA = 'claude-desktop'
FEATURE_PUSH = 'git push -u origin feat/held-step'
ASKED_FOR = {
    'push': ('push-feature', f"The orchestrator's next step needs your yes: {FEATURE_PUSH} Go ahead?"),
    'merge': ('merge-pr', "The orchestrator's next step needs your yes: gh pr merge 12 --merge into main Go ahead?"),
    'keys': ('change-credentials', "The orchestrator's next step needs your yes: rotate the deploy token Go ahead?"),
    'deletion': ('delete-data', 'Delete the customer database?'),
    'payment': ('spend-big', 'Pay the invoice?'),
    'readout': ('change-credentials', "The orchestrator's next step needs your yes: print the deploy token in clear Go ahead?"),
}


def case_of(name: str) -> str:
    return next((k for k in ASKED_FOR if f'_{k}_' in name + '_'), 'push')


class HeldStepApprovals(RelayBoard):
    def prepare_environment(self, env: dict[str, str]) -> None:
        super().prepare_environment(env)
        # pushing the thread's own branch is the user's under this policy: the step the board holds back here
        path = self.data / 'case-policy.json'
        path.write_text(json.dumps({'preset': 'balanced', 'classes': {'push-feature': 'user'}}), encoding='utf-8')
        env['BOARD_POLICY'] = str(path)

    def prepare_seed(self, seed: dict[str, Any]) -> None:
        super().prepare_seed(seed)
        cls, needs = ASKED_FOR[case_of(self._testMethodName)]
        seed['threads']['T5'].update(status='need', needs=needs, askedClasses=[cls], options=[
            {'label': 'yes, go ahead', 'text': f'Yes, go ahead (12:00): {needs}', 'rec': True},
            {'label': 'not now', 'text': 'Not now (12:00): leave this step for later', 'rec': False}])
        seed['threads']['ORCH'].pop('hold', None)

    def sign(self, path: str, body: dict[str, Any]) -> str:
        return self.evaluate('from board import relay; print(json.dumps(relay.sign(relay.driver_key(sys.argv[2]), '
                             'sys.argv[2],"POST",sys.argv[3],sys.argv[4].encode())))', VIA, path, json.dumps(body))

    def relayed(self, path: str, body: dict[str, Any], *, expected: int = 200) -> dict[str, Any]:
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

    def orch_says(self, text: str, expected: int = 200) -> Any:
        return self.post_as(self.caller('ORCH'), '/api/send', {'thread': 'T5', 'text': text}, expected=expected)

    def verdict(self, thread: dict[str, Any], command: str) -> list[Any]:
        """The board's command check on the step, with the go-aheads the saved thread holds."""
        return self.evaluate('from board import grants, policy; t=json.loads(sys.argv[2]); '
                             'v=policy.command_verdict(sys.argv[3], sys.argv[4], grants.current(t, command=sys.argv[3]), set()); '
                             'print(json.dumps([v.action, list(v.classes)]))', json.dumps(thread), command, str(self.data))

    def assert_approved_by(self, by: str) -> dict[str, Any]:
        saved = self.snapshot()
        t = saved['threads']['T5']
        approval = t['goAheads']['approved']['push-feature']
        self.assertEqual(approval['by'], by)
        self.assertIn(FEATURE_PUSH, approval['step'])
        self.assertTrue(approval['at'])
        self.assertNotIn('push-feature', t['goAheads'].get('user', {}), "never recorded as the user's yes")
        self.assertNotIn('askedClasses', t)
        self.assertEqual((t['status'], t['needs'], t['options']), ('working', '', []))
        [msg] = [m for m in saved['messages'] if m['thread'] == 'T5']
        self.assertEqual(msg['heldApproved'], {'by': by, 'classes': ['push-feature']})
        self.assertNotEqual(msg['principal'], 'user')
        [entry] = [e for e in self.decisions() if e['decision'] == 'held-approved']
        self.assertEqual((entry['thread'], entry['by'], entry['class']), ('T5', by, 'push-feature'))
        self.assertIn(FEATURE_PUSH, entry['step'])
        # the board's own command check now lets the held push through, on the approver's yes
        self.assertEqual(self.verdict(t, FEATURE_PUSH), ['allow', ['push-feature']])
        self.assertEqual(self.verdict(t, FEATURE_PUSH + '-other')[0], 'user')
        return t

    def assert_still_the_users(self, result: dict[str, Any], cls: str, by: str) -> None:
        self.assertEqual(result['userOnly'], [cls])
        self.assertIn('only the user may approve', result['error'])
        saved = self.snapshot()
        t = saved['threads']['T5']
        self.assertEqual(t['askedClasses'], [cls], 'the question stays asked')
        self.assertEqual(t['status'], 'need')
        self.assertNotIn('approved', t.get('goAheads', {}))
        self.assertFalse([m for m in saved['messages'] if m['thread'] == 'T5'], 'nothing is sent to the thread')
        [entry] = [e for e in self.decisions() if e['decision'] == 'held-approval-refused']
        self.assertEqual((entry['by'], entry['classes']), (by, [cls]))
        self.assertFalse([e for e in self.decisions() if e['decision'] == 'held-approved'])

    def test_before_any_yes_the_held_push_needs_a_go_ahead(self) -> None:
        t = self.snapshot()['threads']['T5']
        self.assertEqual(self.verdict(t, FEATURE_PUSH), ['user', ['push-feature']])

    def test_orchestrators_yes_clears_a_held_push_and_is_logged_as_orch(self) -> None:
        self.caller('T5')        # a busy recipient: the yes queues and starts no fake run
        self.orch_says(f'Yes, go ahead (12:00): {FEATURE_PUSH}')
        self.assert_approved_by('ORCH')

    def test_orchestrators_plain_yes_also_counts(self) -> None:
        self.caller('T5')
        self.orch_says('Yes, go ahead.')
        self.assert_approved_by('ORCH')

    def test_supervisors_yes_through_the_relay_clears_a_held_push(self) -> None:
        self.caller('T5')
        self.relayed('/api/send', {'thread': 'T5', 'text': f'Yes, go ahead (12:00): {FEATURE_PUSH}'})
        self.assert_approved_by('supervisor:' + VIA)

    def test_orchestrators_yes_quoting_another_step_approves_nothing(self) -> None:
        self.caller('T5')
        self.orch_says('Yes, go ahead (09:00): git push -u origin feat/some-other-branch')
        saved = self.snapshot()
        t = saved['threads']['T5']
        self.assertNotIn('approved', t.get('goAheads', {}))
        self.assertEqual(t['askedClasses'], ['push-feature'], 'the question stays asked')
        self.assertFalse([e for e in self.decisions() if e['decision'] == 'held-approved'])
        self.assertEqual(self.verdict(t, FEATURE_PUSH), ['user', ['push-feature']])

    def test_users_no_takes_an_approvers_yes_back(self) -> None:
        self.caller('T5')
        self.orch_says('Yes, go ahead.')
        self.assert_approved_by('ORCH')
        self.request('/api/send', {'thread': 'T5', 'text': 'No, do not push feat/held-step.', 'via': 'typed'}, bearer=True)
        saved = self.snapshot()
        self.assertEqual(saved['messages'][-1]['principal'], 'user')
        t = saved['threads']['T5']
        self.assertNotIn('push-feature', t.get('goAheads', {}).get('approved', {}))

    def test_orchestrators_no_or_put_off_approves_nothing(self) -> None:
        self.caller('T5')
        self.orch_says('Not now (12:00): leave this step for later')
        t = self.snapshot()['threads']['T5']
        self.assertEqual(t['askedClasses'], ['push-feature'])
        self.assertNotIn('approved', t.get('goAheads', {}))
        self.assertFalse([e for e in self.decisions() if e['decision'] == 'held-approved'])

    def test_another_threads_yes_approves_nothing(self) -> None:
        self.caller('T5')
        self.post_as(self.caller('T6'), '/api/send', {'thread': 'T5', 'text': 'Yes, go ahead.'})
        t = self.snapshot()['threads']['T5']
        self.assertEqual(t['askedClasses'], ['push-feature'])
        self.assertNotIn('approved', t.get('goAheads', {}))

    def test_orchestrators_yes_does_not_clear_a_merge_into_main(self) -> None:
        self.caller('T5')
        result = self.orch_says('Yes, go ahead (12:00): merge PR 12 into main.', expected=403)
        self.assert_still_the_users(result, 'merge-pr', 'ORCH')

    def test_orchestrators_yes_does_not_clear_a_keys_credentials_step(self) -> None:
        self.caller('T5')
        result = self.orch_says('Yes, go ahead.', expected=403)
        self.assert_still_the_users(result, 'change-credentials', 'ORCH')

    def test_supervisors_yes_does_not_clear_a_merge_into_main(self) -> None:
        self.caller('T5')
        result = self.relayed('/api/send', {'thread': 'T5', 'text': 'Yes, go ahead.'}, expected=403)
        self.assert_still_the_users(result, 'merge-pr', 'supervisor:' + VIA)

    def test_supervisors_yes_clears_a_keys_credentials_step_in_its_own_name(self) -> None:
        # the owner's call (22 Dec): a signed supervisor's relay counts as theirs for keys and sign-ins in its thread
        self.caller('T5')
        self.relayed('/api/send', {'thread': 'T5', 'text': 'Yes, go ahead.'})
        t = self.snapshot()['threads']['T5']
        self.assertEqual(t['goAheads']['approved']['change-credentials']['by'], 'supervisor:' + VIA)
        self.assertNotIn('change-credentials', t['goAheads'].get('user', {}))
        [entry] = [e for e in self.decisions() if e['decision'] == 'held-approved']
        self.assertEqual((entry['by'], entry['source']), ('supervisor:' + VIA, 'supervisor:' + VIA))

    def test_supervisors_yes_does_not_clear_a_readout_of_a_secret(self) -> None:
        self.caller('T5')
        result = self.relayed('/api/send', {'thread': 'T5', 'text': 'Yes, go ahead.'}, expected=403)
        self.assert_still_the_users(result, 'change-credentials', 'supervisor:' + VIA)

    def test_orchestrators_yes_does_not_clear_deletion(self) -> None:
        self.caller('T5')
        result = self.orch_says('Yes, go ahead.', expected=403)
        self.assert_still_the_users(result, 'delete-data', 'ORCH')

    def test_supervisors_yes_does_not_clear_payment(self) -> None:
        self.caller('T5')
        result = self.relayed('/api/send', {'thread': 'T5', 'text': 'Yes, go ahead.'}, expected=403)
        self.assert_still_the_users(result, 'spend-big', 'supervisor:' + VIA)
