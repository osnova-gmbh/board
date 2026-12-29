"""The board keeps itself current (board/selfupdate.py): main's new commits are fast-forwarded into the board's folder
and the board restarts through its own restart path, only when nothing is disrupted.
Each test works on a throwaway clone of a throwaway origin; the restart itself is replaced by a marker.
Run:  python -I tests\\test_self_update.py
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-selfupdate-test-"))
os.environ["BOARD_DATA"] = str(TMP)
os.environ.setdefault("BOARD_POLICY", "strict")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, runs, selfupdate, store, web
assert config.DATA == TMP, "tests must never touch the real data folder"

POLICY_SRC = (HERE / "board" / "policy.py").read_text(encoding="utf-8")


def git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                        "-c", "core.autocrlf=false", *args], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


@unittest.skipUnless(shutil.which("git"), "needs git")
class SelfUpdate(unittest.TestCase):
    def setUp(self):
        # the board's own call-time imports (`from . import runs`) must find the modules stubbed here, never the board
        # of another test file: else the restart below is the real one and ends the test process
        self.assertIs(sys.modules["board.runs"], runs)
        self.assertIs(sys.modules["board.selfupdate"], selfupdate)
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="board-su-"))
        self.origin, self.work, self.live = self.root / "origin.git", self.root / "work", self.root / "live"
        git(self.root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        git(self.root, "clone", "-q", str(self.origin), str(self.work))
        git(self.work, "checkout", "-q", "-b", "main")
        self.put("board/policy.py", POLICY_SRC)
        self.put("board/app.py", "x = 1\n")
        self.put("static/board.js", "console.log(1)\n")
        self.push("first")
        git(self.root, "clone", "-q", "-b", "main", str(self.origin), str(self.live))
        self.saved = (selfupdate.REPO, selfupdate.LOG, selfupdate.main_checks, runs.restart_board, store.state,
                      selfupdate.SETTLE, selfupdate.MIN_GAP, selfupdate.QUIET)
        selfupdate.REPO, selfupdate.LOG = self.live, TMP / f"updates-{id(self)}.jsonl"
        # These tiny fixtures have no server.py. Real worktree probes live in test_selfupdate_canary_wave4a.
        self.canary = self.enterContext(mock.patch.object(selfupdate, "canary_check", return_value=(True, "")))
        selfupdate.main_checks = lambda c: ""
        self._green = selfupdate.main_green
        selfupdate.main_green = lambda c: False
        self.restarts = []
        self._flag = os.environ.get("BOARD_SELF_UPDATE")
        os.environ["BOARD_SELF_UPDATE"] = "1"         # a test board keeps its data elsewhere: on by hand
        runs.restart_board = lambda: self.restarts.append(1)
        selfupdate.SETTLE, selfupdate.MIN_GAP, selfupdate.QUIET = 100, 1000, 180
        selfupdate._s.update(checked=0.0, target="", seenAt=0.0, state="current", why="", logged="", restartDue="")
        selfupdate._sigs.clear()
        selfupdate.seen(0)
        selfupdate.mark_start()
        store.state = {"threads": {"T1": {"run": "idle"}}, "messages": [], "permissions": []}
        self.now = 10_000.0

    def tearDown(self):
        (selfupdate.REPO, selfupdate.LOG, selfupdate.main_checks, runs.restart_board, store.state,
         selfupdate.SETTLE, selfupdate.MIN_GAP, selfupdate.QUIET) = self.saved
        selfupdate.main_green = self._green
        os.environ.pop("BOARD_SELF_UPDATE", None)
        if self._flag is not None:
            os.environ["BOARD_SELF_UPDATE"] = self._flag
        shutil.rmtree(self.root, ignore_errors=True)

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

    def tick(self, dt=0.0, force=False):
        self.now += dt
        st = selfupdate.tick(now=self.now, force=force)
        if st == "restarting":                       # restart_now starts it on a timer: wait for the marker
            for _ in range(50):
                if self.restarts:
                    break
                __import__("time").sleep(0.05)
        return st

    def events(self):
        if not selfupdate.LOG.exists():
            return []
        return [json.loads(x) for x in selfupdate.LOG.read_text(encoding="utf-8").splitlines()]

    # --- what it does

    def test_python_change_is_pulled_after_it_settles_and_restarts_the_board(self):
        self.put("board/app.py", "x = 2\n")
        new = self.push("code")
        self.assertEqual(self.tick(), "ready")               # seen now: a burst of merges settles first
        self.assertNotEqual(self.head(), new)
        self.assertEqual(self.tick(150), "restarting")
        self.assertEqual(self.head(), new)
        self.assertEqual(self.restarts, [1])
        ev = self.events()
        self.assertEqual([e["event"] for e in ev], ["applied", "restart"])
        self.assertEqual((ev[0]["new"], ev[0]["restart"], ev[0]["by"]), (new, True, "board"))

    def test_page_only_change_is_pulled_without_a_restart(self):
        self.put("static/board.js", "console.log(2)\n")
        new = self.push("page")
        self.tick()
        self.assertEqual(self.tick(150), "current")
        self.assertEqual(self.head(), new)
        self.assertEqual(self.restarts, [])
        self.canary.assert_called_once_with(new)
        self.assertEqual(self.events()[0]["restart"], False)

    def test_active_user_gets_update_ready_instead(self):
        self.put("board/app.py", "x = 3\n")
        self.push("code")
        old = self.head()
        self.tick()
        selfupdate.seen(self.now + 140)
        self.assertEqual(self.tick(150), "ready")
        self.assertIn("using the page", selfupdate.view()["why"])
        self.assertEqual(self.head(), old)
        self.assertEqual(self.tick(400), "restarting")       # left the page a while: now

    def test_updates_are_spaced(self):
        self.put("board/app.py", "x = 4\n")
        self.push("one")
        self.tick()
        self.tick(150)
        self.put("board/app.py", "x = 5\n")
        self.push("two")
        self.tick(400, force=False)
        self.assertEqual(self.tick(150), "ready")             # settled, but the last update was 700 s ago
        self.assertIn("apart", selfupdate.view()["why"])
        self.assertEqual(self.tick(500), "restarting")

    def test_busy_board_waits(self):
        self.put("board/app.py", "x = 6\n")
        self.push("code")
        old = self.head()
        store.state["threads"]["T1"]["deciding"] = True
        self.tick()
        self.assertEqual(self.tick(150), "ready")
        self.assertIn("deciding T1", selfupdate.view()["why"])
        store.state["threads"]["T1"]["deciding"] = False
        store.state["permissions"].append({"id": "p1", "thread": "T2", "state": "waiting"})
        self.assertEqual(self.tick(30), "ready")
        self.assertIn("card", selfupdate.view()["why"])
        self.assertEqual(self.head(), old)
        store.state["permissions"][0]["state"] = "allowed"
        self.assertEqual(self.tick(30), "restarting")

    # --- what it holds

    def test_policy_signature_change_is_held_for_the_user(self):
        self.put("board/policy.py", POLICY_SRC + "\n_was = signature\n\ndef signature():\n    return 'new' + _was()\n")
        new = self.push("policy")
        old = self.head()
        self.tick()
        self.assertEqual(self.tick(150), "held")
        self.assertEqual(self.tick(30), "held")
        self.assertEqual(self.head(), old)
        held = [e for e in self.events() if e["event"] == "held"]
        self.assertEqual(len(held), 1)                       # logged once, with both signatures
        self.assertNotEqual(held[0]["sig_old"], held[0]["sig_new"])
        self.assertEqual(self.tick(10, force=True), "restarting")   # the user's "update now"
        self.assertEqual(self.head(), new)
        self.assertEqual([e["by"] for e in self.events() if e["event"] == "applied"], ["you"])

    def test_dirty_tree_is_held(self):
        self.put("board/app.py", "x = 7\n")
        self.push("code")
        (self.live / "board" / "app.py").write_text("x = 99\n", encoding="utf-8")
        self.tick()
        self.assertEqual(self.tick(150), "held")
        self.assertIn("uncommitted", selfupdate.view()["why"])

    def test_untracked_files_do_not_block(self):
        (self.live / "scratch.txt").write_text("mine", encoding="utf-8")
        self.put("static/board.js", "console.log(3)\n")
        new = self.push("page")
        self.tick()
        self.tick(150)
        self.assertEqual(self.head(), new)
        self.assertTrue((self.live / "scratch.txt").exists())

    def test_local_commits_are_never_merged(self):
        (self.live / "local.txt").write_text("x", encoding="utf-8")
        git(self.live, "add", "local.txt")
        git(self.live, "commit", "-q", "-m", "local")
        local = self.head()
        self.put("static/board.js", "console.log(4)\n")
        self.push("page")
        self.tick()
        self.assertEqual(self.tick(150), "held")
        self.assertEqual(self.head(), local)

    def test_other_branch_is_left_alone(self):
        git(self.live, "checkout", "-q", "-b", "feature")
        self.put("static/board.js", "console.log(5)\n")
        self.push("page")
        self.assertEqual(self.tick(), "off")

    def test_red_main_is_held(self):
        selfupdate.main_checks = lambda c: "red"
        self.put("static/board.js", "console.log(6)\n")
        self.push("page")
        self.tick()
        self.assertEqual(self.tick(150), "held")
        selfupdate.main_checks = lambda c: "pending"
        selfupdate._s["logged"] = ""
        self.assertEqual(self.tick(30), "waiting")

    def test_newest_green_commit_is_taken_while_the_tip_is_checked(self):
        # 13 Dec: merges all afternoon, main's tip always still checked or cancelled: the board never updated
        self.put("board/app.py", "x = 11\n")
        green = self.push("green")
        self.put("board/app.py", "x = 12\n")
        tip = self.push("tip")
        selfupdate.main_checks = lambda c: "pending" if c == tip else ""
        selfupdate.main_green = lambda c: c == green
        self.tick()
        self.assertEqual(self.tick(150), "restarting")
        self.assertEqual(self.head(), green)
        self.assertEqual([e["new"] for e in self.events() if e["event"] == "applied"], [green])

    def test_green_means_a_run_that_passed(self):
        runs_by = {"a": [{"status": "completed", "conclusion": "success"}],
                   "b": [{"status": "completed", "conclusion": "cancelled"}],
                   "c": [{"status": "in_progress", "conclusion": ""}],
                   "d": [{"status": "completed", "conclusion": "failure"}, {"status": "completed", "conclusion": "success"}]}
        was = selfupdate.main_runs
        selfupdate.main_runs = lambda: runs_by
        try:
            self.assertEqual([c for c in "abcde" if self._green(c)], ["a"])
        finally:
            selfupdate.main_runs = was

    def test_red_tip_still_takes_an_older_green_commit(self):
        self.put("static/board.js", "console.log(8)\n")
        green = self.push("green")
        self.put("static/board.js", "console.log(9)\n")
        tip = self.push("red")
        selfupdate.main_checks = lambda c: "red" if c == tip else ""
        selfupdate.main_green = lambda c: c == green
        self.tick()
        self.assertEqual(self.tick(150), "current")
        self.assertEqual(self.head(), green)

    def test_quiet_window_is_three_minutes(self):
        if "BOARD_UPDATE_QUIET_S" not in os.environ:
            self.assertEqual(self.saved[7], 180)
        self.put("board/app.py", "x = 8\n")
        self.push("code")
        self.tick()
        selfupdate.seen(self.now + 100)
        self.assertEqual(self.tick(150), "ready")            # clicked 50 s ago
        self.assertEqual(self.tick(120), "ready")            # 170 s ago
        self.assertEqual(self.tick(20), "restarting")        # 190 s ago: away long enough

    def test_folder_pulled_by_hand_still_gets_its_restart(self):
        # 13 Dec: the folder reached main without a restart, and the board said "current" over old code
        self.put("board/app.py", "x = 9\n")
        new = self.push("code")
        git(self.live, "pull", "-q", "--ff-only", "origin", "main")
        self.tick()
        self.assertEqual(self.tick(150), "restarting")
        self.assertEqual(self.head(), new)
        ev = self.events()
        self.assertEqual([e["event"] for e in ev], ["restart"])
        self.assertEqual((ev[0]["old"], ev[0]["new"]), (selfupdate.START, new))
        self.assertIn("newer than the code", ev[0]["why"])

    def test_a_restart_that_keeps_failing_stops_after_two_tries_and_asks_once(self):
        # 18 Dec, Staging: every restart onto d12ff58 raised PermissionError, the old code kept running, and the same
        # restart was logged 13 times, every 30 min
        def failing():
            self.restarts.append(1)
            raise PermissionError(13, "Permission denied", "board-server.log")
        runs.restart_board = failing
        self.put("board/app.py", "x = 7\n")
        new = self.push("code")
        git(self.live, "pull", "-q", "--ff-only", "origin", "main")
        self.tick()
        states = []
        for _ in range(16):                         # each round settles and keeps the gap between updates first
            states.append(self.tick(2000))
            __import__("time").sleep(0.3)           # a failing restart logs from its timer thread
        moves = [st for st in states if st != "ready"]
        self.assertEqual(moves[:2], ["restarting", "restarting"], states)
        self.assertGreater(len(moves), 3, states)
        self.assertEqual(set(moves[2:]), {"held"}, states)
        self.assertEqual(len(self.restarts), selfupdate.RESTART_TRIES)
        ev = [e["event"] for e in self.events()]
        self.assertEqual(ev.count("restart"), selfupdate.RESTART_TRIES, ev)
        self.assertEqual(ev.count("restart-gave-up"), 1, ev)
        self.assertIn("PermissionError", selfupdate.view().get("why", "") + selfupdate._s["why"])
        cards = [t for t in store.state["threads"].values() if t.get("selfupdateCard") == new]
        self.assertEqual(len(cards), 1)
        self.assertEqual((cards[0]["status"], cards[0]["run"]), ("need", "idle"))
        self.assertIn(new[:8], cards[0]["needs"])
        self.assertFalse([m for m in store.state["messages"] if m["thread"] == cards[0]["id"]])

    def test_folder_pulled_by_hand_with_page_only_change_needs_nothing(self):
        self.put("static/board.js", "console.log(7)\n")
        self.push("page")
        git(self.live, "pull", "-q", "--ff-only", "origin", "main")
        self.assertEqual(self.tick(), "current")
        self.assertEqual(self.tick(400), "current")
        self.assertEqual(self.restarts, [])

    def test_fast_forward_that_reports_an_error_but_arrived_counts(self):
        # 13 Dec: "Cannot fast-forward to multiple branches" while the folder did reach main
        self.put("board/app.py", "x = 10\n")
        new = self.push("code")
        real = selfupdate._git

        def flaky(*args, **kw):
            rc, out = real(*args, **kw)
            return (1, "fatal: Cannot fast-forward to multiple branches.") if args[0] == "merge" else (rc, out)
        selfupdate._git = flaky
        try:
            self.tick()
            self.assertEqual(self.tick(150), "restarting")
        finally:
            selfupdate._git = real
        self.assertEqual(self.head(), new)
        applied = [e for e in self.events() if e["event"] == "applied"]
        self.assertIn("reached the new commit", applied[0]["note"])

    def test_view_shows_the_running_commit(self):
        v = selfupdate.view()
        self.assertEqual(v["running"], self.head()[:7])
        self.assertEqual(v["folder"], self.head()[:7])


    def test_folder_on_the_tracked_branch_may_serve(self):
        self.assertEqual(selfupdate.folder_mismatch(), "")
        self.assertEqual(selfupdate.health_info()["branchMismatch"], "")

    def test_folder_on_a_work_branch_is_refused_and_named(self):
        git(self.live, "switch", "-q", "-c", "work/other-change")
        text = selfupdate.folder_mismatch()
        self.assertIn("work/other-change", text)
        self.assertIn("set to run main", text)
        self.assertIn("Nothing was started", text)
        shown = selfupdate.health_info()["branchMismatch"]
        self.assertIn("work/other-change", shown)
        self.assertNotIn("Nothing was started", shown)

    def test_detached_folder_is_refused(self):
        git(self.live, "switch", "-q", "--detach", "HEAD")
        self.assertIn("detached commit", selfupdate.folder_mismatch())

    def test_branch_set_by_name_is_the_one_the_folder_must_hold(self):
        os.environ["BOARD_SELF_UPDATE"] = "0"                 # no self-update, but the board was told its branch
        self.assertEqual(selfupdate.folder_mismatch(), "")
        with mock.patch.dict(os.environ, {"BOARD_SELF_UPDATE_BRANCH": "staging"}):
            self.assertIn("set to run staging", selfupdate.folder_mismatch())
            with mock.patch.dict(os.environ, {"BOARD_ALLOW_OTHER_BRANCH": "1"}):
                self.assertEqual(selfupdate.folder_mismatch(), "")

    def test_board_not_told_its_branch_serves_from_any_folder(self):
        os.environ.pop("BOARD_SELF_UPDATE")
        git(self.live, "switch", "-q", "-c", "work/other-change")
        self.assertEqual(selfupdate.folder_mismatch(), "")
        self.assertEqual(selfupdate.health_info()["branchMismatch"], "")

    def test_health_shows_the_running_build_the_folders_head_and_githubs_head(self):
        first = self.head()
        selfupdate.mark_start()
        self.put("board/app.py", "x = 2\n")
        newest = self.push("second")
        git(self.live, "fetch", "-q", "origin")
        git(self.live, "merge", "-q", "--ff-only", "origin/main")
        self.put("board/app.py", "x = 3\n")
        github = self.push("third")
        git(self.live, "fetch", "-q", "origin")
        h = selfupdate.health_info()
        self.assertEqual((h["running"], h["folder"], h["github"]), (first[:7], newest[:7], github[:7]))
        self.assertEqual(h["branch"], "main")

    def test_cached_health_reuses_path_identities_without_resolving_on_every_probe(self):
        selfupdate._health_disk = None
        seen: list[pathlib.Path] = []
        real_identity = selfupdate.path_identity

        def counting_identity(path: pathlib.Path) -> str:
            seen.append(path)
            return real_identity(path)

        with mock.patch.object(selfupdate, "path_identity", side_effect=counting_identity):
            first = selfupdate.health_info(max_age=5.0)
            second = selfupdate.health_info(max_age=5.0)
        self.assertEqual(first["checkout"], real_identity(selfupdate.config.HERE))
        self.assertEqual(first["dataIdentity"], real_identity(selfupdate.config.DATA))
        self.assertEqual((second["checkout"], second["dataIdentity"]), (first["checkout"], first["dataIdentity"]))
        self.assertEqual(len(seen), 2)
        other_data = self.root / "other-data"
        other_data.mkdir()
        with mock.patch.object(selfupdate.config, "DATA", other_data):
            moved = selfupdate.health_info(max_age=5.0)
        self.assertEqual(moved["dataIdentity"], real_identity(other_data))
        self.assertNotEqual(moved["dataIdentity"], first["dataIdentity"])


@unittest.skipUnless(shutil.which("git") and (HERE / ".git").exists(), "needs the board's own git folder")
class WrongFolderStart(unittest.TestCase):
    """A board told to run a branch its folder does not hold starts nothing and says why (a real board process)."""
    def test_start_in_a_folder_of_another_branch_runs_nothing(self):
        import socket
        data = pathlib.Path(tempfile.mkdtemp(prefix="board-wrong-folder-"))
        self.addCleanup(shutil.rmtree, data, ignore_errors=True)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        env = {**os.environ, "BOARD_DATA": str(data), "BOARD_PORT": str(port), "BOARD_NO_BROWSER": "1",
               "BOARD_SELF_UPDATE_BRANCH": "no-such-branch-for-this-test"}
        for name in ("BOARD_ALLOW_OTHER_BRANCH", "BOARD_CANARY", "BOARD_SUPERVISED", "BOARD_SESSION_FILE"):
            env.pop(name, None)
        code = "import sys; sys.path.insert(0, sys.argv[1]); from board import app; app.main()"
        r = subprocess.run([sys.executable, "-I", "-c", code, str(HERE)], cwd=HERE, env=env, capture_output=True,
                           text=True, timeout=120)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("set to run no-such-branch-for-this-test", r.stderr)
        self.assertIn("Nothing was started", r.stderr)
        self.assertEqual([p.name for p in data.rglob("*") if "lock" in p.name or p.suffix == ".json"], [])  # no claim, no state
        with socket.socket() as late:                         # nothing listens on the port
            self.assertNotEqual(late.connect_ex(("127.0.0.1", port)), 0)


class OnlyTheFoldersOwnBoard(unittest.TestCase):
    """13 Dec: a second board started from the live folder with its own BOARD_DATA moved that folder."""
    def setUp(self):
        self.saved = (config.DATA, config.HERE, os.environ.pop("BOARD_SELF_UPDATE", None))

    def tearDown(self):
        config.DATA, config.HERE, flag = self.saved
        os.environ.pop("BOARD_SELF_UPDATE", None)
        if flag is not None:
            os.environ["BOARD_SELF_UPDATE"] = flag

    def test_own_data_folder_requires_opt_in(self):
        config.HERE = TMP / "home"
        config.DATA = TMP / "home" / "data"
        self.assertFalse(selfupdate.enabled())

    def test_other_data_folder_leaves_the_folder_alone(self):
        config.HERE = TMP / "home"
        config.DATA = TMP / "elsewhere"
        self.assertFalse(selfupdate.enabled())
        self.assertEqual(selfupdate.run_once(), "off")
        with mock.patch.dict(selfupdate._s, state="held", why="manual update waits"):
            self.assertEqual(selfupdate.view()["state"], "held")
            self.assertEqual(selfupdate.view()["why"], "manual update waits")
        os.environ["BOARD_SELF_UPDATE"] = "1"
        self.assertTrue(selfupdate.enabled())

    def test_forced_update_respects_environment_disabled_auto_mode(self):
        settings = TMP / "disabled-auto-settings.json"
        settings.write_text(json.dumps({"self_update": {"mode": "auto"}}))
        with mock.patch.object(config, "SETTINGS_FILE", settings), \
                mock.patch.dict(os.environ, {"BOARD_SELF_UPDATE": "0"}), \
                mock.patch.object(selfupdate, "tick", side_effect=AssertionError("disabled updates cannot tick")):
            self.assertEqual(selfupdate.mode(), "off")
            self.assertEqual(selfupdate.run_once(force=True), "off")

    def test_zero_turns_it_off(self):
        config.HERE = TMP / "home"
        config.DATA = TMP / "home" / "data"
        os.environ["BOARD_SELF_UPDATE"] = "0"
        self.assertFalse(selfupdate.enabled())


class MainChecks(unittest.TestCase):
    """What main's checks on a commit say, from gh's answer (gh itself is replaced)."""
    def setUp(self):
        from board import ghcalls
        self.gh = ghcalls
        self.saved = (ghcalls.json_call, selfupdate.on_github, shutil.which)
        selfupdate.on_github = lambda: True

    def tearDown(self):
        self.gh.json_call, selfupdate.on_github, shutil.which = self.saved

    def says(self, answer):
        self.gh.json_call = lambda *a, **k: answer
        shutil.which = lambda name, *a, **k: "gh" if name == "gh" else self.saved[3](name, *a, **k)
        return selfupdate.main_checks("abc")

    def test_answers(self):
        push = lambda st, c: {"event": "push", "status": st, "conclusion": c}
        self.assertEqual(self.says([push("completed", "success")]), "")
        self.assertEqual(self.says([push("completed", "failure")]), "red")
        self.assertEqual(self.says([push("in_progress", "")]), "pending")
        self.assertEqual(self.says([]), "pending")                         # its run isn't there yet
        self.assertEqual(self.says([push("completed", "cancelled")]), "pending")   # superseded: never checked
        self.assertEqual(self.says(None), "unknown")                       # GitHub's limit: not taken

    def test_no_github_origin_is_not_asked(self):
        selfupdate.on_github = lambda: False
        self.assertEqual(self.says(None), "")


PAGE = (HERE / "static" / "board.js").read_text(encoding="utf-8")


@unittest.skipUnless(shutil.which("node"), "needs node")
class MenuLine(unittest.TestCase):
    """The menu's quiet line: the commit the board runs, and what an update waits for."""
    def line(self, u):
        import re
        m = re.search(r"^  function updateText\(.*?(?=^  function )", PAGE, re.S | re.M)
        self.assertIsNotNone(m)
        js = m.group(0) + f"\nconsole.log(updateText({json.dumps(u)}));"
        return subprocess.run([shutil.which("node"), "-e", js], capture_output=True, check=True).stdout.decode("utf-8").strip()

    def test_lines(self):
        self.assertEqual(self.line({"running": "abc1234", "folder": "abc1234", "state": "current"}), "")
        self.assertEqual(self.line({"running": "abc1234", "folder": "def5678", "state": "current"}), "")
        self.assertEqual(self.line({"running": "abc1234", "folder": "abc1234", "state": "ready", "target": "fff0000",
                                    "why": "you are using the page"}),
                         "update ready: you are using the page")
        self.assertEqual(self.line({"running": "abc1234", "state": "held", "why": "active threads"}),
                         "update held: active threads")
        self.assertEqual(self.line({"running": "abc1234", "state": "off", "why": "disabled"}),
                         "no self-update: disabled")


class OnlyThePage(unittest.TestCase):
    def test_agents_can_not_update_or_pose_as_the_user(self):
        for path in ("/api/update-now", "/api/seen"):
            self.assertNotIn(path, web.AGENT_PATHS)
            self.assertTrue(web.needs_user(path, {}))


if __name__ == "__main__":
    unittest.main()
