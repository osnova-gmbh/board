"""A signed supervisor's relay answers for the user in its thread (the owner's call, 22 Dec): its yes approves held
steps of the kinds the user keeps for themselves there, its answer closes the thread's open question, and a newer
instruction from it or from the orchestrator drops the stale card that used to swallow every later message. Each is
recorded as the supervisor's ("supervisor:<via>"), never as the user's. Built from the real decision lines of
22 Dec (fixtures/held_cards_20261222.jsonl). Real server, real SQLite store, real signed relay requests.
"""
import json
import pathlib
from typing import Any

import test_held_step_approvals as held
from test_relay_live import RelayBoard

LINES = [json.loads(line) for line in
         (pathlib.Path(__file__).parent / 'fixtures' / 'held_cards_20261222.jsonl').read_text(encoding='utf-8').splitlines()]
STALE = next(d for d in LINES if d['case'] == 'stale-card')
RAISED = next(d for d in LINES if d['case'] == 're-raised')
QUESTION = next(d for d in LINES if d['case'] == 'question')['asked']
COMMAND = STALE['message']
VIA = held.VIA
SUPERVISOR = 'supervisor:' + VIA
# the owner's decision, word for word, as the supervisor relayed it
OWNERS_ANSWER = ("Yes, supervisors' relay approval should count as mine on the board. It should be attributed to the "
                 "supervisor still, but it should work.")
NEW_INSTRUCTION = 'Card fix, the remaining items: build (d) and (e), then open one PR into staging.'
KINDS = {
    'deletion': ('delete-data', 'Drop the old scratch database the earlier run left behind?'),
    'setup': ('machine-setup', 'Add the scheduled task that restarts the board at night?'),
    'production': ('production', 'Restart the invoice processor?'),
    'main': ('push-default', 'Push the fix straight to main?'),
}


def card(command: str, classes: list[str]) -> dict[str, Any]:
    return {'command': command, 'rule': STALE['held']['rule'] if not classes else classes[0], 'classes': classes,
            'took': '25 minutes', 'at': STALE['at'], 'userAlone': []}


class SupervisorRelayAnswers(RelayBoard):
    """Seeds T5 as T02 stood at 19:04 on 22 Dec, or with the case's own question."""
    sign = held.HeldStepApprovals.sign
    relayed = held.HeldStepApprovals.relayed
    orch_says = held.HeldStepApprovals.orch_says

    def prepare_environment(self, env: dict[str, str]) -> None:
        super().prepare_environment(env)
        path = self.data / 'case-policy.json'
        path.write_text(json.dumps({'preset': 'balanced'}), encoding='utf-8')
        env['BOARD_POLICY'] = str(path)

    def prepare_seed(self, seed: dict[str, Any]) -> None:
        super().prepare_seed(seed)
        seed['threads']['ORCH'].pop('hold', None)
        t = seed['threads']['T5']
        name = self._testMethodName
        for k in ('askedClasses', 'askedStep', 'heldAsk', 'pendingAsk'):
            t.pop(k, None)
        kind = next((v for k, v in KINDS.items() if f'_{k}_' in name + '_'), None)
        if kind:
            cls, needs = kind
            t.update(status='need', needs=needs, askedClasses=[cls], options=[
                {'label': 'yes, go ahead', 'text': f'Yes, go ahead (12:00): {needs}', 'rec': True}])
        elif '_question_' in name + '_':
            t.update(status='need', needs=QUESTION, options=[
                {'label': 'count it as mine', 'text': OWNERS_ANSWER, 'rec': True}])
        else:
            cards = [card(COMMAND, [])] + ([card('gh pr merge 12 --merge', ['merge-pr'])] if '_merge_' in name else [])
            step = '; then '.join(f"run `{c['command']}`" for c in cards)
            t.update(status='need', needs=RAISED['ask_user'] if len(cards) == 1 else step, options=[
                {'label': 'yes, go ahead', 'text': f'Yes, go ahead (19:04): {step}', 'rec': True}],
                askedStep={'step': step, 'prose': False, 'classes': [], 'cards': cards})

    def route(self, thread: dict[str, Any], command: str, run: str = 'r2') -> list[Any]:
        """The board's own permission route for the agent's command, with the go-aheads the saved thread holds."""
        return self.evaluate(
            'from board import permissions, store; t=json.loads(sys.argv[2]); t["runId"]=sys.argv[4]; '
            'store.state.update(threads={"T5": t}, messages=[], permissions=[]); '
            'w,m=permissions._route(t, {"thread":"T5","run":sys.argv[4],"tool":"Bash","cwd":t.get("cwd",""),'
            '"input":{"command":sys.argv[3]}}); print(json.dumps([w, m.get("by"), m.get("approvedBy")]))',
            json.dumps(thread), command, run)

    def thread_messages(self) -> list[dict[str, Any]]:
        return [m for m in self.snapshot()['messages'] if m['thread'] == 'T5']

    # (1) a held card without kinds: a supervisor's yes approves that exact command
    def test_supervisors_yes_on_a_card_without_kinds_approves_that_exact_command(self) -> None:
        self.caller('T5')
        self.relayed('/api/send', {'thread': 'T5', 'text': 'Yes, go ahead.'})
        t = self.snapshot()['threads']['T5']
        approval = t['goAheads']['approved']['flagged-step']
        self.assertEqual((approval['by'], approval['commands']), (SUPERVISOR, [COMMAND]))
        self.assertNotIn('user', t['goAheads'], "never booked as the user's yes")
        self.assertEqual((t['status'], t['needs'], t['options']), ('working', '', []))
        self.assertNotIn('askedStep', t)
        [msg] = self.thread_messages()
        self.assertEqual((msg['principal'], msg['heldApproved']), (SUPERVISOR, {'by': SUPERVISOR, 'classes': ['flagged-step']}))
        [entry] = [e for e in self.decisions() if e['decision'] == 'held-approved']
        self.assertEqual((entry['source'], entry['by']), (SUPERVISOR, SUPERVISOR))
        self.assertEqual(self.route(t, COMMAND), ['allow', 'approval', SUPERVISOR])
        self.assertNotEqual(self.route(t, COMMAND + ' && rm -rf build')[0], 'allow', 'only that exact command')

    def test_orchestrators_quoting_yes_on_a_card_without_kinds_approves_it_too(self) -> None:
        self.caller('T5')
        step = f'run `{COMMAND}`'
        self.orch_says(f'Yes, go ahead (19:04): {step}')
        t = self.snapshot()['threads']['T5']
        self.assertEqual(t['goAheads']['approved']['flagged-step']['by'], 'ORCH')
        self.assertEqual(self.route(t, COMMAND), ['allow', 'approval', 'ORCH'])

    # (2) a newer instruction reaches the agent, and the stale card goes
    def test_a_relayed_instruction_reaches_the_agent_and_drops_the_stale_card(self) -> None:
        self.caller('T5')
        self.relayed('/api/send', {'thread': 'T5', 'text': NEW_INSTRUCTION})
        saved = self.snapshot()
        t = saved['threads']['T5']
        [msg] = self.thread_messages()
        self.assertEqual((msg['text'], msg['state'], msg['principal']), (NEW_INSTRUCTION, 'queued', SUPERVISOR))
        self.assertEqual((t['status'], t['needs'], t['options']), ('working', '', []))
        for gone in ('askedStep', 'askedClasses', 'heldAsk', 'pendingAsk'):
            self.assertNotIn(gone, t, 'the stale card is not raised again at the next decision')
        self.assertNotIn('approved', t.get('goAheads', {}), 'an instruction is no yes to the old step')
        [entry] = [e for e in self.decisions() if e['decision'] == 'held-superseded']
        self.assertEqual((entry['source'], entry['commands'], entry['message']), (SUPERVISOR, [COMMAND], msg['id']))

    def test_the_orchestrators_instruction_drops_the_stale_card_too(self) -> None:
        self.caller('T5')
        self.orch_says(NEW_INSTRUCTION)
        t = self.snapshot()['threads']['T5']
        self.assertEqual(t['status'], 'working')
        self.assertNotIn('askedStep', t)
        self.assertNotIn('pendingAsk', t)
        self.assertNotIn('heldAsk', t)
        [entry] = [e for e in self.decisions() if e['decision'] == 'held-superseded']
        self.assertEqual(entry['source'], 'ORCH')

    def test_three_relayed_instructions_raise_no_old_card(self) -> None:
        self.caller('T5')
        for n in range(3):                              # 19:02, 19:14 and 19:41 on 22 Dec
            self.relayed('/api/send', {'thread': 'T5', 'text': f'{NEW_INSTRUCTION} ({n})'})
            t = self.snapshot()['threads']['T5']
            self.assertNotIn('pendingAsk', t)
            self.assertNotIn('heldAsk', t)
            self.assertNotEqual(t['needs'], RAISED['ask_user'])
        self.assertEqual(len(self.thread_messages()), 3, 'every instruction reaches the thread')

    def test_a_merge_card_stays_the_users_after_a_newer_instruction(self) -> None:
        self.caller('T5')
        self.relayed('/api/send', {'thread': 'T5', 'text': NEW_INSTRUCTION})
        t = self.snapshot()['threads']['T5']
        self.assertEqual([c['command'] for c in t['pendingAsk']['cards']], ['gh pr merge 12 --merge'])
        [entry] = [e for e in self.decisions() if e['decision'] == 'held-superseded']
        self.assertEqual(entry['commands'], [COMMAND])

    # (e) a relayed answer closes the question it answers, attributed to the supervisor
    def test_a_relayed_answer_closes_the_threads_question(self) -> None:
        self.caller('T5')
        self.relayed('/api/send', {'thread': 'T5', 'text': OWNERS_ANSWER})
        t = self.snapshot()['threads']['T5']
        self.assertEqual((t['status'], t['needs'], t['options']), ('working', '', []))
        [msg] = self.thread_messages()
        self.assertEqual(msg['answered'], {'by': SUPERVISOR, 'question': QUESTION})
        self.assertEqual(msg['principal'], SUPERVISOR, "shown as the supervisor's, never as the user's")
        [entry] = [e for e in self.decisions() if e['decision'] == 'question-answered']
        self.assertEqual((entry['source'], entry['by'], entry['question']), (SUPERVISOR, SUPERVISOR, QUESTION))
        prompt = self.evaluate(
            'from board import decisions, fence; m=json.loads(sys.argv[2]); '
            'print(json.dumps("\\n".join(decisions.relayed_lines("T5", m, fence.new_marker()))))',
            json.dumps(self.snapshot()['messages']))
        self.assertIn(OWNERS_ANSWER[:60], prompt)
        self.assertIn('never ask it again', prompt)

    def test_the_orchestrators_note_does_not_close_the_users_question(self) -> None:
        self.caller('T5')
        self.orch_says(OWNERS_ANSWER)
        t = self.snapshot()['threads']['T5']
        self.assertEqual((t['status'], t['needs']), ('need', QUESTION))
        self.assertFalse([e for e in self.decisions() if e['decision'] == 'question-answered'])

    # (d) the owner's reserved kinds: the supervisor's yes counts, in its own name; the owner's own few do not
    def assert_supervisor_approved(self, cls: str) -> None:
        t = self.snapshot()['threads']['T5']
        self.assertEqual(t['goAheads']['approved'][cls]['by'], SUPERVISOR)
        self.assertNotIn(cls, t['goAheads'].get('user', {}))
        shown = self.evaluate('from board import grants; t=json.loads(sys.argv[2]); print(json.dumps(grants.describe(t)))',
                              json.dumps(t))
        self.assertEqual([g['by'] for g in shown if g['class'] == cls], [SUPERVISOR], "on the card: the supervisor's")

    def test_supervisors_yes_approves_deletion_in_its_own_name(self) -> None:
        self.caller('T5')
        self.relayed('/api/send', {'thread': 'T5', 'text': 'Yes, drop it.'})
        self.assert_supervisor_approved('delete-data')

    def test_supervisors_yes_approves_setup_in_its_own_name(self) -> None:
        self.caller('T5')
        self.relayed('/api/send', {'thread': 'T5', 'text': 'Yes, go ahead.'})
        self.assert_supervisor_approved('machine-setup')

    def test_supervisors_yes_does_not_clear_production(self) -> None:
        self.caller('T5')
        result = self.relayed('/api/send', {'thread': 'T5', 'text': 'Yes, go ahead.'}, expected=403)
        self.assertEqual(result['userOnly'], ['production'])
        t = self.snapshot()['threads']['T5']
        self.assertEqual((t['status'], t['askedClasses']), ('need', ['production']))

    def test_supervisors_yes_does_not_clear_a_push_to_main(self) -> None:
        self.caller('T5')
        result = self.relayed('/api/send', {'thread': 'T5', 'text': 'Yes, go ahead.'}, expected=403)
        self.assertEqual(result['userOnly'], ['push-default'])
        [entry] = [e for e in self.decisions() if e['decision'] == 'held-approval-refused']
        self.assertEqual(entry['source'], SUPERVISOR)

    def test_orchestrators_yes_still_does_not_clear_deletion(self) -> None:
        self.caller('T5')
        result = self.orch_says('Yes, go ahead.', expected=403)
        self.assertEqual(result['userOnly'], ['delete-data'])
