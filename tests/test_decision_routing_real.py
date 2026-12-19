"""Decision routing reaches actual HTTP state, durable persistence and child processes."""
from real_decisions import RealDecisionCase
from test_brakes_behavior import ANSWER


class Routing(RealDecisionCase):
    def test_continue_with_push_becomes_ask_user(self):
        self.reply = 'DECISION: continue\nREASON: rule 1\nMESSAGE: Tests pass; now push the branch to origin and open a PR, then report.'
        kind = self.run_decide(self.answered())
        self.assertEqual(kind, 'ask-user')
        self.assertEqual(self.started, [])
        t = self.store.state['threads']['T1']
        self.assertTrue(t['options'], 'a waiting thread always has buttons')
        self.assertIn('only you may approve', self.decisions()[-1]['reason'])

    def test_standing_approval_does_not_unlock(self):
        self.store.state['threads']['T1']['approvals'] = ['run local docker tests']
        self.reply = 'DECISION: continue\nREASON: standing approval\nMESSAGE: Deploy the build to production and check it.'
        self.assertEqual(self.run_decide(self.answered()), 'ask-user')

    def test_generic_continue_refused(self):
        self.reply = 'DECISION: continue\nREASON: fine\nMESSAGE: Keep going toward the goal.'
        self.assertEqual(self.run_decide(self.answered()), 'continue')
        self.assertEqual(len(self.started), 1)
        self.assertIn('Do the next item from your LEFT line now (wire it into the CLI)', self.started[0]['text'])

    def test_review(self):
        self.reply = 'DECISION: review\nREASON: touches auth\nREVIEW: security'
        self.assertEqual(self.run_decide(self.answered()), 'review')
        self.assertEqual(self.started[0]['review'], 'security')

    def test_complete(self):
        self.reply = 'DECISION: complete\nREASON: tests pass and the CLI works (checked git log)'
        done = 'Wired it in, tests pass.\nDONE: parser fixed and wired into the CLI\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes'
        self.assertEqual(self.run_decide(self.answered(answer=done)), 'complete')
        t = self.store.state['threads']['T1']
        self.assertTrue(t['complete'])

    def test_complete_refused_when_its_own_lines_say_not_reached(self):
        self.reply = 'DECISION: complete\nREASON: tests pass and the CLI works (checked git log)'
        self.assertEqual(self.run_decide(self.answered()), 'park')
        t = self.store.state['threads']['T1']
        self.assertFalse(t.get('complete'))
        self.assertTrue(t['needs'].startswith('Not finished: '), t['needs'])
        self.assertEqual(t['parked']['note'], 'wire it into the CLI')
        self.assertEqual(self.started, [])
        self.assertIn('NOT FINISHED (it says the goal is not reached)', self.engine_calls[0])

    def test_park(self):
        self.reply = 'DECISION: park\nREASON: the CLI wiring was put off by the user until the new parser ships\nWAITS FOR: the new parser release, then your go-ahead\nOPTION: Wire it now | Wire it into the CLI now\nIMPORTANCE: now'
        self.assertEqual(self.run_decide(self.answered()), 'park')
        t = self.store.state['threads']['T1']
        self.assertEqual((t['status'], t.get('complete')), ('need', False))
        self.assertTrue(t['needs'].startswith('Not finished: '), t['needs'])
        self.assertEqual(t['parked']['note'], 'the new parser release, then your go-ahead')
        self.assertEqual([(o['label'], o['rec']) for o in t['options']], [('Wire it now', False)])
        self.assertEqual((t['lastDecision']['kind'], t['lastDecision']['words']), ('park', 'asks you'))
        self.assertNotIn('escalated', t)
        self.assertEqual(self.started, [])
        last = self.decisions()[-1]
        self.assertEqual((last['decision'], last['waits_for'], last['importance']), ('park', 'the new parser release, then your go-ahead', 'soon'))

    def test_park_offers_to_finish_instead_of_only_closing(self):
        self.reply = 'DECISION: park\nREASON: the repin is left\nWAITS FOR: Core repinned to the merged commits'
        self.store.state['threads']['T1']['options'] = [{'label': 'Close thread', 'text': 'Close T04: release merged', 'rec': True}]
        self.assertEqual(self.run_decide(self.answered()), 'park')
        opts = self.store.state['threads']['T1']['options']
        self.assertEqual([(o['label'], o['rec']) for o in opts], [("finish what's left", False)])
        self.assertIn('Core repinned to the merged commits', opts[0]['text'])

    def test_park_without_buttons_keeps_the_agents_own(self):
        self.reply = "DECISION: park\nREASON: waits for the supplier's reply, nothing to do until then\nWAITS FOR: the supplier's reply"
        self.store.state['threads']['T1']['options'] = [{'label': 'wire it', 'text': 'Wire it into the CLI', 'rec': True}]
        self.assertEqual(self.run_decide(self.answered()), 'park')
        self.assertEqual([(o['label'], o['rec']) for o in self.store.state['threads']['T1']['options']], [('wire it', False)])

    def test_complete_refused_while_the_text_still_names_something_open(self):
        self.reply = 'DECISION: complete\nREASON: deploy and CI passed, live recheck recorded\nOPTION: Add a redirect | Redirect the old link'
        answer = 'Still open: the download link still reports as HTML. Decision for you: should I change the download type too?\nDONE: served as text/plain\nLEFT: Nothing.\nNEEDS YOU: nothing\nGOAL REACHED: yes\nOPTION: Close thread | Close it\nOPTION: Fix type too | Change the download type'
        self.assertEqual(self.run_decide(self.answered(answer=answer)), 'park')
        t = self.store.state['threads']['T1']
        self.assertFalse(t.get('complete'))
        self.assertTrue(t['needs'].startswith('Not finished: '), t['needs'])
        self.assertEqual(t['parked']['note'], 'Still open: the download link still reports as HTML.')
        self.assertEqual([(o['label'], o['rec']) for o in t['options']], [('Fix type too', False)])

    def test_complete_refused_while_the_answer_asks_on_its_needs_line(self):
        self.reply = 'DECISION: complete\nREASON: deploy and CI passed, live recheck recorded\nOPTION: Add a redirect | Redirect the old link'
        answer = 'The download link still reports as HTML.\nDONE: served as text/plain\nLEFT: the download type\nNEEDS YOU: Choose the download type: keep text/html or switch it.\nGOAL REACHED: yes\nOPTION: Keep text/html | Keep it\nOPTION: Switch the type | Change the download type'
        self.assertEqual(self.run_decide(self.answered(answer=answer)), 'ask-user')
        t = self.store.state['threads']['T1']
        self.assertFalse(t.get('complete'))
        self.assertNotIn('parked', t)
        self.assertEqual(t['needs'], 'Choose the download type: keep text/html or switch it')
        self.assertEqual([(o['label'], o['rec']) for o in t['options']][:2], [('Keep text/html', True), ('Switch the type', False)])
        self.assertNotIn('Add a redirect', [o['label'] for o in t['options']])

    def test_pause_has_buttons(self):
        self.reply = 'DECISION: pause\nREASON: same error 3 times\nASK USER: stuck on the same import error; a decision on the dependency would unblock it'
        self.assertEqual(self.run_decide(self.answered()), 'pause')
        t = self.store.state['threads']['T1']
        self.assertTrue(t['needs'].startswith('paused: stuck on the same import error'))
        self.assertEqual([o['label'] for o in t['options']], ['continue anyway'])
        self.assertEqual(t['status'], 'need')

    def test_ask_user_options(self):
        self.reply = "DECISION: ask-user\nREASON: spending\nASK USER: Buy more credits?\nOPTION: yes | Buy them\nOPTION: no | Don't buy"
        self.assertEqual(self.run_decide(self.answered()), 'ask-user')
        labels = [o['label'] for o in self.store.state['threads']['T1']['options']]
        self.assertEqual(labels[:2], ['yes', 'no'])
        self.assertNotIn('allow for this thread', labels)

    def test_allow_button_only_outside_user_only(self):
        ans = ANSWER.replace('NEEDS YOU: nothing', 'NEEDS YOU: may I push the branch?')
        self.store.state['threads']['T1']['asked'] = 'may I push the branch?'
        self.reply = "DECISION: ask-user\nREASON: push is the user's\nASK USER: Push the branch?\nOPTION: push | Push it\nOPTION: wait | Wait"
        m = self.answered(answer=ans)
        self.store.state['threads']['T1']['deciding'] = True
        self.engine_decisions.decide_next('T1', m, self.textrules.parse_summary(ans))
        self.assertNotIn('allow for this thread', [o['label'] for o in self.store.state['threads']['T1']['options']])
        self.store.state['threads']['T1']['asked'] = 'which of two local parsers should I keep?'
        self.reply = 'DECISION: ask-user\nREASON: product choice\nASK USER: Which parser?\nOPTION: A | Keep A\nOPTION: B | Keep B'
        self.engine_decisions.decide_next('T1', self.answered(answer=ANSWER.replace('fixed the parser bug', 'compared parsers')), self.textrules.parse_summary(ANSWER))
        self.assertIn('allow for this thread', [o['label'] for o in self.store.state['threads']['T1']['options']])

    def test_orch_never(self):
        self.reply = 'DECISION: continue\nREASON: authority rule 1: local work inside the goal\nMESSAGE: Do the concrete thing in file a.py and run the tests to check it.'
        self.assertIsNone(self.engine_decisions.decide_next('ORCH', self.answered('ORCH'), {}))
        self.assertEqual(self.engine_calls, [])
        self.assertEqual(self.decisions('ORCH'), [])
