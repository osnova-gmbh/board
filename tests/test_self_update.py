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
from collections.abc import Callable
from unittest.mock import patch

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-selfupdate-test-"))
os.environ["BOARD_DATA"] = str(TMP)
os.environ.setdefault("BOARD_POLICY", "strict")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import policy, config, runs, selfupdate, store, web
assert config.DATA == TMP, "tests must never touch the real data folder"

POLICY_SRC = pathlib.Path(policy.__file__).read_text(encoding="utf-8")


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
        self.assertEqual(self.events()[0]["restart"], False)

    def test_a_click_during_the_fast_forward_holds_the_restart(self) -> None:
        """The page is looked at again right before the restart: a click while the fast-forward ran holds it."""
        self.put("board/app.py", "x = 16\n")
        new = self.push("code")
        real = selfupdate._git

        def clicked_meanwhile(*args: str, **kw: float) -> tuple[int, str]:
            if args[0] == "merge":
                selfupdate.seen(self.now + 1)        # the user clicks while git works
            return real(*args, **kw)
        selfupdate._git = clicked_meanwhile
        try:
            self.tick()
            self.assertEqual(self.tick(150), "ready")
        finally:
            selfupdate._git = real
        self.assertEqual(self.head(), new)           # pulled; only the restart waits
        self.assertEqual(self.restarts, [])
        self.assertIn("restart waits", selfupdate.view()["why"])
        self.assertEqual(selfupdate._s["restartDue"], new)
        selfupdate.seen(selfupdate.time.time())       # still on the page: the pending restart keeps waiting
        selfupdate.run_once()
        self.assertEqual(self.restarts, [])
        selfupdate.seen(0)                            # left the page
        self.assertEqual(selfupdate.run_once(), "restarting")
        for _ in range(50):
            if self.restarts:
                break
            selfupdate.time.sleep(0.05)
        self.assertEqual(self.restarts, [1])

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

    def test_packaged_policy_and_authority_files_are_read(self):
        self.put("board/authority/policy.py", POLICY_SRC)
        self.put("board/authority/grants.py", "x = 1\n")
        target = self.push("packaged authority")
        git(self.live, "fetch", "-q", "origin")
        self.assertTrue(selfupdate.signature_at(target))
        self.assertEqual(selfupdate.signature_at(target), selfupdate.signature_at(self.head()))
        self.assertEqual(selfupdate.authority_files(self.head(), target),
                         ["board/authority/grants.py", "board/authority/policy.py"])

    def test_a_decision_holds_automatic_updates_until_it_finishes(self) -> None:
        """Automatic restarts wait for decisions; cards waiting for answers survive the restart."""
        self.put("board/app.py", "x = 6\n")
        self.push("code")
        store.state["threads"]["T1"]["deciding"] = True
        store.state["threads"]["T2"] = {"run": "running", "pid": 42, "log": "T2.jsonl"}   # its run goes on and is
        store.state["messages"].append({"id": "m2", "thread": "T2", "state": "running"})   # re-attached: the card comes back
        store.state["permissions"].append({"id": "p1", "thread": "T2", "state": "waiting"})
        self.tick()
        self.assertEqual(self.tick(150), "ready")
        self.assertIn("deciding T1", selfupdate.view()["why"])
        self.assertEqual(self.tick(10_000), "ready")
        self.assertEqual(self.restarts, [])
        store.state["threads"]["T1"]["deciding"] = False
        self.assertEqual(self.tick(30), "restarting")
        logged = [json.loads(x) for x in selfupdate.LOG.read_text(encoding="utf-8").splitlines()]
        kept = " ".join(next(e for e in reversed(logged) if e["event"] == "restart").get("kept") or [])
        self.assertIn("1 card is waiting; it comes back after the restart", kept)
        self.assertNotIn("deciding T1", kept)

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

    def test_folder_ahead_of_running_code_restarts_while_main_tip_is_checked(self):
        # 13 Dec: the folder held a green commit with new Python for an hour; main's tip was always still being
        # checked, no newer commit had passed, and the board waited instead of loading what it already had
        self.put("board/app.py", "x = 14\n")
        pulled = self.push("pulled by hand")
        git(self.live, "pull", "-q", "--ff-only", "origin", "main")
        self.put("board/app.py", "x = 15\n")
        tip = self.push("tip, still checked")
        selfupdate.main_checks = lambda c: "pending" if c == tip else ""
        self.tick()
        self.assertEqual(self.tick(150), "restarting")
        self.assertEqual(self.head(), pulled)                 # the tip is not taken
        ev = self.events()
        self.assertEqual([e["event"] for e in ev], ["restart"])
        self.assertEqual(ev[0]["new"], pulled)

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

    def test_folder_pulled_by_hand_with_page_only_change_needs_nothing(self):
        self.put("static/board.js", "console.log(7)\n")
        self.push("page")
        git(self.live, "pull", "-q", "--ff-only", "origin", "main")
        self.assertEqual(self.tick(), "current")
        self.assertEqual(self.tick(400), "current")
        self.assertEqual(self.restarts, [])

    def test_failed_fast_forward_is_shown_and_tried_again(self):
        self.put("board/app.py", "x = 13\n")
        new = self.push("code")
        old = self.head()
        real = selfupdate._git

        def refuses(*args, **kw):
            return (128, "fatal: Cannot fast-forward to multiple branches.") if args[0] == "merge" else real(*args, **kw)
        selfupdate._git = refuses
        try:
            self.tick()
            self.assertEqual(self.tick(150), "failed")
            self.assertEqual(self.tick(30), "failed")
        finally:
            selfupdate._git = real
        self.assertEqual(self.head(), old)
        self.assertIn("tried again", selfupdate.view()["why"])
        self.assertEqual([e["event"] for e in self.events()], ["failed"])     # logged once, not per look
        self.assertEqual(self.tick(30), "restarting")                         # the next look: it goes through
        self.assertEqual(self.head(), new)

    def test_fetch_leaves_fetch_head_alone(self):
        self.put("static/board.js", "console.log(10)\n")
        new = self.push("page")
        fh = self.live / ".git" / "FETCH_HEAD"
        fh.unlink(missing_ok=True)
        self.tick()
        self.assertFalse(fh.exists())
        self.assertEqual(git(self.live, "rev-parse", "origin/main"), new)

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

    # --- the held reason and the priority of authority fixes

    def pending_events(self):
        return [e for e in store.state.get("orchEvents", {}).get("pending", []) if e["decision"] == "update"]

    def test_held_reason_is_in_the_view_with_how_far_behind(self):
        self.put("board/app.py", "x = 4\n")
        self.push("one")
        self.put("board/app.py", "x = 5\n")
        self.push("two")
        git(self.live, "config", "user.name", "t")
        (self.live / "board" / "app.py").write_text("x = 9\n", encoding="utf-8")
        self.assertEqual(self.tick(), "held")
        v = selfupdate.view()
        self.assertEqual((v["state"], v["behind"], v["authority"]), ("held", 2, []))
        self.assertIn("uncommitted", v["why"])
        self.assertEqual(self.pending_events(), [])         # not authority code: no event

    def test_authority_commit_is_raised_once_with_its_files_and_wait(self) -> None:
        store.state["threads"]["ORCH"] = {"run": "idle"}
        self.put("board/grants.py", "x = 1\n")
        self.put("board/permissions.py", "x = 1\n")
        self.put("board/app.py", "x = 6\n")
        self.push("authority")
        selfupdate.seen(self.now + 5)                         # the user is on the page
        self.assertEqual(self.tick(10), "ready")
        v = selfupdate.view()
        self.assertEqual(sorted(v["authority"]), ["grants.py", "permissions.py"])
        self.assertIn("using the page", v["why"])
        ev = self.pending_events()
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["thread"], "ORCH")
        self.assertEqual(ev[0]["level"], "now")
        self.assertIn("grants.py", ev[0]["line"])
        self.tick(20)
        self.assertEqual(len(self.pending_events()), 1)       # once per commit

    def test_authority_fix_skips_settle_and_gap_but_waits_until_the_page_is_quiet(self) -> None:
        store.state["threads"]["ORCH"] = {"run": "idle"}
        old = self.head()
        self.put("board/useronly.py", "x = 1\n")
        new = self.push("authority")
        selfupdate.seen(self.now)                             # a click just now
        self.assertEqual(self.tick(), "ready")                # settle would say "main moved a moment ago"
        self.assertNotIn("main moved", selfupdate.view()["why"])
        self.assertEqual(self.head(), old)
        selfupdate.seen(self.now + 500)
        self.assertEqual(self.tick(520), "ready")             # still inside the 10 minutes
        selfupdate.seen(self.now + 70)
        self.assertEqual(self.tick(80), "ready")             # continued activity still holds it after ten minutes
        self.assertEqual(self.head(), old)
        self.assertEqual(self.tick(180), "restarting")
        self.assertEqual(self.head(), new)

    def test_authority_fix_ignores_the_gap_between_updates(self):
        self.put("board/app.py", "x = 7\n")
        self.push("code")
        self.tick()
        self.assertEqual(self.tick(150), "restarting")        # applied: the gap now holds a normal update
        self.restarts.clear()
        self.put("board/app.py", "x = 8\n")
        self.push("code 2")
        self.tick(400)
        self.assertEqual(self.tick(150), "ready")
        self.assertIn("min apart", selfupdate.view()["why"])
        self.put("board/policy.py", POLICY_SRC + "\n# changed\n")
        self.push("authority")
        self.assertEqual(self.tick(400), "restarting")       # the gap holds only the normal update

    def test_normal_update_is_not_raised_and_keeps_its_old_wait(self):
        self.put("board/app.py", "x = 10\n")
        self.push("code")
        self.assertEqual(self.tick(), "ready")
        self.assertIn("moved a moment ago", selfupdate.view()["why"])
        self.assertEqual(self.pending_events(), [])
        self.assertEqual(selfupdate.view()["authority"], [])

    def test_held_authority_update_is_raised(self):
        store.state["threads"]["ORCH"] = {"run": "idle"}
        self.put("board/policy.py", POLICY_SRC + "\nEXTRA = 1\n")
        real, selfupdate.signatures = selfupdate.signatures, lambda a, b: ("aaa", "bbb")
        try:
            self.push("policy")
            self.assertEqual(self.tick(), "held")
        finally:
            selfupdate.signatures = real
        self.assertEqual(len(self.pending_events()), 1)
        self.assertIn("policy.py", self.pending_events()[0]["line"])

    def test_authority_update_waiting_for_main_checks_is_raised(self):
        # the event must not wait for the checks: the page already shows the update as waiting
        store.state["threads"]["ORCH"] = {"run": "idle"}
        self.put("board/web.py", "x = 1\n")
        tip = self.push("authority")
        selfupdate.main_checks = lambda c: "pending"
        self.assertEqual(self.tick(), "waiting")
        ev = self.pending_events()
        self.assertEqual(len(ev), 1)
        self.assertIn("web.py", ev[0]["line"])
        self.assertIn("waiting", ev[0]["line"])
        self.assertIn(tip[:7], ev[0]["line"])
        self.assertEqual(selfupdate.view()["authority"], ["web.py"])

    def test_authority_files_are_those_of_the_commit_taken_not_main_tip(self):
        store.state["threads"]["ORCH"] = {"run": "idle"}
        self.put("board/app.py", "x = 20\n")
        green = self.push("green, no authority code")
        self.put("board/grants.py", "x = 1\n")
        tip = self.push("tip with authority code, still checked")
        selfupdate.main_checks = lambda c: "pending" if c == tip else ""
        selfupdate.main_green = lambda c: c == green
        self.tick()
        selfupdate.seen(self.now + 100)                     # a click: a queue-jump for the tip would apply it anyway
        self.assertEqual(self.tick(150), "ready")
        v = selfupdate.view()
        self.assertEqual((v["authority"], v["behind"], v["target"]), ([], 1, green[:7]))
        self.assertIn("using the page", v["why"])
        self.assertNotIn("at most", v["why"])               # the normal wait, not the authority one
        self.assertEqual(self.pending_events(), [])

    def test_authority_commit_in_the_folder_but_not_in_the_running_code_still_jumps_the_queue(self):
        # the folder was pulled (by hand, or an update whose restart waited): the board still runs the old code
        store.state["threads"]["ORCH"] = {"run": "idle"}
        self.put("board/permissions.py", "x = 1\n")
        new = self.push("authority")
        git(self.live, "pull", "-q", "--ff-only")            # the folder has it, mark_start() was before
        self.assertEqual(self.head(), new)
        selfupdate.seen(self.now + 390)                       # the user is on the page
        self.assertEqual(self.tick(400), "ready")
        v = selfupdate.view()
        self.assertEqual((v["authority"], v["behind"]), (["permissions.py"], 1))
        self.assertIn("using the page", v["why"])
        self.assertEqual(len(self.pending_events()), 1)
        self.assertEqual(self.restarts, [])
        selfupdate.seen(self.now + 601)                       # continued activity still holds a pulled authority fix
        self.assertEqual(self.tick(601), "ready")
        self.assertEqual(self.restarts, [])
        self.assertEqual(selfupdate.view()["authority"], ["permissions.py"])
        self.assertEqual(len(self.pending_events()), 1)        # the pending authority fix is still raised exactly once
        selfupdate.seen(self.now - 700)
        self.assertEqual(self.tick(1), "restarting")           # once quiet, no settle or gap is added

    def test_early_holds_name_their_target(self):
        self.put("board/app.py", "x = 30\n")
        tip = self.push("code")
        (self.live / "board" / "app.py").write_text("x = 99\n", encoding="utf-8")   # a dirty folder: held at once
        self.assertEqual(self.tick(), "held")
        self.assertEqual(selfupdate.view()["target"], tip[:7])
        git(self.live, "checkout", "-q", "--", "board/app.py")
        git(self.live, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "own")
        self.assertEqual(self.tick(1), "held")                # the folder has a commit main does not
        self.assertEqual(selfupdate.view()["target"], tip[:7])

    def test_main_distance_and_the_distance_to_the_taken_commit_differ(self):
        self.put("board/app.py", "x = 40\n")
        green = self.push("green")
        self.put("board/app.py", "x = 41\n")
        self.push("two")
        self.put("board/app.py", "x = 42\n")
        tip = self.push("tip")
        selfupdate.main_checks = lambda c: "pending" if c == tip else ""
        selfupdate.main_green = lambda c: c == green
        self.tick()
        v = selfupdate.view()
        self.assertEqual((v["mainAhead"], v["behind"], v["target"]), (3, 1, green[:7]))

    def test_only_board_files_of_that_name_are_authority_files(self):
        self.put("board/sub/web.py", "x = 1\n")
        self.put("board/core/web.py", "x = 1\n")
        self.put("static/web.py", "x = 1\n")
        self.put("board/web.py.bak", "x = 1\n")
        self.put("board/policy.py.example", "x = 1\n")
        self.put("docs/grants.py", "x = 1\n")
        new = self.push("lookalikes")
        git(self.live, "fetch", "-q")
        self.assertEqual(selfupdate.authority_files(self.head(), new), [])
        self.put("board/useronly.py", "x = 1\n")
        new2 = self.push("real")
        git(self.live, "fetch", "-q")
        self.assertEqual(selfupdate.authority_files(self.head(), new2), ["board/useronly.py"])
        self.put("board/surface/web.py", "x = 1\n")
        self.put("board/authority/permissions.py", "x = 1\n")
        new3 = self.push("real packaged authority files")
        git(self.live, "fetch", "-q")
        self.assertEqual(selfupdate.authority_files(self.head(), new3),
                         ["board/authority/permissions.py", "board/surface/web.py", "board/useronly.py"])


class RestartHolds(unittest.TestCase):
    """Exercise automatic holds and restart races without git repositories or real timers."""

    def setUp(self) -> None:
        self.now = 10_000.0
        self.head = "old"
        self.on_merge: Callable[[], None] = lambda: None
        self.callbacks: list[Callable[[], None]] = []
        self.restarts: list[int] = []
        self.logged: list[dict] = []
        self.saved_state = dict(selfupdate._s)
        self.saved_active = selfupdate._last_active
        self.addCleanup(selfupdate._s.update, self.saved_state)
        self.addCleanup(selfupdate._s.clear)
        self.addCleanup(setattr, selfupdate, "_last_active", self.saved_active)
        selfupdate._s.update(checked=0.0, target="", seenAt=0.0, state="current", why="", logged="", restartDue="")
        selfupdate.seen(0)
        for obj, name, value in [
            (selfupdate, "START", "old"), (selfupdate, "_git", self.git),
            (selfupdate, "_rev", lambda ref: self.head if ref == "HEAD" else "new"),
            (selfupdate, "enabled", lambda: True), (selfupdate, "held", lambda: False),
            (selfupdate, "needs_restart", lambda old, new: old != new),
            (selfupdate, "main_checks", lambda commit: ""),
            (selfupdate, "signatures", lambda old, new: ("same", "same")),
            (selfupdate, "authority_files", lambda old, new: ["board/useronly.py"]),
            (selfupdate, "commits_ahead", lambda old, new: 1), (selfupdate, "changes", lambda old, new: 1),
            (selfupdate, "raise_event", lambda *args: None), (selfupdate, "busy", list),
            (selfupdate, "log", self.logged.append), (selfupdate, "last_applied", lambda: 0),
            (selfupdate, "timing", lambda name: 180 if name == "QUIET" else 0),
            (selfupdate.time, "time", lambda: self.now), (selfupdate.threading, "Timer", self.timer),
            (runs, "restart_board", lambda: self.restarts.append(1)),
            (store, "state", {"threads": {}, "permissions": []}),
        ]:
            p = patch.object(obj, name, value)
            p.start()
            self.addCleanup(p.stop)

    def git(self, *args: str, **kwargs: float) -> tuple[int, str]:
        if args[0] == "merge":
            self.head = "new"
            self.on_merge()
        return 0, "main" if args[0] == "symbolic-ref" else ""

    def timer(self, delay: float, callback: Callable[[], None]) -> object:
        self.callbacks.append(callback)
        return type("Timer", (), {"start": lambda _: None})()

    def finish(self) -> None:
        self.callbacks.pop()()

    def test_continued_activity_holds_authority_updates_past_ten_minutes(self) -> None:
        for elapsed in (0, 601, 10_000):
            self.now = 10_000 + elapsed
            selfupdate.seen(self.now)
            self.assertEqual(selfupdate.tick(self.now), "ready")
            self.assertEqual(self.head, "old")
        self.now += 181
        self.assertEqual(selfupdate.tick(self.now), "restarting")
        self.finish()
        self.assertEqual(self.restarts, [1])

    def test_decisions_and_card_answers_hold_updates_without_a_timeout(self) -> None:
        for state in ({"threads": {"T1": {"deciding": True}}}, {"permissions": [{"state": "deciding"}]}):
            with self.subTest(state=state), patch.object(store, "state", state):
                for elapsed in (0, 901, 10_000):
                    self.now += elapsed
                    self.assertEqual(selfupdate.tick(self.now), "ready")
                    self.assertEqual(self.head, "old")
        self.assertEqual(selfupdate.tick(self.now), "restarting")
        self.finish()
        self.assertEqual(self.restarts, [1])

    def test_activity_during_fast_forward_defers_and_then_resumes(self) -> None:
        self.on_merge = lambda: selfupdate.seen(self.now)
        self.assertEqual(selfupdate.tick(self.now), "ready")
        self.assertEqual(self.head, "new")
        self.assertEqual(selfupdate._s["restartDue"], "new")
        self.assertEqual(selfupdate.run_once(), "ready")
        self.now += 181
        self.assertEqual(selfupdate.run_once(), "restarting")
        self.finish()
        self.assertEqual(self.restarts, [1])

    def test_a_decision_started_during_fast_forward_defers_the_restart(self) -> None:
        self.on_merge = lambda: store.state.update(threads={"T1": {"deciding": True}})
        self.assertEqual(selfupdate.tick(self.now), "ready")
        self.assertEqual(self.head, "new")
        self.assertEqual(self.restarts, [])
        store.state["threads"].clear()
        self.assertEqual(selfupdate.run_once(), "restarting")
        self.finish()
        self.assertEqual(self.restarts, [1])

    def test_a_card_answer_in_progress_holds_automatic_updates(self) -> None:
        entered, release = selfupdate.threading.Event(), selfupdate.threading.Event()

        def answer() -> None:
            with selfupdate.quiet.doing("answer", "card"):
                entered.set()
                release.wait(5)

        worker = selfupdate.threading.Thread(target=answer)
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertEqual(selfupdate.tick(self.now), "ready")
            self.now += 10_000
            self.assertEqual(selfupdate.tick(self.now), "ready")
            self.assertEqual(self.head, "old")
        finally:
            release.set()
            worker.join(2)
        self.assertEqual(selfupdate.tick(self.now), "restarting")
        self.finish()
        self.assertEqual(self.restarts, [1])

    def test_activity_between_scheduling_and_shutdown_is_rechecked(self) -> None:
        self.assertEqual(selfupdate.tick(self.now), "restarting")
        selfupdate.seen(self.now)
        self.finish()
        self.assertEqual(self.restarts, [])
        self.assertFalse(any(e["event"] == "restart" for e in self.logged))
        self.assertEqual(selfupdate._s["state"], "ready")
        self.assertTrue(selfupdate._s["restart"])
        self.now += 181
        self.assertEqual(selfupdate.run_once(), "restarting")
        self.finish()
        self.assertEqual(self.restarts, [1])

    def test_decision_between_scheduling_and_shutdown_is_rechecked(self) -> None:
        self.assertEqual(selfupdate.tick(self.now), "restarting")
        store.state["threads"]["T1"] = {"deciding": True}
        self.finish()
        self.assertEqual(self.restarts, [])
        self.assertEqual(selfupdate.run_once(), "ready")

    def test_a_user_hold_set_before_shutdown_is_rechecked(self) -> None:
        self.assertEqual(selfupdate.tick(self.now), "restarting")
        with patch.object(selfupdate, "held", lambda: True):
            self.finish()
            self.assertEqual(self.restarts, [])
            self.assertEqual(selfupdate.run_once(), "ready")
            self.assertEqual(selfupdate.run_once(force=True), "restarting")
            self.finish()
        self.assertEqual(self.restarts, [1])

    def test_an_explicit_update_can_bypass_automatic_holds(self) -> None:
        selfupdate.seen(self.now)
        store.state["threads"]["T1"] = {"deciding": True}
        self.assertEqual(selfupdate.tick(self.now, force=True), "restarting")
        self.finish()
        self.assertEqual(self.restarts, [1])


class OnlyTheFoldersOwnBoard(unittest.TestCase):
    """13 Dec: a second board started from the live folder with its own BOARD_DATA moved that folder."""
    def setUp(self):
        self.saved = (config.DATA, config.HERE, os.environ.pop("BOARD_SELF_UPDATE", None))

    def tearDown(self):
        config.DATA, config.HERE, flag = self.saved
        os.environ.pop("BOARD_SELF_UPDATE", None)
        if flag is not None:
            os.environ["BOARD_SELF_UPDATE"] = flag

    def test_own_data_folder_updates(self):
        config.HERE = TMP / "home"
        config.DATA = TMP / "home" / "data"
        self.assertTrue(selfupdate.enabled())

    def test_other_data_folder_leaves_the_folder_alone(self):
        config.HERE = TMP / "home"
        config.DATA = TMP / "elsewhere"
        self.assertFalse(selfupdate.enabled())
        self.assertEqual(selfupdate.run_once(), "off")
        self.assertEqual(selfupdate.view()["state"], "off")
        os.environ["BOARD_SELF_UPDATE"] = "1"
        self.assertTrue(selfupdate.enabled())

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
        self.assertEqual(self.line({"running": "abc1234", "folder": "abc1234", "state": "current"}), "running abc1234")
        self.assertEqual(self.line({"running": "abc1234", "folder": "def5678", "state": "current"}),
                         "running abc1234 · page def5678")
        self.assertEqual(self.line({"running": "abc1234", "folder": "abc1234", "state": "ready", "target": "fff0000",
                                    "why": "you are using the page"}),
                         "running abc1234 · update fff0000 ready: you are using the page")
        self.assertEqual(self.line({"running": "abc1234", "folder": "abc1234", "state": "failed", "target": "fff0000",
                                    "why": "the fast-forward failed"}),
                         "running abc1234 · update fff0000 failed: the fast-forward failed")


class OnlyThePage(unittest.TestCase):
    def test_agents_can_not_update_or_pose_as_the_user(self):
        for path in ("/api/update-now", "/api/seen"):
            self.assertNotIn(path, web.AGENT_PATHS)
            self.assertTrue(web.needs_user(path, {}))


if __name__ == "__main__":
    unittest.main()
