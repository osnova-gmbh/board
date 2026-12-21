"""Decision fixture cancellation drains real work without scheduling crash recovery."""
from real_decisions import RealDecisionCase


class DecisionRunCleanup(RealDecisionCase):
    def test_teardown_cancels_the_live_continuation_instead_of_reporting_a_crash(self):
        self.reply = "DECISION: continue\nREASON: verify the handler\nMESSAGE: Run the live handler check."
        self.assertEqual(self.run_decide(self.answered()), "continue")
        running = self.started  # Wait for the real external provider to receive the turn.
        self.assertEqual(len(running), 1)
        process = self.store.procs['T1']
        try:
            self.close_actual_runs()
        finally:
            # The normal cleanup runs after tearDown; this probe invokes it before
            # tearDown performs its independent HTTP and persisted-state checks.
            self.quiet.RESTARTING.clear()
        self.assertIsNotNone(process.poll())
        self.assertEqual(running[0]['state'], 'stopped')
        self.assertNotIn('autoContinue', self.store.state['threads']['T1'])
