"""Authorization across production routes with OS-identified callers and durable refusal logs."""
import json

from http_board import HTTPBoard


ROUTES = [
    ("board view", "/api/orch/view", {}),
    ("hold", "/api/threads/hold", {"thread": "T5", "why": "probe"}),
    ("release", "/api/threads/release", {"thread": "T5"}),
    ("wait", "/api/threads/wait", {"thread": "T5", "cancel": True}),
    ("start-when", "/api/threads/start-when", {"thread": "T5", "action": "discard"}),
    ("cloud move", "/api/threads/cloud", {"thread": "T5", "cloud": True}),
    ("stop order", "/api/send", {"thread": "T5", "text": "stop now", "stop_order": True}),
    ("new thread, cloud environment", "/api/threads/new", {"title": "x", "first_message": "do it", "cwd": ".",
                                                            "cloud": True, "cloud_env": "env_01Probe"}),
    ("rename", "/api/threads/rename", {"thread": "T5", "title": "renamed"}),
    ("batch", "/api/threads/batch", {"threads": ["T5"], "topic": "a topic"}),
    ("review limit", "/api/threads/review-limit", {"thread": "T5", "decision": "accept", "why": "probe"}),
    ("stats baseline", "/api/stats/baseline", {"days": 1}),
    ("repository rule", "/api/policy/repo-rules", {"action": "add", "repo": "osnova-gmbh/probe", "allow": ["admin-merge"]}),
]


class EveryRouteRefusesWhoItCantName(HTTPBoard):
    def test_unregistered_caller_is_refused_on_every_route(self):
        proc = self.caller()
        before = self.snapshot()
        for name, path, body in ROUTES:
            with self.subTest(route=name):
                self.post_as(proc, path, body, expected=403)
                self.assertTrue(any(e["decision"] == "agent-refused" and path in e["message"]
                                    for e in self.decisions()))
        self.assertEqual(self.snapshot(), before)

    def test_work_agents_are_refused_on_every_route_even_with_cookie(self):
        for tid in ("T5", "T6"):
            proc = self.caller(tid)
            before = self.snapshot()
            for name, path, body in ROUTES:
                for cookie in (False, True):
                    with self.subTest(route=name, caller=tid, cookie=cookie):
                        self.post_as(proc, path, body, cookie=cookie, expected=403)
            self.assertEqual(self.snapshot(), before)
        self.assertTrue(any(e["decision"] == "agent-refused" and "other than the orchestrator" in e["message"]
                            for e in self.decisions()))

    def test_orchestrator_can_fetch_a_full_view(self):
        result = self.post_as(self.caller("ORCH"), "/api/orch/view", {})
        self.assertIn("- T5:", result["view"])
        self.assertIn("- T6:", result["view"])
        self.assertIn("<<UNTRUSTED", result["view"])

    def test_orchestrator_and_browser_can_rename_and_group_threads(self):
        proc = self.caller("ORCH")
        for cookie in (False, True):
            title = "page rename" if cookie else "orchestrator rename"
            if cookie:
                self.request("/api/threads/rename", {"thread": "T5", "title": title})
                _, raw = self.request("/api/threads/batch", {"threads": ["T5"], "topic": title})
                self.assertTrue(json.loads(raw)["ok"])
            else:
                self.post_as(proc, "/api/threads/rename", {"thread": "T5", "title": title})
                result = self.post_as(proc, "/api/threads/batch", {"threads": ["T5"], "topic": title})
                self.assertTrue(result["ok"])
            saved = self.snapshot()
            self.assertEqual(saved["threads"]["T5"]["title"], title)
            self.assertTrue(saved["threads"]["T5"]["batch"])


class AThreadsOwnWordsAreNoGoAhead(HTTPBoard):
    def prepare_seed(self, seed):
        seed["threads"]["T5"].pop("hold")
        seed["threads"]["T5"]["asked"] = "commit and push the changes to the feature branch"

    def test_only_orchestrator_words_grant_orchestrator_steps(self):
        # A real live process holds the target busy, so these requests exercise admission
        # and grants without launching a paid provider or replacing start_run.
        target = self.caller("T5")
        other = self.caller("T6")
        unknown = self.caller()
        for proc, label in ((target, "own"), (other, "other"), (unknown, "unknown")):
            self.post_as(proc, "/api/send", {"thread": "T5", "text": f"Commit and push the changes now. {label}"})
            saved = self.snapshot()
            self.assertNotIn("orch", saved["threads"]["T5"].get("goAheads") or {})
            self.assertFalse(saved["messages"][-1].get("classes"))
            self.assertIn("no go-ahead for any step", saved["messages"][-1]["text"])
        self.post_as(self.caller("ORCH"), "/api/send", {"thread": "T5", "text": "Commit and push the changes now."})
        saved = self.snapshot()
        self.assertTrue(saved["messages"][-1]["from_orch"])
        self.assertNotIn("orch", saved["threads"]["T5"].get("goAheads") or {})
        self.assertFalse(saved["messages"][-1].get("classes"))
        self.post_as(self.caller("ORCH"), "/api/send", {
            "thread": "T5", "text": "Proceed: commit and push the changes now.", "classes": ["push-feature"],
        })
        saved = self.snapshot()
        self.assertTrue(saved["messages"][-1]["from_orch"])
        self.assertTrue(saved["threads"]["T5"]["goAheads"]["orch"]["classes"])
