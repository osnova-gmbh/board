"""The board's own "git status" calls take no index.lock, so a killed one cannot leave a lock that blocks commits."""
import contextlib
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]
os.environ.setdefault("BOARD_DATA", tempfile.mkdtemp(prefix="board-git-locks-"))

import board_env

from board import cloud, config, continuity, local_worktree, reviewgate, selfupdate, storage, winverify

STATUS = ("status", "--porcelain", "--untracked-files=all")


def git(folder, *args):
    return subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args], cwd=folder,
                          check=True, capture_output=True, timeout=60)


@contextlib.contextmanager
def stale_repo():
    """A clean repository whose index no longer matches the file times: a plain status rewrites the index under a lock."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = pathlib.Path(tmp)
        git(repo, "init", "-q")
        (repo / "a.txt").write_text("a\n", encoding="utf-8")
        git(repo, "add", "a.txt")
        git(repo, "commit", "-qm", "first")
        old = time.time() - 3600
        os.utime(repo / "a.txt", (old, old))
        yield repo


class StatusTakesNoLock(unittest.TestCase):
    def test_plain_git_status_rewrites_the_index(self):
        with stale_repo() as repo:
            before = (repo / ".git" / "index").read_bytes()
            git(repo, *STATUS)
            self.assertNotEqual((repo / ".git" / "index").read_bytes(), before)

    def test_every_board_helper_leaves_the_index_alone(self):
        def update(repo):
            with mock.patch.object(selfupdate, "REPO", repo):
                return selfupdate._git(*STATUS)

        helpers = {
            "storage": lambda repo: storage._git(repo, *STATUS),
            "continuity": lambda repo: continuity._git(str(repo), *STATUS),
            "cloud": lambda repo: cloud._git(str(repo), *STATUS),
            "reviewgate": lambda repo: reviewgate._git(str(repo), *STATUS),
            "local_worktree": lambda repo: local_worktree.git(str(repo), *STATUS),
            "winverify": lambda repo: winverify._git(repo, *STATUS),
            "board_env": lambda repo: board_env._git(repo, *STATUS),
            "selfupdate": update,
        }
        for name, status in helpers.items():
            with self.subTest(helper=name), stale_repo() as repo:
                before = (repo / ".git" / "index").read_bytes()
                status(repo)
                self.assertEqual((repo / ".git" / "index").read_bytes(), before)

    def test_a_status_with_the_boards_options_works_beside_a_held_lock(self):
        with stale_repo() as repo:
            (repo / ".git" / "index.lock").touch()
            (repo / "b.txt").touch()
            out = subprocess.run(["git", *config.GIT_SAFE, *STATUS], cwd=repo, capture_output=True, text=True, timeout=60)
            self.assertEqual((out.returncode, out.stdout), (0, "?? b.txt\n"))


if __name__ == "__main__":
    unittest.main()
