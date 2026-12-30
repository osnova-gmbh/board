"""Security and bounds checks on real behavior: a head-pinned PR diff is kept only while the head stays put, a thread's
decisionPoints stay a bounded window, GIT_SAFE stops a user-level attributes filter from running (real git), and
start-board.sh installs from the lock file.
Run:  python -I tests/test_ghcalls_store_security.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-ghcalls-store-security-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, ghcalls, store
assert config.DATA == TMP / "data", "tests must never touch the real data folder"

REPO = "osnova-gmbh/board"
OLD, NEW = "a" * 40, "b" * 40
NOW = 1_800_000_000.0


class FakeGh:
    """gh with a moving head: `head` is what the PR points at; a diff answers for the head it was cut from, and
    `push_during_diff` moves the head to NEW while the diff is being fetched."""
    def __init__(self):
        self.head, self.push_during_diff, self.calls, self.fail_recheck = OLD, False, [], False

    def __call__(self, args, cwd, timeout):
        self.calls.append(list(args))
        if args[:2] == ["pr", "view"]:
            if "files" in args[args.index("--json") + 1] and self.head:
                return 0, json.dumps({"headRefOid": self.head, "state": "OPEN", "files": [{"path": "a.py"}]}), ""
            return (1, "", "boom") if self.fail_recheck else (0, json.dumps({"headRefOid": self.head}), "")
        if args[:2] == ["pr", "diff"]:
            cut_from = self.head
            if self.push_during_diff:
                self.head = NEW
            return 0, f"diff cut from {cut_from}\n", ""
        return 1, "", "unexpected"


class PinnedDiff(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGh()
        old = ghcalls.RUNNER, ghcalls.CLOCK
        self.addCleanup(lambda: (setattr(ghcalls, "RUNNER", old[0]), setattr(ghcalls, "CLOCK", old[1])))
        ghcalls.RUNNER, ghcalls.CLOCK = self.gh, (lambda: NOW)
        ghcalls.reset()

    def read(self):
        view = ["pr", "view", "7", "-R", REPO, "--json", "files,headRefOid,state"]
        assert ghcalls.call("review", view)
        return ghcalls.call("review", ["pr", "diff", "7", "-R", REPO])

    def pinned(self):
        return ghcalls.pin_pr_diff(REPO, 7, OLD, base="main", ci_state="green")

    def diff_calls(self):
        return sum(1 for c in self.gh.calls if c[:2] == ["pr", "diff"])

    def test_a_diff_cut_from_the_pinned_head_is_kept(self):
        with self.pinned():
            first = self.read()
            self.read()
        self.assertEqual(first, f"diff cut from {OLD}\n")
        self.assertEqual(self.diff_calls(), 1)

    def test_a_diff_fetched_while_the_head_moved_is_never_kept(self):
        self.gh.push_during_diff = True
        with self.pinned():
            self.read()
            self.gh.push_during_diff = False
            again = self.read()
        self.assertEqual(self.diff_calls(), 2, "the stale diff was served again from the pin")
        self.assertEqual(again, f"diff cut from {NEW}\n")

    def test_a_moved_head_diff_is_never_reused_inside_memo(self):
        self.gh.push_during_diff = True
        with self.pinned(), ghcalls.memo():
            self.read()
            self.gh.push_during_diff = False
            again = self.read()
        self.assertEqual(self.diff_calls(), 2, "the stale diff was served again from the memo")
        self.assertEqual(again, f"diff cut from {NEW}\n")

    def test_a_verified_diff_is_still_memoized_inside_memo(self):
        with self.pinned(), ghcalls.memo():
            self.read()
            self.read()
        self.assertEqual(self.diff_calls(), 1)

    def test_an_unreadable_recheck_keeps_nothing(self):
        self.gh.fail_recheck = True
        with self.pinned():
            self.gh.calls.clear()
            ghcalls.call("review", ["pr", "view", "7", "-R", REPO, "--json", "files,headRefOid,state"])
            self.gh.head = ""        # the head cannot be read back: the diff is not kept
            ghcalls.call("review", ["pr", "diff", "7", "-R", REPO])
            ghcalls.call("review", ["pr", "diff", "7", "-R", REPO])
        self.assertEqual(self.diff_calls(), 2)


class DecisionPoints(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {"T9": {"id": "T9", "title": "x", "status": "need", "cwd": "x"}}, "messages": [], "permissions": []})
        self.addCleanup(store.state.clear)

    def log(self, n):
        for i in range(n):
            store.log_decision({"thread": "T9", "source": "engine", "id": f"p{i:05d}", "decision": "continue"})

    def test_a_thread_keeps_only_the_most_recent_points(self):
        keep = store.DECISION_POINTS_KEEP
        self.log(keep + 50)
        points = store.state["threads"]["T9"]["decisionPoints"]
        self.assertEqual(len(points), keep)
        self.assertEqual(next(iter(points)), f"p{50:05d}")
        self.assertEqual(list(points)[-1], f"p{keep + 49:05d}")
        self.assertLess(len(json.dumps(store.state["threads"]["T9"])), 120_000)

    def test_below_the_cap_nothing_is_dropped(self):
        self.log(5)
        self.assertEqual(len(store.state["threads"]["T9"]["decisionPoints"]), 5)


class GitSafe(unittest.TestCase):
    def test_a_user_level_filter_does_not_run_under_git_safe(self):
        repo = TMP / "repo"
        repo.mkdir()
        marker = TMP / "filter-ran"
        script = TMP / "filter.py"
        script.write_text(f"import pathlib, sys\npathlib.Path({str(marker)!r}).write_text('ran')\nsys.stdout.write(sys.stdin.read())\n")
        attrs = TMP / "global-attributes"
        attrs.write_text("*.txt filter=probe\n")
        gitconfig = TMP / "global-gitconfig"
        gitconfig.write_text(f'[core]\n\tattributesFile = {attrs.as_posix()}\n[filter "probe"]\n'
                             f'\tclean = "{pathlib.Path(sys.executable).as_posix()}" "{script.as_posix()}"\n')
        env = {**os.environ, "GIT_CONFIG_GLOBAL": str(gitconfig), "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(TMP), "USERPROFILE": str(TMP)}

        def git(*args):
            return subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, text=True, check=True)

        git("init", "-q")
        (repo / "a.txt").write_text("hello\n")
        git("add", "a.txt")
        self.assertTrue(marker.exists(), "control: the filter must run on a plain git add, or this test proves nothing")
        marker.unlink()
        (repo / "b.txt").write_text("hello again\n")
        git(*config.GIT_SAFE, "add", "b.txt")
        self.assertFalse(marker.exists(), "GIT_SAFE let a user-level clean filter run")


class StartScript(unittest.TestCase):
    def test_uv_installs_from_the_lock_file(self):
        text = (HERE / "start-board.sh").read_text(encoding="utf-8")
        self.assertIn("uv sync --locked", text)
        self.assertTrue((HERE / "uv.lock").exists())
        self.assertLess(text.index("[ -f uv.lock ]"), text.index("uv sync --locked"))
        self.assertEqual(subprocess.run(["sh", "-n", str(HERE / "start-board.sh")], capture_output=True).returncode, 0)


if __name__ == "__main__":
    unittest.main()
