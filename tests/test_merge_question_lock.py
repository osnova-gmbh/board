"""A merge command's question to the board does not hold the board. Its check asks GitHub two or three times (8 seconds each
on this PC, 20 in all); inside the board's lock that held up every other request, and the permission bridge, which waits
10 seconds for a reply, asked again and was refused for a question the board had already taken. The board now asks GitHub
first, outside the lock, and decides inside it from what it was told.
Run:  python -I -m pytest tests/test_merge_question_lock.py
"""
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-merge-lock-test-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, ghcalls, permissions, policy, store
assert config.DATA == TMP / "data", "tests must never touch the real data folder"

REPO = TMP / "board"
REPO.mkdir()
subprocess.run(["git", "init", "-q"], cwd=REPO, check=True, capture_output=True)
subprocess.run(["git", "remote", "add", "origin", "https://github.com/osnova-gmbh/board.git"], cwd=REPO, check=True,
               capture_output=True)
RULE = {"repo": "osnova-gmbh/board", "allow": ["admin-merge"], "note": "", "added_by": "the user",
        "added_at": "2026-12-11T10:00:00+0100"}
SHA = "0123456789abcdef0123456789abcdef01234567"
MERGE = f"gh pr merge 12 --admin --merge --match-head-commit {SHA}"


class FreeWhileGitHubAnswers(unittest.TestCase):
    def setUp(self):
        old = policy.FORCED, policy.PR_STATE, policy.PR_GREEN, ghcalls.RUNNER
        self.addCleanup(lambda: (setattr(policy, "FORCED", old[0]), setattr(policy, "PR_STATE", old[1]),
                                 setattr(policy, "PR_GREEN", old[2]), setattr(ghcalls, "RUNNER", old[3]), ghcalls.reset()))
        policy.FORCED = {"preset": "balanced", "repo_rules": [RULE]}
        policy.PR_STATE = policy.PR_GREEN = None
        ghcalls.reset()
        self.asked, self.lock_free = [], []

        def runner(args, cwd, timeout):
            self.asked.append(list(args))
            got = []

            def probe_the_lock():                            # (an RLock is released by the thread that took it)
                if store.lock.acquire(timeout=0.5):
                    got.append(True)
                    store.lock.release()
            probe = threading.Thread(target=probe_the_lock)
            probe.start()
            probe.join()
            self.lock_free.append(bool(got))      # another request can still get the board's lock
            if args[0] == "pr":
                pr = {"state": "OPEN", "headRefOid": SHA, "mergeStateStatus": "BLOCKED", "mergeable": "MERGEABLE",
                      "baseRefName": "main", "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
                return 0, json.dumps(pr), ""
            return 0, json.dumps({"behind_by": 0, "merge_base_commit": {"sha": "b" * 40}, "files": []}), ""
        ghcalls.RUNNER = runner
        store.state["threads"] = {"T9": {"run": "running", "runId": "r1", "cwd": str(REPO), "id": "T9", "title": "x"}}
        store.state["permissions"] = []
        patch = mock.patch.object(store, "save_and_push")
        patch.start()
        self.addCleanup(patch.stop)

    def request(self, rid="aa11bb22cc33"):
        return {"id": rid, "thread": "T9", "run": "r1", "tool": "Bash", "input": {"command": MERGE},
                "at": "2026-12-13T00:00:00Z", "proof_sha256": hashlib.sha256(b"x").hexdigest()}

    def test_a_merge_question_asks_github_without_the_boards_lock_and_is_decided_from_the_answers(self):
        self.assertEqual(permissions.take_request(self.request()), "allow")
        self.assertTrue(self.asked, "the merge check asked GitHub")
        self.assertTrue(all(self.lock_free), f"GitHub was asked while the board's lock was held: {self.lock_free}")
        self.assertEqual([(p["state"], p.get("by")) for p in store.state["permissions"]], [("allowed", "policy")])

    def test_it_does_not_ask_GitHub_twice_for_what_it_was_told(self):
        permissions.take_request(self.request())
        once = list(self.asked)
        self.assertEqual(len(once), len({json.dumps(a) for a in once}), f"the same question twice: {once}")

    def test_duplicate_and_stale_merges_do_not_consult_github(self):
        req = self.request()
        self.assertEqual(permissions.take_request(req), "allow")
        self.asked.clear()
        self.assertEqual(permissions.take_request(req), "again")
        self.assertEqual(permissions.peek(dict(req, run="old")), {"allow": False})
        self.assertEqual(self.asked, [])
        self.assertEqual(len(store.state["permissions"]), 1)

    def test_run_change_during_preflight_cannot_authorize_a_previous_run(self):
        def changed(req):
            store.state["threads"]["T9"]["runId"] = "r2"
            return {}
        with mock.patch.object(permissions, "look_ahead", changed):
            self.assertEqual(permissions.take_request(self.request()), "")
        self.assertFalse(store.state["permissions"])

    def test_cache_miss_under_lock_never_queries_github(self):
        with mock.patch.object(permissions, "look_ahead", return_value={}):
            self.assertNotEqual(permissions.take_request(self.request()), "allow")
        self.assertFalse(self.asked)

    def test_the_hook_s_look_does_not_hold_the_lock_either(self):
        got = permissions.peek({"thread": "T9", "run": "r1", "tool": "Bash", "input": {"command": MERGE}})
        self.assertEqual(got.get("allow"), True, got)
        self.assertTrue(self.asked and all(self.lock_free), self.lock_free)

    def test_a_step_that_is_no_merge_is_not_looked_ahead(self):
        self.assertIsNone(permissions.look_ahead({"tool": "Bash", "input": {"command": "git status"}, "thread": "T9"}))
        self.assertIsNone(permissions.look_ahead({"tool": "Read", "input": {"file_path": "x"}, "thread": "T9"}))
        self.assertEqual(self.asked, [])


if __name__ == "__main__":
    unittest.main()
