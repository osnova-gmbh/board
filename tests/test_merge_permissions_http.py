"""Merge approval uses real HTTP, Git, canonical storage and concurrent preflight."""

import hashlib
import importlib
import json
import os
import threading
import subprocess
import sys
from unittest.mock import patch
from pathlib import Path

from fixtures.continuity.stand_in import make_python_cli
from concurrent.futures import ThreadPoolExecutor

from test_merge_policy_git import MergeGitCase


class MergePermissionsHTTP(MergeGitCase):
    def setUp(self):
        super().setUp()
        self.permissions = importlib.import_module("board.permissions")
        self.t = self.store.state["threads"]["T1"]
        self.t.update(cwd=str(self.repo), run="running", runId="run-one", pid=os.getpid(), allowed=[], goAheads={})
        self.store.flush()
        # A refused GitHub lookup can ask the decider in a background thread.
        self.enterContext(patch.dict(os.environ, BOARD_FIXTURE_AGENT="1", BOARD_DECIDER_MODE="stub",
                                     BOARD_FIXTURE_DECIDER_MODE="stub"))
        self.unavailable = False
        self.lock_free = []
        self.hold = threading.Event()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.decide = importlib.import_module("board.steps").decide
        self.addCleanup(self.join_decisions)
        self.addCleanup(self.release.set)

    def join_decisions(self):
        # BoardCase imports a fresh board for each test, so this target identifies only our workers.
        for worker in threading.enumerate():
            if getattr(worker, "_target", None) is self.decide:
                worker.join(timeout=10)
                self.assertFalse(worker.is_alive(), "permission decision still writing to the test board")

    def github(self, args, cwd, timeout):
        def probe():
            free = self.store.lock.acquire(timeout=1)
            self.lock_free.append(free)
            if free:
                self.store.lock.release()

        worker = threading.Thread(target=probe)
        worker.start()
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        if self.unavailable:
            self.remote.append(args)
            return 1, "", "remote GitHub unavailable"
        if self.hold.is_set() and args[:2] == ["pr", "view"]:
            self.entered.set()
            if not self.release.wait(min(timeout, 10)):
                raise TimeoutError("test did not release GitHub transport")
        return super().github(args, cwd, timeout)

    def question(self, command=None):
        return {
            "id": "aa11bb22cc33",
            "thread": "T1",
            "run": "run-one",
            "tool": "Bash",
            "input": {"command": command or self.command()},
            "cwd": str(self.repo),
            "proof_sha256": hashlib.sha256(b"owned bridge proof").hexdigest(),
        }

    def ask(self, question, expected=200):
        return self.api("perm/ask", question, auth=False, expected=expected)

    def persisted(self):
        from board.db import SqliteBoardStore

        return SqliteBoardStore(self.data / "board.db").read_state()["permissions"]

    def test_http_merge_admission_uses_each_remote_answer_once_and_persists(self):
        self.assertEqual(self.ask(self.question()), {"ok": True})
        self.assertTrue(self.remote)
        self.assertTrue(all(self.lock_free), self.lock_free)
        self.assertEqual(len(self.remote), len({json.dumps(args) for args in self.remote}))
        records = self.persisted()
        self.assertEqual([(r["state"], r.get("by")) for r in records], [("allowed", "policy")])
        self.assertEqual(records[0]["input"], self.question()["input"])
        stats = self.api("github", auth=False)
        self.assertEqual(stats["totals"]["merge-check graphql"], sum(args[0] == "pr" for args in self.remote))
        self.assertEqual(stats["totals"]["merge-check rest"], sum(args[0] == "api" for args in self.remote))

    def test_duplicate_and_stale_http_requests_do_not_repeat_github_or_permission(self):
        q = self.question()
        self.ask(q)
        self.remote.clear()
        self.ask(q)
        self.api("perm/peek", {**q, "run": "stale"}, auth=False, expected=403)
        self.assertEqual(self.remote, [])
        self.assertEqual(len(self.persisted()), 1)

    def test_blocked_remote_preflight_leaves_state_http_and_store_lock_available(self):
        self.hold.set()
        with ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(self.ask, self.question())
            try:
                self.assertTrue(self.entered.wait(5))
                self.assertTrue(self.store.lock.acquire(timeout=1))
                self.store.lock.release()
                self.request("/api/health", auth=False)
                self.assertFalse(pending.done())
            finally:
                self.release.set()
            self.assertEqual(pending.result(timeout=10), {"ok": True})
        self.assertEqual(self.persisted()[0]["state"], "allowed")

    def test_real_run_change_while_github_waits_cannot_approve_previous_run(self):
        self.hold.set()
        with ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(self.ask, self.question(), 400)
            try:
                self.assertTrue(self.entered.wait(5))
                with self.store.lock:
                    self.t["runId"] = "run-two"
                self.store.save_and_push()
            finally:
                self.release.set()
            pending.result(timeout=10)
        self.assertEqual(self.persisted(), [])

    def test_hook_peek_checks_real_merge_without_holding_store_lock(self):
        self.hold.set()
        with ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(self.api, "perm/peek", self.question(), auth=False)
            try:
                self.assertTrue(self.entered.wait(5))
                self.assertTrue(self.store.lock.acquire(timeout=1))
                self.store.lock.release()
                self.assertFalse(pending.done())
            finally:
                self.release.set()
            self.assertTrue(pending.result(timeout=10)["allow"])
        self.assertEqual(self.persisted()[0]["state"], "allowed")

    def test_read_only_command_permission_does_not_consult_github(self):
        self.ask(self.question("git status"))
        self.assertEqual(self.remote, [])
        self.assertEqual(self.persisted()[0]["state"], "waiting")
        q = self.question()
        q.update(id="bb22cc33dd44", tool="Read", input={"file_path": str(self.repo / "parse.py")})
        self.ask(q)
        self.assertEqual(self.remote, [])
        self.assertEqual(len(self.persisted()), 2)

    def test_unavailable_remote_result_is_not_requeried_under_the_store_lock(self):
        self.unavailable = True
        self.ask(self.question())
        # A successful HTTP response acknowledges submission. The worker can still write to SQLite afterward.
        self.join_decisions()
        self.assertEqual(len(self.remote), 1)
        self.assertEqual(self.lock_free, [True])
        self.assertIn(self.persisted()[0]["state"], ("denied", "waiting"))

    def test_verified_hook_process_and_http_route_refuse_actual_overlap(self):
        root = Path(__file__).resolve().parents[1]
        responses = self.data / "github-responses.json"
        cli = self.data / "github.py"
        cli.write_text(
            "import json,sys\nfrom pathlib import Path\n"
            + f"answers=json.loads(Path({str(responses)!r}).read_text(encoding='utf-8'))\n"
            + "key=json.dumps(sys.argv[1:]);answer=answers.get(key)\n"
            + "if answer is None:raise SystemExit('unexpected remote GitHub command: '+key)\n"
            + "print(answer)\n",
            encoding="utf-8",
        )
        make_python_cli(self.data / "github-bin", cli, name="gh")
        env = dict(
            os.environ,
            PATH=str(self.data / "github-bin") + os.pathsep + os.environ["PATH"],
            BOARD_HOME=str(root),
            BOARD_THREAD="T1",
            BOARD_RUN="run-one",
            BOARD_PORT=str(self.port),
        )
        event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(self.repo), "tool_input": {"command": self.command()}}
        for phase, want in (("contains-main", "allow"), ("disjoint", "allow"), ("overlap", "ask")):
            with self.subTest(phase=phase):
                if phase == "disjoint":
                    self.advance_main("guide.md", "unrelated guide\n")
                if phase == "overlap":
                    self.advance_main("parse.py", "answer=3\n")
                self.remote.clear()
                expected = self.verdict().action
                self.assertEqual(expected, "refuse" if want == "ask" else "allow")
                args_seen = list(self.remote)
                answers = {json.dumps(args): self.github(args, str(self.repo), 30)[1] for args in args_seen}
                responses.write_text(json.dumps(answers), encoding="utf-8")
                done = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        str(root / "board" / "gates" / "policy_hook.py"),
                        "--expect",
                        hashlib.sha256((root / "board/policy.py").read_bytes()).hexdigest(),
                        "--expect-ghcalls",
                        hashlib.sha256((root / "board/ghcalls.py").read_bytes()).hexdigest(),
                    ],
                    env=env,
                    input=json.dumps(event),
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"], want, done.stdout)
        self.ask(self.question())
        self.assertEqual(self.persisted()[0]["state"], "denied")
        self.assertIn("Merge main", self.persisted()[0]["message"])
