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
        # selfupdate imports runs when it restarts (from . import runs): in a full test run that is the board.runs of
        # the test file imported last, not this file's runs. It is held too (or a real restart ends the test run), and
        # reads this file's store (what blocks a restart)
        self.live_runs = sys.modules.get("board.runs", runs)
        self.saved = (selfupdate.REPO, selfupdate.LOG, selfupdate.main_checks, runs.restart_board, store.state,
                      selfupdate.SETTLE, selfupdate.MIN_GAP, selfupdate.QUIET, self.live_runs.restart_board,
                      self.live_runs.store)
        self.live_runs.store = store
        selfupdate.REPO, selfupdate.LOG = self.live, TMP / f"updates-{id(self)}.jsonl"
        selfupdate.main_checks = lambda c: ""
        self.restarts = []
        runs.restart_board = self.live_runs.restart_board = lambda: self.restarts.append(1)
        selfupdate.SETTLE, selfupdate.MIN_GAP, selfupdate.QUIET = 100, 1000, 300
        selfupdate._s.update(checked=0.0, target="", seenAt=0.0, state="current", why="", logged="", restartDue="")
        selfupdate._sigs.clear()
        selfupdate.seen(0)
        selfupdate.mark_start()
        store.state = {"threads": {"T1": {"run": "idle"}}, "messages": [], "permissions": []}
        self.now = 10_000.0

    def tearDown(self):
        (selfupdate.REPO, selfupdate.LOG, selfupdate.main_checks, runs.restart_board, store.state,
         selfupdate.SETTLE, selfupdate.MIN_GAP, selfupdate.QUIET, self.live_runs.restart_board,
         self.live_runs.store) = self.saved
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

    def test_view_shows_the_running_commit(self):
        v = selfupdate.view()
        self.assertEqual(v["running"], self.head()[:7])
        self.assertEqual(v["folder"], self.head()[:7])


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


class OnlyThePage(unittest.TestCase):
    def test_agents_can_not_update_or_pose_as_the_user(self):
        for path in ("/api/update-now", "/api/seen"):
            self.assertNotIn(path, web.AGENT_PATHS)
            self.assertTrue(web.needs_user(path, {}))


if __name__ == "__main__":
    unittest.main()
