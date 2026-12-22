"""Repeated identical merge requests through the real merge handler and fake `gh` (in a file of its own: its 354
merge calls start about 1,800 gh processes, minutes on Windows, and the test runner gives each file to one worker)."""
from test_cloud_merge import CloudMergeCase


class RepeatedRequests(CloudMergeCase):
    def test_177_identical_requests_give_one_handoff_one_review_and_no_agent_start(self):
        from board import quiet
        quiet.RESTARTING.set()           # admitted messages stay queued: no model starts
        self.addCleanup(quiet.RESTARTING.clear)
        self.store.state["threads"]["T9"].pop("reviewOk")
        repo = "osnova-gmbh/board"
        for _ in range(177):
            self.cm._work("T9", [(repo, 12, self.sha)])
        reviews = [m for m in self.store.state["messages"] if m.get("review")]
        self.assertEqual(len(self.store.state["messages"]), 1)
        self.assertEqual([m["recoveryHead"] for m in reviews], [self.sha])
        self.assertFalse(self.mutations)
        # A new head is evaluated once, with its own single review.
        other = "c" * 40
        self.pr["headRefOid"] = other
        self.publish_github_state()
        for _ in range(177):
            self.cm._work("T9", [(repo, 12, other)])
        self.assertEqual([m["recoveryHead"] for m in self.store.state["messages"]], [self.sha, other])
        self.assertFalse(self.mutations)
