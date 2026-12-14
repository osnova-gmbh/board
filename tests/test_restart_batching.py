"""Restarts are batched (T465, docs/plans/restarts-never-hurt.md part a). On 13 Dec the board restarted 8+ times in a
day for its own updates: now every merge since the last restart goes in one restart, at most once per `self_update.gap_min`
minutes, once the user has left the page alone and the board's own short work is done. The user can hold it, and
"restart now" takes it at once. A pull that needs no restart is taken at any time.
Each test works on a throwaway clone of a throwaway origin; the restart itself is replaced by a marker.
Run:  python -I tests\\test_restart_batching.py
"""
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-batching-test-"))
os.environ["BOARD_DATA"] = str(TMP)
os.environ.setdefault("BOARD_POLICY", "strict")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import policy, config, quiet, runs, selfupdate, store, web
assert config.DATA == TMP, "tests must never touch the real data folder"

POLICY_SRC = pathlib.Path(policy.__file__).read_text(encoding="utf-8")


def git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                        "-c", "core.autocrlf=false", *args], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


class Post(web.H):
    """The signed-in page's POST, without a socket."""
    def __init__(self, path, body):
        raw = json.dumps(body).encode()
        self.path, self.rfile = path, io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}", "Cookie": f"{web.COOKIE}={config.SESSION}"}
        self.out = None

    def _agent(self):
        return None

    def _json(self, code, obj):
        self.out = (code, obj)


def post(path, body=None):
    r = Post(path, body or {})
    r.do_POST()
    return r.out


@unittest.skipUnless(shutil.which("git"), "needs git")
class Batching(unittest.TestCase):
    def setUp(self):
        self.assertIs(sys.modules["board.runs"], runs)
        self.assertIs(sys.modules["board.selfupdate"], selfupdate)
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="board-batch-"))
        self.origin, self.work, self.live = self.root / "origin.git", self.root / "work", self.root / "live"
        git(self.root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        git(self.root, "clone", "-q", str(self.origin), str(self.work))
        git(self.work, "checkout", "-q", "-b", "main")
        self.put("board/policy.py", POLICY_SRC)
        self.put("board/app.py", "x = 1\n")
        self.put("static/board.js", "console.log(1)\n")
        self.push("first")
        git(self.root, "clone", "-q", "-b", "main", str(self.origin), str(self.live))
        saved = {k: getattr(selfupdate, k) for k in ("REPO", "LOG", "HOLD", "main_checks", "main_green", "SETTLE",
                                                     "MIN_GAP", "QUIET")}
        self.addCleanup(lambda: [setattr(selfupdate, k, v) for k, v in saved.items()])
        self.addCleanup(setattr, runs, "restart_board", runs.restart_board)
        self.addCleanup(setattr, quiet, "blockers", quiet.blockers)
        self.addCleanup(setattr, config, "setting", config.setting)
        self.addCleanup(setattr, store, "state", store.state)
        self.addCleanup(shutil.rmtree, self.root, True)
        flag = os.environ.get("BOARD_SELF_UPDATE")
        os.environ["BOARD_SELF_UPDATE"] = "1"         # a test board keeps its data elsewhere: on by hand
        self.addCleanup(lambda: os.environ.__setitem__("BOARD_SELF_UPDATE", flag) if flag is not None
                        else os.environ.pop("BOARD_SELF_UPDATE", None))
        selfupdate.REPO, selfupdate.LOG = self.live, TMP / f"updates-{id(self)}.jsonl"
        selfupdate.HOLD = TMP / f"hold-{id(self)}.json"
        selfupdate.main_checks = lambda c: ""
        selfupdate.main_green = lambda c: False
        self.restarts = []
        runs.restart_board = lambda: self.restarts.append(1)
        selfupdate.SETTLE, selfupdate.MIN_GAP, selfupdate.QUIET = 100, 1000, 180
        selfupdate._s.update(checked=0.0, target="", seenAt=0.0, state="current", why="", logged="", restartDue="",
                             restart=False, changes=0)
        selfupdate._sigs.clear()
        selfupdate.seen(0)
        selfupdate.mark_start()
        store.state = {"threads": {"T1": {"run": "idle"}}, "messages": [], "permissions": []}
        self.now = 10_000.0

    def put(self, rel, text):
        f = self.work / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8", newline="")

    def push(self, msg):
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", msg)
        git(self.work, "push", "-q", "origin", "main")
        return git(self.work, "rev-parse", "HEAD")

    def merge_pr(self, name, files):
        """A pull request merged with a merge commit: two commits on its branch, one merge on main."""
        git(self.work, "checkout", "-q", "-b", name)
        for i, (rel, text) in enumerate(files):
            self.put(rel, text)
            git(self.work, "add", "-A")
            git(self.work, "commit", "-q", "-m", f"{name} {i}")
        git(self.work, "checkout", "-q", "main")
        git(self.work, "-c", "user.name=test", "-c", "user.email=test@example.invalid", "merge", "-q", "--no-ff",
            "-m", f"Merge {name}", name)
        git(self.work, "push", "-q", "origin", "main")
        return git(self.work, "rev-parse", "HEAD")

    def head(self):
        return git(self.live, "rev-parse", "HEAD")

    def tick(self, dt=0.0, force=False):
        self.now += dt
        selfupdate._s["checked"] = 0.0                # every look here fetches main
        st = selfupdate.tick(now=self.now, force=force)
        if st == "restarting":                       # restart_now starts it on a timer: wait for the marker
            for _ in range(50):
                if self.restarts:
                    break
                time.sleep(0.05)
            selfupdate.mark_start()                   # the new process runs the folder's code
        return st

    def events(self):
        if not selfupdate.LOG.exists():
            return []
        return [json.loads(x) for x in selfupdate.LOG.read_text(encoding="utf-8").splitlines()]

    def restarted_at(self, ts):
        selfupdate.log({"event": "restart", "ts": ts, "old": "a", "new": "b"})

    # --- one restart for many merges

    def test_several_merges_go_in_one_restart(self):
        self.restarted_at(self.now)                   # the board just restarted: the next one is 1000 s away
        self.put("board/app.py", "x = 2\n")
        self.push("one")
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(self.tick(150), "ready")
        self.assertIn("apart", selfupdate.view()["why"])
        self.put("board/app.py", "x = 3\n")
        self.push("two")
        new = self.merge_pr("pr3", [("board/app.py", "x = 4\n"), ("board/app.py", "x = 5\n")])
        self.assertEqual(self.tick(300, force=False), "ready")
        self.assertEqual(selfupdate.view()["changes"], 3)          # the merge counts once, not its branch's commits
        self.assertEqual(self.tick(300), "ready")
        self.assertEqual(self.restarts, [])
        self.assertEqual(self.tick(300), "restarting")             # 1050 s after the last restart: all three at once
        self.assertEqual(self.head(), new)
        self.assertEqual(self.restarts, [1])
        self.assertEqual([e["event"] for e in self.events()], ["restart", "applied", "restart"])

    def test_page_only_pull_is_taken_at_once_while_the_restart_waits(self):
        self.restarted_at(self.now)
        self.put("board/app.py", "x = 2\n")
        self.push("code")
        self.put("static/board.js", "console.log(2)\n")
        self.push("page")
        old = self.head()
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(self.head(), old)                         # the Python change waits for the restart
        self.assertEqual(self.tick(1100), "restarting", selfupdate.view())
        self.assertEqual(self.restarts, [1], {"view": selfupdate.view(), "events": self.events(),
                                             "quiet": quiet.blockers(auto=True)})
        self.put("static/board.js", "console.log(3)\n")
        new = self.push("page again")
        self.assertEqual(self.tick(), "current")                   # no settle, no gap: nothing restarts for it
        self.assertEqual(self.head(), new)
        self.assertEqual(self.restarts, [1])

    def test_a_page_only_pull_does_not_push_the_next_restart_back(self):
        self.restarted_at(self.now - 2000)
        self.put("static/board.js", "console.log(2)\n")
        self.push("page")
        self.assertEqual(self.tick(), "current")
        self.put("board/app.py", "x = 2\n")
        self.push("code")
        self.tick(10)
        self.assertEqual(self.tick(150), "restarting")             # the page pull 160 s ago is no restart

    def test_static_pull_on_top_of_a_waiting_restart(self):
        # the folder is ahead of the code that runs (a Python change pulled earlier); a page change on top is taken
        self.restarted_at(self.now)
        self.put("board/app.py", "x = 2\n")
        self.push("code")
        git(self.live, "pull", "-q", "--ff-only", "origin", "main")
        self.put("static/board.js", "console.log(2)\n")
        new = self.push("page")
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(self.head(), new)
        self.assertEqual(selfupdate.view()["changes"], 2)
        self.assertEqual(self.tick(1100), "restarting")

    # --- how far apart

    def test_the_gap_is_the_board_setting(self):
        selfupdate.MIN_GAP = 3600
        config.setting = lambda name, default=None: {"gap_min": 30} if name == "self_update" else default
        self.assertEqual(selfupdate.restart_every(), 1800)
        self.restarted_at(self.now)
        self.put("board/app.py", "x = 2\n")
        self.push("code")
        self.tick()
        self.assertEqual(self.tick(200), "ready")
        v = selfupdate.view()
        self.assertIn("30 min apart", v["why"])
        self.assertEqual(v["restartAt"], int(self.now - 200 + 1800))
        self.assertEqual(self.tick(1550), "ready")
        self.assertEqual(self.tick(100), "restarting")

    def test_default_gap_is_an_hour(self):
        # no gap_min on the Settings page: an hour, the module's own default when no environment variable sets it
        config.setting = lambda name, default=None: default
        selfupdate.MIN_GAP = 3600
        self.assertEqual(selfupdate.restart_every(), 3600)
        src = pathlib.Path(selfupdate.__file__).read_text(encoding="utf-8")
        self.assertIn('MIN_GAP = float(os.environ.get("BOARD_UPDATE_GAP_S") or 3600)', src)

    # --- hold, restart now

    def test_hold_blocks_the_automatic_restart_and_restart_now_overrides(self):
        selfupdate.set_hold(True)
        self.put("static/board.js", "console.log(2)\n")
        page = self.push("page")
        self.assertEqual(self.tick(), "current")                    # a pull without a restart goes on while held
        self.assertEqual(self.head(), page)
        self.put("board/app.py", "x = 2\n")
        new = self.push("code")
        self.tick()
        self.assertEqual(self.tick(5000), "ready")
        v = selfupdate.view()
        self.assertTrue(v["held"])
        self.assertEqual((v["restartAt"], v["changes"]), (0, 2))          # counted from the code that runs
        self.assertIn("hold", v["why"])
        self.assertEqual(self.restarts, [])
        self.assertEqual(self.head(), page)
        code, out = post("/api/update-now")
        self.assertEqual(code, 200, out)
        self.assertEqual(out["state"], "restarting")
        self.assertFalse(out["held"])
        self.assertFalse(selfupdate.held())
        self.assertEqual(self.head(), new)
        # The route schedules the restart. Finish it before cleanup swaps LOG and other globals for the next test;
        # otherwise this callback can write a real-clock restart into the next test's synthetic-clock history.
        for _ in range(50):
            if self.restarts:
                break
            time.sleep(0.05)
        self.assertEqual(self.restarts, [1], selfupdate.view())

    def test_hold_route_is_saved_and_released(self):
        self.assertNotIn("/api/update-hold", web.AGENT_PATHS)
        self.assertTrue(web.needs_user("/api/update-hold", {"hold": True}))
        code, out = post("/api/update-hold", {"hold": True})
        self.assertEqual(code, 200, out)
        self.assertTrue(out["held"])
        self.assertTrue(json.loads(selfupdate.HOLD.read_text(encoding="utf-8"))["held"])   # outlives a restart
        code, out = post("/api/update-hold", {"hold": False})
        self.assertEqual(code, 200, out)
        self.assertFalse(out["held"])
        self.assertFalse(selfupdate.HOLD.exists())

    # --- the board's own short work

    def test_quiet_blockers_delay_the_restart(self):
        asked = []
        quiet.blockers = lambda auto=False: asked.append(auto) or ["a save is being written"]
        self.put("board/app.py", "x = 2\n")
        self.push("code")
        self.tick()
        self.assertEqual(self.tick(5000), "ready")
        self.assertEqual(selfupdate.view()["why"], "waiting for the board to be quiet: a save is being written")
        self.assertIn(True, asked)
        self.assertEqual(self.restarts, [])
        quiet.blockers = lambda auto=False: []
        self.assertEqual(self.tick(30), "restarting")

    # --- what the page gets

    def test_view_fields(self):
        self.restarted_at(self.now - 500)
        self.put("board/app.py", "x = 2\n")
        self.push("one")
        self.put("board/app.py", "x = 3\n")
        self.push("two")
        selfupdate.seen(self.now + 20)
        self.assertEqual(self.tick(30), "ready")
        v = selfupdate.view()
        at = max(self.now - 530 + 1000, self.now + 100, self.now - 10 + 180)
        self.assertEqual(v["restartAt"], int(at))
        self.assertEqual(v["restartAtText"], time.strftime("%H:%M", time.localtime(int(at))))
        self.assertEqual((v["changes"], v["held"]), (2, False))
        self.tick(1000)
        v = selfupdate.view()
        self.assertEqual((v["state"], v["restartAt"], v["restartAtText"], v["changes"]), ("restarting", 0, "", 0))


PAGE = (HERE / "static" / "board.js").read_text(encoding="utf-8")


@unittest.skipUnless(shutil.which("node"), "needs node")
class RestartLine(unittest.TestCase):
    """The page's one line while a restart waits."""
    def line(self, u):
        import re
        m = re.search(r"^  function restartLine\(.*?(?=^  function )", PAGE, re.S | re.M)
        self.assertIsNotNone(m)
        js = m.group(0) + f"\nconsole.log(restartLine({json.dumps(u)}));"
        return subprocess.run([shutil.which("node"), "-e", js], capture_output=True, check=True).stdout.decode("utf-8").strip()

    def test_lines(self):
        self.assertEqual(self.line({"state": "ready", "restartAt": 1, "restartAtText": "14:30", "changes": 5}),
                         "restart at 14:30 with 5 merged changes")
        self.assertEqual(self.line({"state": "ready", "restartAt": 1, "restartAtText": "14:30", "changes": 1}),
                         "restart at 14:30 with 1 merged change")
        self.assertEqual(self.line({"state": "ready", "held": True, "restartAt": 0, "changes": 3}),
                         "held: 3 merged changes wait")
        self.assertEqual(self.line({"state": "current", "restartAt": 0, "changes": 0}), "")


if __name__ == "__main__":
    unittest.main()
