"""The page is served as of the last commit: a saved but uncommitted edit to index.html or static/ never reaches the
open page, a commit does, and the page's self-reload (which compares what "/", board.js and board.css return)
therefore fires on a new commit only."""
import hashlib
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_security import Server, config, web   # noqa: E402  (a fresh board on a throwaway data folder)
from board import pagefiles                        # noqa: E402

PAGE_FILES = ["/", "/static/board.js", "/static/board.css"]     # what board.js's checkPage() fetches


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                    "-c", "core.autocrlf=false", *args], check=True, capture_output=True)


@unittest.skipUnless(shutil.which("git"), "needs git")
class PageFromCommit(Server):
    def setUp(self):
        super().setUp()
        self.repo = pathlib.Path(tempfile.mkdtemp(prefix="board-page-repo-"))
        (self.repo / "static").mkdir()
        self.write("index.html", "<html>one</html>")
        self.write("static/board.js", "console.log(1)")
        self.write("static/board.css", "body{}")
        self.write("static/favicon.svg", "<svg/>")
        (self.repo / "static" / "favicon.ico").write_bytes(b"\x00\x00\x01\x00ico")
        git(self.repo, "init", "-q")
        self.commit("first")
        self._repo, self._ttl = pagefiles.REPO, pagefiles.HEAD_TTL
        pagefiles.REPO, pagefiles.HEAD_TTL = self.repo, 0
        pagefiles.reset()

    def tearDown(self):
        pagefiles.REPO, pagefiles.HEAD_TTL = self._repo, self._ttl
        pagefiles.reset()
        shutil.rmtree(self.repo, ignore_errors=True)
        super().tearDown()

    def write(self, rel, text):
        (self.repo / rel).write_text(text, encoding="utf-8", newline="")

    def commit(self, msg):
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", msg)

    def get(self, path):
        st, body, h = self.req("GET", path, cookie=config.SESSION)
        self.assertEqual(st, 200, path)
        return body, h

    def sig(self):
        return hashlib.sha256(b"|".join(self.get(u)[0] for u in PAGE_FILES)).hexdigest()

    def test_uncommitted_edit_is_not_served_and_a_commit_is(self):
        self.write("static/board.js", "console.log('half saved')")
        self.assertEqual(self.get("/static/board.js")[0], b"console.log(1)")
        self.commit("second")
        self.assertEqual(self.get("/static/board.js")[0], b"console.log('half saved')")

    def test_index_page_too(self):
        self.write("index.html", "<html>work in progress</html>")
        self.assertEqual(self.get("/")[0], b"<html>one</html>")
        self.commit("second")
        self.assertEqual(self.get("/")[0], b"<html>work in progress</html>")

    def test_reload_fires_on_a_new_commit_only(self):
        before = self.sig()
        self.write("static/board.js", "console.log(2)")
        self.write("static/board.css", "body{color:red}")
        self.write("index.html", "<html>two</html>")
        self.assertEqual(self.sig(), before, "saving files must not change what the page sees")
        self.commit("second")
        self.assertNotEqual(self.sig(), before, "a commit must")

    def test_headers_and_favicons_stay(self):
        body, h = self.get("/static/board.js")
        self.assertEqual(h["Content-Type"], "text/javascript; charset=utf-8")
        self.assertEqual(h["Cache-Control"], "no-store")
        self.assertEqual(h["X-Content-Type-Options"], "nosniff")
        self.assertEqual(self.get("/static/board.css")[1]["Content-Type"], "text/css; charset=utf-8")
        self.assertEqual(self.get("/")[1]["Content-Type"], "text/html; charset=utf-8")
        self.assertEqual(self.get("/static/favicon.svg")[0], b"<svg/>")
        for u in ("/favicon.ico", "/static/favicon.ico"):
            body, h = self.get(u)
            self.assertEqual((body, h["Content-Type"]), (b"\x00\x00\x01\x00ico", "image/x-icon"))

    def test_a_file_not_committed_yet_comes_from_disk(self):
        (self.repo / "static" / "favicon.svg").unlink()
        git(self.repo, "rm", "-q", "--cached", "static/favicon.svg")
        self.commit("drop svg")
        self.write("static/favicon.svg", "<svg>new</svg>")
        self.assertEqual(self.get("/static/favicon.svg")[0], b"<svg>new</svg>")

    def test_without_git_the_working_tree_is_served(self):
        plain = pathlib.Path(tempfile.mkdtemp(prefix="board-page-plain-"))
        try:
            (plain / "static").mkdir()
            (plain / "static" / "board.js").write_text("plain", encoding="utf-8")
            pagefiles.REPO = plain
            pagefiles.reset()
            self.assertEqual(self.get("/static/board.js")[0], b"plain")
            pagefiles.REPO = self.repo
            pagefiles.reset()
            path = os.environ.get("PATH", "")
            os.environ["PATH"] = ""            # git not found at all
            try:
                self.write("static/board.js", "on disk")
                self.assertEqual(self.get("/static/board.js")[0], b"on disk")
            finally:
                os.environ["PATH"] = path
        finally:
            shutil.rmtree(plain, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
