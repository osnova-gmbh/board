"""File links in answers (board/filelinks.py, the reader in static/board.js).

14 Dec: on a phone the user could not read docs/design/remote-boards.md, which an answer named only as code text. A
path in an answer is a link when the file is the thread's: in its folder, else in its repository on GitHub (its own
branch, else main). Anything outside, and any secret (.env, credentials, tokens, keys, auth files), is refused, also
through a symlink or '..'. The board's data folder is never served.
Run:  python -I tests\\test_file_links.py
"""
import atexit
import base64
import http.client
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-file-links-")).resolve()
OUT = pathlib.Path(tempfile.mkdtemp(prefix="board-file-links-out-")).resolve()
atexit.register(shutil.rmtree, TMP, True)
atexit.register(shutil.rmtree, OUT, True)
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import config, filelinks, ghcalls, store, web
assert config.DATA == TMP / "data", "tests must never touch the real data folder"
from http.server import ThreadingHTTPServer

HOST = f"127.0.0.1:{config.PORT}"
FOLDER = TMP                         # the thread's folder; the board's data folder lies inside it
MD = "# Remote boards\n\nHow one place drives the boards.\n\n- laptop\n- VPS\n\n| where | how |\n|---|---|\n| Azure | ssh |\n"


def write(rel, text="x\n", base=FOLDER):
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def link(name, target):
    try:
        os.symlink(target, FOLDER / name)
        return True
    except (OSError, NotImplementedError):
        return False                 # Windows without the right to make symlinks


write("docs/design/remote-boards.md", MD)
write("board/drivers.py", "".join(f"line {i}\n" for i in range(1, 41)))
write(".env", "KEY=1\n")
write("config/.env.local", "KEY=1\n")
write("config/gh-token.txt", "ghp_x\n")
write("config/client_secret.json", "{}\n")
write("deploy/credentials.json", "{}\n")
write("auth.json", "{}\n")
write("keys/server.pem", "-----\n")
write(".ssh/config", "Host x\n")
write("data/state.json", "{}\n")                     # the board's own data folder
write("authority.example.md", "fine\n")              # 'auth' only as a word of a name, not inside one
write("bin.dat", "a\0b")
SECRET_OUT = write("outside.txt", "not the thread's\n", OUT)
LINKS = link("innocent.md", FOLDER / ".env") and link("away.md", SECRET_OUT) and link("docs-link", FOLDER / "docs")

TREE = {("o/r", "feat/file-links"): ["docs/only-on-branch.md", ".env", "docs/design/remote-boards.md"],
        ("o/r", "main"): ["docs/only-on-main.md"]}
CONTENT = {("o/r", "feat/file-links", "docs/only-on-branch.md"): "# On the branch\n\nhello\n"}
CALLS = []


def fake_gh(args, cwd, timeout):
    CALLS.append(list(args))
    path = next(a for a in args if a.startswith("repos/"))
    if "/git/trees/" in path:
        repo = "/".join(path.split("/")[1:3])
        ref = path.split("/git/trees/")[1].split("?")[0].replace("%2F", "/")
        files = TREE.get((repo, ref))
        if files is None:
            return 1, "", "HTTP 404: Not Found"
        return 0, json.dumps({"tree": [{"path": f, "type": "blob", "mode": "100644", "sha": "a"*40} for f in files]}), ""
    if "/git/blobs/" in path:
        return 0, json.dumps({"encoding": "base64", "content": base64.b64encode(next(iter(CONTENT.values())).encode()).decode()}), ""
    return 1, "", "unknown"


class FileLinks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.saved = (ghcalls.RUNNER, filelinks.repos, filelinks.ownbranches.newest)
        ghcalls.RUNNER = fake_gh
        filelinks.repos = lambda tid, t: ["o/r"]
        filelinks.ownbranches.newest = lambda tid, n=3: ["feat/file-links"] if tid == "T1" else []
        with store.lock:
            store.state["threads"]["T1"] = {"id": "T1", "title": "t", "cwd": str(FOLDER), "status": "need"}
            store.state["threads"]["T2"] = {"id": "T2", "title": "t", "cwd": str(OUT / "nowhere"), "status": "need"}

    @classmethod
    def tearDownClass(cls):
        ghcalls.RUNNER, filelinks.repos, filelinks.ownbranches.newest = cls.saved

    def setUp(self):
        filelinks._trees.clear()
        CALLS.clear()

    def found(self, path, tid="T1"):
        return filelinks.check(tid, [path]).get(path)

    def test_paths_in_the_thread_folder_are_links(self):
        self.assertEqual(self.found("docs/design/remote-boards.md")["rel"], "docs/design/remote-boards.md")
        self.assertEqual(self.found("`docs/design/remote-boards.md`")["rel"], "docs/design/remote-boards.md")
        hit = self.found("board/drivers.py:12")
        self.assertEqual((hit["rel"], hit["line"]), ("board/drivers.py", 12))
        self.assertEqual(self.found("board/drivers.py#L7-L9")["line"], 7)
        self.assertEqual(self.found("board/drivers.py:12:5")["line"], 12)
        self.assertEqual(self.found(str(FOLDER / "board" / "drivers.py"))["rel"], "board/drivers.py", "an absolute path")
        self.assertIsNone(self.found("./docs/../board/drivers.py"))
        self.assertTrue(self.found("authority.example.md"))
        self.assertEqual(CALLS, [], "a file on disk asks GitHub nothing")

    def test_missing_and_outside_paths_are_no_links(self):
        for p in ("docs/nope.md", "../" + OUT.name + "/outside.txt", str(SECRET_OUT), "/etc/passwd",
                  "C:\\Windows\\win.ini", "\\\\server\\share\\x.md", "https://example.com/x.md", "", "docs"):
            self.assertIsNone(self.found(p), p)
        self.assertEqual(filelinks.check("T9", ["docs/design/remote-boards.md"]), {}, "an unknown thread has no files")

    def test_secrets_are_never_links(self):
        for p in (".env", "config/.env.local", "config/gh-token.txt", "config/client_secret.json",
                  "deploy/credentials.json", "auth.json", "keys/server.pem", ".ssh/config", "data/state.json",
                  str(FOLDER / ".env"), "docs/../.env"):
            self.assertIsNone(self.found(p), p)
            self.assertEqual(filelinks.read("T1", p)[0], 404, p)

    @unittest.skipUnless(LINKS, "no symlinks on this machine")
    def test_symlinks_are_resolved_before_the_check(self):
        self.assertIsNone(self.found("innocent.md"), "a harmless name for .env")
        self.assertIsNone(self.found("away.md"), "a link out of the folder")
        self.assertEqual(self.found("docs-link/design/remote-boards.md")["rel"], "docs/design/remote-boards.md")

    def test_not_on_disk_comes_from_github_on_the_threads_branch_else_main(self):
        hit = self.found("docs/only-on-branch.md")
        self.assertEqual((hit["rel"], hit["where"]), ("docs/only-on-branch.md", "o/r on feat/file-links"))
        self.assertEqual(self.found("docs/only-on-main.md")["where"], "o/r on main")
        self.assertIsNone(self.found(".env", tid="T2"), "a secret on GitHub is refused before any call")
        self.assertIsNone(self.found("docs/nope.md"))
        n = len(CALLS)
        self.found("docs/only-on-branch.md")
        self.assertEqual(len(CALLS), n, "a branch's file list is asked once, then kept")
        st, j = filelinks.read("T1", "docs/only-on-branch.md")
        self.assertEqual((st, j["kind"], j["text"]), (200, "markdown", "# On the branch\n\nhello\n"))

    def test_read_gives_markdown_and_text(self):
        st, j = filelinks.read("T1", "docs/design/remote-boards.md")
        self.assertEqual((st, j["kind"], j["name"], j["text"]), (200, "markdown", "remote-boards.md", MD))
        st, j = filelinks.read("T1", "board/drivers.py:30")
        self.assertEqual((st, j["kind"], j["line"]), (200, "text", 30))
        self.assertEqual(filelinks.read("T1", "bin.dat")[0], 415)

    def test_secret_names(self):
        for p in (".env", "a/.env.production", "prod.env", "gh_token", "tokens.json", "a/secrets/x.txt", "id_ed25519",
                  ".git/config", ".aws/credentials", "x/.netrc", "site.key", "oauth-client.json", ".git-credentials"):
            self.assertTrue(filelinks.secret(p), p)
        for p in ("docs/design/remote-boards.md", "board/drivers.py", "authority.example.md", "board/useronly.py",
                  "README.md", "board/environment.md"):
            self.assertFalse(filelinks.secret(p), p)


class Routes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        FileLinks.setUpClass()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        cls.saved_agent = web.H._agent
        web.H._agent = lambda self: ""

    @classmethod
    def tearDownClass(cls):
        web.H._agent = cls.saved_agent
        cls.srv.shutdown()
        cls.srv.server_close()
        FileLinks.tearDownClass()

    def setUp(self):
        filelinks._trees.clear()
        CALLS.clear()

    def req(self, method, path, body=None, cookie=True):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": HOST, "Origin": f"http://{HOST}", "Content-Type": "application/json"}
        if cookie:
            h["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
        r = c.getresponse()
        out = (r.status, json.loads(r.read() or b"{}"))
        c.close()
        return out

    def test_check_and_read(self):
        st, j = self.req("POST", "/api/files/check", {"thread": "T1", "paths": ["docs/design/remote-boards.md", ".env",
                                                                               "docs/nope.md", "board/drivers.py:3"]})
        self.assertEqual(st, 200)
        self.assertEqual(sorted(j["found"]), ["board/drivers.py:3", "docs/design/remote-boards.md"])
        st, j = self.req("GET", "/api/file?thread=T1&path=docs%2Fdesign%2Fremote-boards.md")
        self.assertEqual((st, j["kind"]), (200, "markdown"))
        self.assertEqual(self.req("GET", "/api/file?thread=T1&path=.env")[0], 404)
        self.assertEqual(self.req("GET", "/api/file?thread=T1&path=" + str(SECRET_OUT))[0], 404)

    def test_policy_denials_never_reach_remote(self):
        CALLS.clear()
        paths = ["%2e%2e%2foutside.txt", "%252e%252e%252foutside.txt", ".git/config", "data/state.json",
                 "docs/../board/drivers.py", ".ssh/config", "config/gh-token.txt"]
        if LINKS:
            paths.extend(["innocent.md", "away.md"])
        for path in paths:
            self.assertEqual(self.req("GET", "/api/file?thread=T1&path=" + path)[0], 404)
        self.assertEqual(CALLS, [])
        self.assertEqual(self.req("GET", "/api/file?thread=T2&path=docs/only-on-branch.md")[0], 404)
        self.assertEqual(self.req("GET", "/api/file?thread=T2&path=" + str(FOLDER / "board/drivers.py"))[0], 404)

    def test_swap_after_discovery(self):
        with tempfile.TemporaryDirectory(dir=FOLDER, prefix="swap-") as inside, \
                tempfile.TemporaryDirectory(dir=OUT, prefix="swap-") as outside:
            workspace, target_dir = pathlib.Path(inside).resolve(), pathlib.Path(outside).resolve()
            self.assertEqual(workspace.parent, FOLDER)
            self.assertEqual(target_dir.parent, OUT)
            path = write("artifact/swap.md", "safe", workspace)
            target = write("swap.md", "outside the permitted root", target_dir)
            rel = path.relative_to(FOLDER).as_posix()
            self.assertFalse(target.is_relative_to(FOLDER))
            status, result = self.req("POST", "/api/files/check", {"thread": "T1", "paths": [rel]})
            self.assertEqual(status, 200)
            self.assertIn(rel, result["found"])
            self.assertEqual(self.req("GET", "/api/file?thread=T1&path=" + rel)[1]["text"], "safe")
            path.unlink()
            if os.name == "nt":
                # Junctions need no symlink privilege: replace the file's parent with a real escape.
                alias = path.parent
                alias.rmdir()
                subprocess.run(["cmd", "/c", "mklink", "/J", str(alias), str(target_dir)],
                               check=True, capture_output=True, timeout=10)
            else:
                alias = path
                alias.symlink_to(target)
            try:
                self.assertEqual(path.resolve(strict=True), target)
                CALLS.clear()
                self.assertEqual(self.req("GET", "/api/file?thread=T1&path=" + rel)[0], 404)
                self.assertEqual(CALLS, [])
            finally:
                # Remove only this fixture's link, non-recursively, before cleaning either owned tree.
                self.assertTrue(alias.is_relative_to(workspace))
                self.assertEqual(alias.parent.resolve(), workspace if os.name == "nt" else workspace / "artifact")
                if os.name == "nt":
                    alias.rmdir()
                else:
                    alias.unlink()
            self.assertEqual(target.read_text(encoding="utf-8"), "outside the permitted root")

    def test_size_and_binary(self):
        write("big.txt", "a" * (filelinks.MAX_BYTES + 2))
        _, result = self.req("GET", "/api/file?thread=T1&path=big.txt")
        self.assertTrue(result["cut"])
        self.assertEqual(len(result["text"]), filelinks.MAX_BYTES)
        write("late.bin", "a" * 10000 + chr(0))
        self.assertEqual(self.req("GET", "/api/file?thread=T1&path=late.bin")[0], 415)

    def test_only_the_users_page_reads_files(self):
        self.assertEqual(self.req("GET", "/api/file?thread=T1&path=board%2Fdrivers.py", cookie=False)[0], 401)
        self.assertEqual(self.req("POST", "/api/files/check", {"thread": "T1", "paths": ["board/drivers.py"]},
                                  cookie=False)[0], 403)
        web.H._agent = lambda self: "T1"            # an agent with the cookie reads nothing either
        try:
            self.assertEqual(self.req("GET", "/api/file?thread=T1&path=board%2Fdrivers.py")[0], 403)
        finally:
            web.H._agent = lambda self: ""


if __name__ == "__main__":
    unittest.main()
