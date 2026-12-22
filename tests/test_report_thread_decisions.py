"""Read-only report threads through the real decision path: no endless continue once the report meets the task.

Replays a decision log from a live board: a read-only research thread delivered a checked report whose LEFT line held
only scope notes ("not applicable") and a "could not check" disclosure. The board's own check counted those lines as
open work, so "complete" was taken off the engine's choices and the engine was told to send the agent back over its
wording. Six engine continues followed in eleven minutes, each reason saying the report meets the task, until the
no-progress rule started a review. Another read-only research thread was ordered to "execute the live end-to-end
verification" of an operational change it could not make.

The decision path is the board's own (decide_next, apply_decision, the board's check, the store and the decision log
on disk). Only the engine is a stand-in, as in the other decision tests: it answers the prompt the board built.
"""
import importlib
import time

from test_brakes_behavior import StateCase


TASK = ("Research: write a checked report on how the board settles finished threads. Read the code, check every claim "
        "against it, and deliver the report.")
REASON = ('The report meets the task. The "not applicable" lines are scope notes, not open work; the agent should '
          'restate them as such and report once more.')
SCOPE_LEFT = ("not applicable: a live end-to-end run (read-only research, nothing was changed); "
              "could not check: the scheduler on the Windows host (no access from this session)")


def report(done="checked report delivered: 14 claims checked against the code, 14 matched", left=SCOPE_LEFT):
    return ("Report: docs/research/settle-paths.md. Read decisions.py, settle.py and textrules.py; checked 14 claims "
            "against the code: 14 matched.\n"
            f"DONE: {done}\nLEFT: {left}\nNEEDS YOU: nothing\nGOAL REACHED: yes")


class ReportThreadDecisions(StateCase):
    def setUp(self):
        super().setUp()
        self.decider = importlib.import_module('board.decider')
        self.assessments = importlib.import_module('board.assessments')
        self.prompts_seen = []
        self.decider.ENGINE = self.engine
        self.decider.ENGINE_FALLBACK = None
        self.config.SLEEP = lambda secs: None
        self.reply = None
        t = self.store.state['threads']['T1']
        # a read-only research thread, as made from the board; the helper dependency keeps continues queued
        # without launching a provider
        t.update(title='research: how finished threads are settled', goal='a checked report', research=True,
                 mode='plan', waitingWinVerify='isolated-helper')

    def tearDown(self):
        # a completed report starts its review, a real run of a reviewer thread: it is ended here and the board's
        # reading of it is waited for, so its log file is closed before the case's folder goes (Windows refuses to
        # delete an open file; 22 Dec: three of these tests failed only on Windows)
        with self.store.lock:
            procs = list(self.store.procs.values())
        for p in procs:
            if p.poll() is None:
                p.kill()
            p.wait(timeout=30)
        end = time.monotonic() + 30
        while time.monotonic() < end and any(t.get('run') == 'running' for t in self.store.state['threads'].values()):
            time.sleep(0.05)
        super().tearDown()

    def engine(self, prompt, cwd):
        """The engine as it decided on the live board: complete when the board offers it, else the continue it
        wrote six times (the board had said that wording-only leftovers are a continue)."""
        self.prompts_seen.append(prompt)
        if self.reply:
            return self.reply, {'secs': 0.1}
        if 'complete is available' in prompt:
            return 'DECISION: complete\nREASON: the checked report meets the task; LEFT holds only scope notes', {'secs': 0.1}
        return ('DECISION: continue\nREASON: ' + REASON + '\nMESSAGE: Restate the "not applicable" and "could not '
                'check" lines in LEFT as scope notes, not open work, and report once more.'), {'secs': 0.1}

    def decide(self, msg):
        self.store.state['threads']['T1']['deciding'] = True
        return self.engine_decisions.decide_next('T1', msg, self.textrules.parse_summary(msg['answer']))

    def agent_answers(self, answer):
        """The agent's run on the board's queued instruction: the queued message becomes its answered turn."""
        queued = [m for m in self.store.state['messages'] if m['thread'] == 'T1' and m.get('state') == 'queued']
        self.assertEqual(len(queued), 1, 'one instruction waits for the agent')
        m = queued[0]
        m.update(state='answered', answer=answer, startedAt=self.store.now(), answeredAt=self.store.now(), cost=0.1)
        return m

    def kinds(self):
        return [d['decision'] for d in self.decisions() if d.get('decision') in
                ('continue', 'complete', 'review', 'park', 'pause', 'ask-user', 'handed-over')]

    def test_replayed_six_continue_loop_ends_with_the_report_accepted(self):
        msg = self.answered(answer=report(), text=TASK, principal='user')
        for i in range(7):                       # the live board sent six continues before a review stopped it
            result = self.decide(msg)
            if result != 'continue':
                break
            # the agent restates its scope notes as told: new words each time, the same report
            msg = self.agent_answers(report(done=f"checked report delivered; scope notes restated ({i + 1})",
                                            left=f"scope notes, restated {i + 1}x (not open work): " + SCOPE_LEFT))
        engine_continues = [d for d in self.decisions() if d.get('decision') == 'continue' and d.get('source') == 'engine']
        self.assertEqual(engine_continues, [], 'a report that meets the task is not sent back')
        self.assertNotEqual(result, 'continue')
        t = self.store.state['threads']['T1']
        self.assertTrue(t.get('complete') or self.kinds()[-1] == 'review', (result, self.decisions()[-1]))
        self.assertIn('complete is available', self.prompts_seen[0])
        self.assertNotIn('Execute the live end-to-end verification', ' '.join(
            str(m.get('text') or '') for m in self.store.state['messages']))

    def test_a_continue_whose_own_reason_says_the_task_is_met_takes_the_accept_path(self):
        # an engine that writes continue anyway: its own reason says the task is met
        self.reply = ('DECISION: continue\nREASON: ' + REASON + '\nMESSAGE: Restate the not applicable lines as scope '
                      'notes and report once more.')
        msg = self.answered(answer=report(), text=TASK, principal='user')
        result = self.decide(msg)
        self.assertNotEqual(result, 'continue')
        last = [d for d in self.decisions() if d.get('decision') in ('complete', 'review', 'continue')][-1]
        self.assertNotEqual(last['decision'], 'continue', last)
        self.assertEqual(last.get('proposed'), 'continue')
        self.assertFalse([m for m in self.store.state['messages'] if m.get('state') == 'queued' and not m.get('review')])

    def test_real_open_work_in_a_report_thread_still_keeps_it_open(self):
        left = SCOPE_LEFT + "; section 3 (the accept path) is not written yet"
        msg = self.answered(answer=report(left=left), text=TASK, principal='user')
        self.assertIn('section 3', self.assessments.not_finished('T1', msg['answer']))
        self.reply = 'DECISION: complete\nREASON: the report meets the task'
        result = self.decide(msg)
        self.assertNotEqual(result, 'complete')
        self.assertFalse(self.store.state['threads']['T1'].get('complete'))

    def test_scope_notes_and_could_not_check_disclosures_are_no_open_work_of_a_report_thread(self):
        for left in (SCOPE_LEFT, "N/A: deployment (report only)", "Out of scope: the live queue trial",
                     "Could not check the production logs (no access); not applicable: merge",
                     "Scope notes (not open work): not applicable: live run; could not verify: Windows host"):
            with self.subTest(left=left):
                self.assertEqual(self.assessments.not_finished('T1', report(left=left)), '')
        # a thread that may change code keeps the strict reading of the same lines
        self.store.state['threads']['T1'].update(mode='auto', research=False)
        self.assertTrue(self.assessments.not_finished('T1', report()))

    def test_a_read_only_research_thread_never_gets_a_live_end_to_end_order(self):
        answer = report(left="nothing").replace(
            "14 matched.", "14 matched. The live end-to-end verification was not performed: this is read-only research.")
        msg = self.answered(answer=answer, text=TASK, principal='user')
        self.assertEqual(self.assessments.verification_gap('T1', answer), '')
        self.reply = 'DECISION: complete\nREASON: the checked report meets the task'
        result = self.decide(msg)
        self.assertNotEqual(result, 'continue')
        texts = ' '.join(str(m.get('text') or '') for m in self.store.state['messages'])
        self.assertNotIn('live end-to-end verification for this operational change', texts)
        self.assertNotIn('Live behavioral verification is still required', ' '.join(
            str(d.get('reason') or '') for d in self.decisions()))
        # the late note check sends no live order either
        summaries = importlib.import_module('board.summaries')
        t = self.store.state['threads']['T1']
        t['complete'] = True
        msg['summary'] = 'Not checked: the live end-to-end run (read-only research).'
        summaries.uncomplete_if_open(msg)
        self.assertNotIn('Run the live behavioral verification', ' '.join(
            str(m.get('text') or '') for m in self.store.state['messages']))

    def test_a_code_change_thread_still_gets_the_live_verification_order(self):
        t = self.store.state['threads']['T1']
        t.update(mode='auto', research=False, title='fix the settle path')
        answer = ("Patched settle.py. pytest: 40 passed. The live queue trial was skipped.\n"
                  "DONE: fixed settle\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes")
        msg = self.answered(answer=answer, text='Fix the settle path and run a live queue trial.', principal='user')
        self.reply = 'DECISION: complete\nREASON: the goal is reached'
        self.assertEqual(self.decide(msg), 'continue')
        self.assertIn('live end-to-end verification', self.decisions()[-1]['message'])

    def test_the_same_continue_with_the_same_reason_is_not_sent_twice_on_an_unchanged_answer(self):
        t = self.store.state['threads']['T1']
        t.update(mode='auto', research=False, title='wire the parser into the CLI')
        answer = ("Fixed the parser.\nDONE: fixed the parser bug\nLEFT: wire it into the CLI\nNEEDS YOU: nothing\n"
                  "GOAL REACHED: no")
        self.reply = ('DECISION: continue\nREASON: the CLI wiring is still open and the agent can do it\n'
                      'MESSAGE: Wire the parser into the CLI and run its tests.')
        msg = self.answered(answer=answer, text='Fix the parser and wire it into the CLI.', principal='user')
        self.assertEqual(self.decide(msg), 'continue')
        msg = self.agent_answers(answer.replace('DONE: fixed the parser bug', 'DONE: parser fixed, CLI looked at'))
        result = self.decide(msg)
        self.assertNotEqual(result, 'continue', 'the same continue is not sent again to an unchanged answer')
        sent = [d for d in self.decisions() if d.get('decision') == 'continue']
        self.assertEqual(len(sent), 1)
        # the open work stays visible: the thread is handed on with its LEFT item, not closed
        self.assertFalse(t.get('complete'))
        last = self.decisions()[-1]
        self.assertIn('wire it into the CLI', ' '.join(str(v) for v in (last.get('waits_for'), last.get('reason'),
                                                                        t.get('needs'), t.get('waitsFor')) if v))

    def test_a_changed_answer_may_get_the_same_continue_again(self):
        t = self.store.state['threads']['T1']
        t.update(mode='auto', research=False, title='wire the parser into the CLI')
        self.reply = ('DECISION: continue\nREASON: the CLI wiring is still open and the agent can do it\n'
                      'MESSAGE: Wire the parser into the CLI and run its tests.')
        first = ("Fixed the parser.\nDONE: fixed the parser bug\nLEFT: wire it into the CLI\nNEEDS YOU: nothing\n"
                 "GOAL REACHED: no")
        msg = self.answered(answer=first, text='Fix the parser and wire it into the CLI.', principal='user')
        self.assertEqual(self.decide(msg), 'continue')
        msg = self.agent_answers("Wired the parser in.\nDONE: CLI wiring added\nLEFT: the CLI tests fail on Windows "
                                 "paths\nNEEDS YOU: nothing\nGOAL REACHED: no")
        self.assertEqual(self.decide(msg), 'continue')
