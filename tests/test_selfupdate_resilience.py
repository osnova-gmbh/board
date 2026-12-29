"""Self-update safety against real git repositories, real settings and a real SQLite file: the off and manual modes
never pull or restart on their own, a dirty or wrong-branch folder is refused with a reason, and a failed or
impossible update leaves the checkout, board-settings.json and board.db byte for byte as they were.
The restart itself is replaced by a counter; every other step is the real one."""
import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-su-resilience-")).resolve()
os.environ["BOARD_DATA"] = str(TMP)
os.environ.setdefault("BOARD_POLICY", "strict")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, runs, selfupdate, store

assert config.DATA.resolve() == TMP, "tests must never touch the real data folder"
POLICY_SRC = (HERE / "board" / "policy.py").read_text(encoding="utf-8")


def git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                        "-c", "core.autocrlf=false", *args], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


@unittest.skipUnless(shutil.which("git"), "needs git")
class SelfUpdateResilience(unittest.TestCase):
    def setUp(self):
        self.assertIs(sys.modules["board.selfupdate"], selfupdate)
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="board-sur-", dir=TMP))
        self.origin, self.work, self.live = self.root / "origin.git", self.root / "work", self.root / "live"
        git(self.root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        git(self.root, "clone", "-q", str(self.origin), str(self.work))
        git(self.work, "checkout", "-q", "-b", "main")
        self.put("board/policy.py", POLICY_SRC)
        self.put("board/app.py", "x = 1\n")
        self.put("static/board.js", "console.log(1)\n")
        self.first = self.push("first")
        git(self.root, "clone", "-q", "-b", "main", str(self.origin), str(self.live))
        # the user's files, outside the checkout as in a real install
        self.settings = self.root / "board-settings.json"
        self.db = self.root / "board.db"
        self.write_settings({"self_update": {"mode": "auto"}, "board_name": "kept"})
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, body TEXT)")
        con.execute("INSERT INTO threads VALUES ('T1', 'a thread that must survive')")
        con.commit()
        con.close()
        self.saved = (selfupdate.REPO, selfupdate.LOG, selfupdate.main_checks, selfupdate.main_green, runs.restart_board,
                      store.state, selfupdate.SETTLE, selfupdate.MIN_GAP, selfupdate.QUIET, config.SETTINGS_FILE,
                      selfupdate._blacklist.copy())
        selfupdate.REPO, selfupdate.LOG = self.live, self.root / "updates.jsonl"
        selfupdate.main_checks = lambda c: ""
        selfupdate.main_green = lambda c: False
        config.SETTINGS_FILE = self.settings
        self.restarts = []
        runs.restart_board = lambda: self.restarts.append(1)
        selfupdate.SETTLE, selfupdate.MIN_GAP, selfupdate.QUIET = 100, 1000, 180
        selfupdate._s.update(checked=0.0, target="", seenAt=0.0, state="current", why="", logged="", restartDue="")
        selfupdate._sigs.clear()
        selfupdate._blacklist.clear()
        selfupdate._timeouts.clear()
        selfupdate.seen(0)
        selfupdate.mark_start()
        store.state = {"threads": {"T1": {"run": "idle"}}, "messages": [], "permissions": []}
        self.env = mock.patch.dict(os.environ)
        self.env.start()
        os.environ.pop("BOARD_SELF_UPDATE", None)
        os.environ.pop("BOARD_SELF_UPDATE_BRANCH", None)
        self.now = 10_000.0
        # these tiny fixtures have no server.py, so the real probe always fails; the test that wants it stops this patch
        self.canary = mock.patch.object(selfupdate, "canary_check", return_value=(True, ""))
        self.canary.start()

    def tearDown(self):
        self.canary.stop()
        self.env.stop()
        (selfupdate.REPO, selfupdate.LOG, selfupdate.main_checks, selfupdate.main_green, runs.restart_board,
         store.state, selfupdate.SETTLE, selfupdate.MIN_GAP, selfupdate.QUIET, config.SETTINGS_FILE, blacklist) = self.saved
        selfupdate._blacklist.clear()
        selfupdate._blacklist.update(blacklist)
        shutil.rmtree(self.root, ignore_errors=True)

    def write_settings(self, data):
        self.settings.write_text(json.dumps(data), encoding="utf-8")

    def put(self, rel, text):
        f = self.work / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8", newline="")

    def push(self, msg):
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", msg)
        git(self.work, "push", "-q", "origin", "main")
        return git(self.work, "rev-parse", "HEAD")

    def head(self):
        return git(self.live, "rev-parse", "HEAD")

    def user_files(self):
        return self.settings.read_bytes(), self.db.read_bytes()

    def wait_restart(self):
        for _ in range(40):
            if self.restarts:
                return
            time.sleep(0.05)

    def fetched(self):
        """origin/main as the live folder last saw it: a fetch moves it, a blocked update leaves it behind."""
        return git(self.live, "rev-parse", "origin/main")

    def assert_untouched(self, before_head, before_files):
        self.assertEqual(self.head(), before_head)
        self.assertEqual(self.user_files(), before_files)
        self.assertEqual(self.restarts, [])
        self.assertEqual(git(self.live, "status", "--porcelain", "--untracked-files=no"), "")

    # --- off and manual never act on their own

    def blocked_cases(self):
        return [
            ("env zero over auto", {"self_update": {"mode": "auto"}}, {"BOARD_SELF_UPDATE": "0"}),
            ("mode off", {"self_update": {"mode": "off"}}, {}),
            ("mode off, env on", {"self_update": {"mode": "off"}}, {"BOARD_SELF_UPDATE": "1"}),
            ("mode manual", {"self_update": {"mode": "manual"}}, {}),
            ("mode manual, env on", {"self_update": {"mode": "manual"}}, {"BOARD_SELF_UPDATE": "1"}),
            ("no setting", {}, {}),
            ("no setting, env zero", {}, {"BOARD_SELF_UPDATE": "0"}),
            ("junk mode", {"self_update": {"mode": "sometimes"}}, {}),
            ("self_update not an object", {"self_update": "auto"}, {}),
        ]

    def test_off_and_manual_never_pull_or_restart_by_themselves(self):
        self.put("board/app.py", "x = 2\n")
        new = self.push("python change")
        for name, cfg, env in self.blocked_cases():
            with self.subTest(name):
                self.write_settings(cfg)
                self.env.stop()
                self.env.start()
                os.environ.pop("BOARD_SELF_UPDATE", None)
                os.environ.update(env)
                before = self.user_files()
                for _ in range(4):
                    self.now += 5_000
                    self.assertEqual(selfupdate.run_once(), "off")
                    self.assertFalse(selfupdate.enabled())
                self.assertEqual(self.head(), self.first)
                self.assertNotEqual(self.first, new)
                self.assertEqual(self.fetched(), self.first, "a blocked update must not even fetch")
                self.assertEqual(self.restarts, [])
                self.assertEqual(self.user_files(), before)
                self.assertFalse(selfupdate.LOG.exists(), "nothing happened, nothing is logged")

    def test_a_pulled_commit_waiting_for_its_restart_does_not_restart_once_updates_are_off(self):
        self.put("board/app.py", "x = 2\n")
        new = self.push("python change")
        selfupdate._s["restartDue"] = new
        selfupdate.START = self.first
        self.write_settings({"self_update": {"mode": "off"}})
        self.assertEqual(selfupdate.run_once(), "off")
        self.assertEqual(selfupdate.run_once(force=True), "off")
        time.sleep(0.8)                               # the restart runs on a 0.5 s timer
        self.assertEqual(self.restarts, [])
        self.assertEqual(selfupdate.view()["state"], "off")
        self.assertEqual(selfupdate.view()["why"], "turned off")

    def test_manual_pulls_only_when_the_user_asks_and_off_never_does(self):
        self.put("board/app.py", "x = 2\n")
        new = self.push("python change")
        self.write_settings({"self_update": {"mode": "off"}})
        self.assertEqual(selfupdate.run_once(force=True), "off")
        self.assertEqual(self.head(), self.first)
        self.write_settings({"self_update": {"mode": "manual"}})
        self.assertEqual(selfupdate.run_once(), "off")
        self.assertEqual(self.head(), self.first)
        self.assertEqual(selfupdate.run_once(force=True), "restarting")   # "update now" in the settings menu
        self.assertEqual(self.head(), new)
        self.wait_restart()
        self.assertEqual(self.restarts, [1])

    def test_environment_zero_over_auto_blocks_the_users_button_too(self):
        self.put("board/app.py", "x = 2\n")
        self.push("python change")
        os.environ["BOARD_SELF_UPDATE"] = "0"
        self.assertEqual(selfupdate.run_once(force=True), "off")
        self.assertEqual(self.head(), self.first)

    # --- a folder that is not safe to move is refused, with the reason

    def tick(self, dt=0.0, force=False):
        self.now += dt
        return selfupdate.tick(now=self.now, force=force)

    def test_dirty_tracked_file_refuses_and_says_so_in_the_status(self):
        self.put("board/app.py", "x = 2\n")
        self.push("python change")
        mine = self.live / "board" / "app.py"
        mine.write_text("x = 'my edit'\n", encoding="utf-8")
        before = self.user_files()
        self.tick()
        self.assertEqual(self.tick(150), "held")
        self.assertEqual(self.tick(5_000, force=True), "held")      # not even the user's button overrides an edit
        view = selfupdate.view()
        self.assertEqual((view["state"], view["why"]), ("held", "the board's folder has uncommitted changes"))
        self.assertEqual(self.head(), self.first)
        self.assertEqual(mine.read_text(encoding="utf-8"), "x = 'my edit'\n")
        self.assertEqual(self.restarts, [])
        self.assertEqual(self.user_files(), before)
        held = [e for e in map(json.loads, selfupdate.LOG.read_text(encoding="utf-8").splitlines()) if e["event"] == "held"]
        self.assertEqual([e["why"] for e in held], ["the board's folder has uncommitted changes"])   # logged once

    def test_staged_change_is_dirty_too(self):
        self.put("static/board.js", "console.log(2)\n")
        self.push("page")
        (self.live / "static" / "board.js").write_text("console.log('mine')\n", encoding="utf-8")
        git(self.live, "add", "static/board.js")
        self.tick()
        self.assertEqual(self.tick(150), "held")
        self.assertEqual(self.head(), self.first)
        self.assertIn("uncommitted", selfupdate.view()["why"])

    def test_branch_mismatch_is_named_and_nothing_moves(self):
        self.put("board/app.py", "x = 2\n")
        self.push("python change")
        git(self.live, "checkout", "-q", "-b", "feature")
        before = self.user_files()
        for force in (False, True):
            self.assertEqual(self.tick(5_000, force=force), "off")
            why = selfupdate.view()["why"]
            self.assertIn("feature", why)
            self.assertIn("main", why)
        self.assertEqual(git(self.live, "symbolic-ref", "--short", "HEAD"), "feature")
        self.assertEqual(self.head(), self.first)
        self.assertEqual(self.restarts, [])
        self.assertEqual(self.user_files(), before)

    def test_detached_head_is_refused_with_a_reason(self):
        self.put("board/app.py", "x = 2\n")
        self.push("python change")
        git(self.live, "checkout", "-q", "--detach")
        self.assertEqual(self.tick(5_000, force=True), "off")
        self.assertIn("no branch", selfupdate._s["why"])
        self.assertEqual(self.head(), self.first)

    def test_branch_set_by_name_must_match_even_when_the_folder_is_on_main(self):
        self.put("board/app.py", "x = 2\n")
        self.push("python change")
        os.environ["BOARD_SELF_UPDATE_BRANCH"] = "staging"
        self.assertEqual(self.tick(5_000, force=True), "off")
        self.assertIn("staging", selfupdate._s["why"])
        self.assertEqual(self.head(), self.first)

    def test_diverged_folder_is_held_not_merged(self):
        (self.live / "local.txt").write_text("x", encoding="utf-8")
        git(self.live, "add", "local.txt")
        git(self.live, "commit", "-q", "-m", "local")
        local = self.head()
        self.put("static/board.js", "console.log(4)\n")
        self.push("page")
        self.tick()
        self.assertEqual(self.tick(5_000, force=True), "held")
        self.assertIn("commits main doesn't", selfupdate.view()["why"])
        self.assertEqual(self.head(), local)

    # --- a failed update, or a target that is not a commit, leaves everything as it was

    def test_a_commit_that_fails_its_canary_is_not_pulled_and_is_not_retried(self):
        self.canary.stop()                                         # the real probe: this fixture has no server.py
        self.put("board/app.py", "x = 2\n")
        bad = self.push("python change")
        before = self.user_files()
        self.tick()
        self.assertEqual(self.tick(150), "held")
        self.assertTrue(selfupdate.view()["why"].startswith("canary failed"), selfupdate.view()["why"])
        self.assertEqual(self.head(), self.first)
        self.assertIn(bad, selfupdate._blacklist)
        self.assertEqual(self.tick(5_000, force=True), "held")     # a bad commit stays out even when asked for
        self.assertEqual(selfupdate.view()["why"], "this commit failed its health check")
        self.assertEqual(self.head(), self.first)
        self.assertEqual(self.restarts, [])
        self.assertEqual(self.user_files(), before)
        self.assertEqual(git(self.live, "worktree", "list", "--porcelain").count("worktree "), 1,
                         "the canary's worktree is removed")
        self.assertEqual(git(self.live, "status", "--porcelain", "--untracked-files=no"), "")

    def test_a_fast_forward_that_cannot_happen_leaves_the_checkout_and_files_alone(self):
        self.put("board/app.py", "x = 2\n")
        new = self.push("python change")
        before = self.user_files()
        real = selfupdate._git

        def refuse_merge(*args, **kw):                 # the merge fails the way a locked index does, before it moves HEAD
            if args[:1] == ("merge",):
                return 1, "fatal: Unable to create index.lock: File exists"
            return real(*args, **kw)

        with mock.patch.object(selfupdate, "_git", refuse_merge):
            self.tick()
            self.assertEqual(self.tick(150), "held")
        self.assertIn("the fast-forward failed", selfupdate.view()["why"])
        self.assertEqual(self.head(), self.first)
        self.assertEqual(selfupdate._s["target"], new)
        self.assertEqual(self.restarts, [])
        self.assertEqual(self.user_files(), before)

    def test_a_target_that_is_not_a_commit_cannot_be_probed_or_rolled_back_to(self):
        before_head, before = self.head(), self.user_files()
        self.canary.stop()
        real_canary = selfupdate.canary_check
        for sha in ("0" * 40, "deadbeef" * 5, "not-a-sha", ""):
            ok, why = real_canary(sha)
            self.assertFalse(ok, sha)
            self.assertTrue(why, sha)
            self.assertFalse(selfupdate.rollback_to(sha), sha)
        self.put("board/app.py", "x = 2\n")
        new = self.push("python change")
        selfupdate.START = self.head()
        self.assertFalse(selfupdate.rollback_to(new), "an unfetched commit is no rollback target")
        self.assertEqual(self.head(), before_head)
        self.assertEqual(self.user_files(), before)
        self.assertEqual(git(self.live, "worktree", "list", "--porcelain").count("worktree "), 1)

    def test_prepare_of_an_unknown_revision_fails_cleanly_for_the_scripts(self):
        before_head, before = self.head(), self.user_files()
        code = ("import sys; sys.path.insert(0, sys.argv.pop(1)); from board.selfupdate import updater_cli; updater_cli()")
        env = dict(os.environ, BOARD_CANARY="1", BOARD_DATA=str(self.root / "data"), BOARD_SETTINGS=str(self.settings))
        r = subprocess.run([sys.executable, "-I", "-c", code, str(HERE), "prepare", "f" * 40], cwd=self.live, env=env,
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.head(), before_head)
        self.assertEqual(self.user_files(), before)

    def test_rollback_restores_the_commit_and_refuses_an_unsafe_folder(self):
        self.put("board/app.py", "x = 2\n")
        new = self.push("python change")
        git(self.live, "pull", "-q", "--ff-only", "origin", "main")
        selfupdate.START = new
        before = self.user_files()
        mine = self.live / "board" / "app.py"
        mine.write_text("x = 'unsaved'\n", encoding="utf-8")
        self.assertFalse(selfupdate.rollback_to(self.first), "uncommitted work is never reset away")
        self.assertEqual(mine.read_text(encoding="utf-8"), "x = 'unsaved'\n")
        git(self.live, "checkout", "-q", "--", "board/app.py")
        git(self.live, "checkout", "-q", "-b", "feature")
        self.assertFalse(selfupdate.rollback_to(self.first), "a folder moved to another branch is left alone")
        self.assertEqual(self.head(), new)
        git(self.live, "checkout", "-q", "main")
        self.assertTrue(selfupdate.rollback_to(self.first))
        self.assertEqual(self.head(), self.first)
        self.assertEqual((self.live / "board" / "app.py").read_text(encoding="utf-8"), "x = 1\n")
        self.assertIn(new, selfupdate._blacklist)
        self.assertEqual(self.user_files(), before)
        self.assertEqual(self.restarts, [])
        rolled = [e for e in map(json.loads, selfupdate.LOG.read_text(encoding="utf-8").splitlines()) if e["event"] == "auto-rollback"]
        self.assertEqual([(e["old"], e["new"]) for e in rolled], [(new, self.first)])

    def test_a_corrupt_settings_file_is_never_rewritten_and_never_turns_updates_on(self):
        self.settings.write_text("{ not json", encoding="utf-8")
        self.put("board/app.py", "x = 2\n")
        self.push("python change")
        before = self.user_files()
        self.assertEqual(selfupdate.mode(), "manual")
        self.assertEqual(selfupdate.run_once(), "off")
        self.assertEqual(self.head(), self.first)
        self.assertEqual(self.user_files(), before)


if __name__ == "__main__":
    unittest.main()
