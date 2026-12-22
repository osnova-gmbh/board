"""Repeated identical refusals through the real merge handler and fake `gh` (in a file of its own: its 354 merge
calls start about 1,800 gh processes, minutes on Windows, and the test runner gives each file to one worker)."""
from test_cloud_merge import CloudMergeCase


class RepeatedRefusals(CloudMergeCase):
    def test_177_identical_refusals_with_a_handoff_notice_hand_off_once_per_head(self):
        self.pr["statusCheckRollup"] = []                 # checks pending: a handoff notice, no agent message
        repo = "osnova-gmbh/board"
        for head in (self.sha, "d" * 40):
            self.pr["headRefOid"] = head
            self.publish_github_state()
            for _ in range(177):
                self.cm._work("T9", [(repo, 12, head)])
        self.assertEqual(len(self.pending_handoffs()), 2)
        self.assertEqual(self.store.state["messages"], [])
        self.assertFalse(self.mutations)
