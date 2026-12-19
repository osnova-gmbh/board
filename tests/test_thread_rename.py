"""Rename authorization through real sockets, registered processes and durable state."""
import json

from http_board import HTTPBoard


class Rename(HTTPBoard):
    def rename(self, title, *, tid="T5", expected=200, **kwargs):
        return self.request("/api/threads/rename", {"thread": tid, "title": title}, expected=expected, **kwargs)

    def test_user_normalizes_title_and_persists_only_title_change(self):
        before = self.snapshot()["threads"]["T5"]
        self.rename("  messaging   task 1:\n send ")
        after = self.snapshot()["threads"]["T5"]
        self.assertEqual(after, {**before, "title": "messaging task 1: send"})
        self.assertTrue(any(e["decision"] == "renamed" and e["source"] == "user" for e in self.decisions()))

    def test_orchestrator_process_may_rename(self):
        self.post_as(self.caller("ORCH"), "/api/threads/rename", {"thread": "T6", "title": "renamed"})
        self.assertEqual(self.snapshot()["threads"]["T6"]["title"], "renamed")
        self.assertTrue(any(e["decision"] == "renamed" and e["source"] == "agent" for e in self.decisions()))

    def test_unregistered_process_is_refused(self):
        self.post_as(self.caller(), "/api/threads/rename", {"thread": "T5", "title": "stolen"}, expected=403)
        self.assertEqual(self.snapshot()["threads"]["T5"]["title"], "the work")
        self.assertTrue(any(e["decision"] == "agent-refused" for e in self.decisions()))

    def test_registered_work_agents_are_refused_even_with_browser_cookie(self):
        for tid in ("T5", "T6"):
            proc = self.caller(tid)
            for cookie in (False, True):
                with self.subTest(tid=tid, cookie=cookie):
                    self.post_as(proc, "/api/threads/rename", {"thread": "T5", "title": "stolen"}, cookie=cookie, expected=403)
        self.assertEqual(self.snapshot()["threads"]["T5"]["title"], "the work")

    def test_invalid_thread_and_title_boundaries(self):
        for tid in ("T999", "", "ORCH"):
            self.rename("x", tid=tid, expected=400)
        for title in ("", "   \n\t ", None, "x" * 121):
            self.rename(title, expected=400)
        self.rename("x" * 120)
        self.assertEqual(self.snapshot()["threads"]["T5"]["title"], "x" * 120)
        self.assertEqual(self.snapshot()["threads"]["ORCH"]["title"], "orchestrator")

    def test_foreign_origin_is_refused_and_not_persisted(self):
        _, raw = self.rename("stolen", origin="http://evil.example", expected=403)
        self.assertIn("error", json.loads(raw))
        self.assertEqual(self.snapshot()["threads"]["T5"]["title"], "the work")
